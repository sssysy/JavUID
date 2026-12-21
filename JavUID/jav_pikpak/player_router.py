from __future__ import annotations

import re
import time
import secrets
from typing import Literal, TypedDict
from pathlib import Path
from dataclasses import replace, dataclass

from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel
from starlette.responses import Response, HTMLResponse, JSONResponse

from gsuid_core.logger import logger
from gsuid_core.webconsole.app_app import app

from .drive_models import DriveResolvedFile, format_file_size
from ..jav_config.jav_config import JAV_CONFIG
from ..jav_login.login_cache import TimedLoginCache
from ..jav_login.login_service import get_webapp_base_url
from ..utils.render.html_render import CARD_FOOTER_TEXT
from ..utils.resource.RESOURCE_PATH import TEMPLATE_PATH

PlayFileKind = Literal["video", "audio", "image", "subtitle", "archive", "file"]

_PLAY_CACHE_TTL_SEC = 7200.0
_PLAY_CACHE_MAXSIZE = 128

_VIDEO_EXTS = frozenset(
    {
        "mp4",
        "m4v",
        "mkv",
        "webm",
        "mov",
        "avi",
        "flv",
        "ts",
        "m2ts",
        "wmv",
        "rmvb",
        "mpeg",
        "mpg",
        "3gp",
        "ogv",
    }
)
_NATIVE_BROWSER_VIDEO_EXTS = frozenset({"mp4", "m4v", "webm"})
_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "webp", "gif", "bmp", "avif", "svg"})
_SUBTITLE_EXTS = frozenset({"srt", "ass", "ssa", "vtt", "sub", "sup", "lrc"})
_AUDIO_EXTS = frozenset({"mp3", "flac", "aac", "wav", "ogg", "m4a", "opus", "wma"})
_ARCHIVE_EXTS = frozenset({"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "iso"})

_ISO_TIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_FILENAME_LEN = 255

_templates = Environment(
    loader=FileSystemLoader(str(TEMPLATE_PATH)),
    autoescape=True,
)


class PlayerQualityItem(TypedDict):
    """前端播放器单个清晰度选项。"""

    label: str
    url: str
    is_hls: bool
    is_origin: bool


class PlayerFilePayload(TypedDict):
    """前端播放页单个文件条目。"""

    num: int
    name: str
    ext: str
    kind: PlayFileKind
    size_text: str
    expire_text: str
    download_url: str
    qualities: list[PlayerQualityItem]


class _RenameFilePayload(BaseModel):
    num: int
    name: str


@dataclass(frozen=True)
class MagnetPlaySession:
    """单次 WebApp 播放会话快照（受有界 TTL 缓存管理）。"""

    items: tuple[PlayerFilePayload, ...]
    created_at: float
    sources: tuple[tuple[int, DriveResolvedFile], ...] = ()


PLAY_SESSION_CACHE: TimedLoginCache[MagnetPlaySession] = TimedLoginCache(
    timeout=_PLAY_CACHE_TTL_SEC,
    maxsize=_PLAY_CACHE_MAXSIZE,
)


def is_webapp_player_enabled() -> bool:
    """实时读取「通过 WebApp 地址在线观看磁力」配置开关。"""
    raw_val: object = JAV_CONFIG.get_config("pikpak_webapp_player").data
    return isinstance(raw_val, bool) and raw_val


def _extract_extension(item: DriveResolvedFile) -> str:
    candidate = item.name or item.relative_path
    suffix = Path(candidate).suffix.lstrip(".").lower()
    return suffix[:8] if suffix else ""


def _classify_file_kind(ext: str, mime_type: str) -> PlayFileKind:
    lower_mime = mime_type.strip().lower()
    if ext in _VIDEO_EXTS or lower_mime.startswith("video/"):
        return "video"
    if ext in _IMAGE_EXTS or lower_mime.startswith("image/"):
        return "image"
    if ext in _SUBTITLE_EXTS:
        return "subtitle"
    if ext in _AUDIO_EXTS or lower_mime.startswith("audio/"):
        return "audio"
    if ext in _ARCHIVE_EXTS:
        return "archive"
    return "file"


def _format_expire_text(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    matched = _ISO_TIME_RE.match(cleaned)
    if matched is not None:
        return f"{matched.group(2)}-{matched.group(3)} {matched.group(4)}"
    return cleaned[:16]


def _build_video_qualities(item: DriveResolvedFile, ext: str) -> list[PlayerQualityItem]:
    origin_items: list[PlayerQualityItem] = []
    transcoded_items: list[PlayerQualityItem] = []
    seen_urls: set[str] = set()
    used_labels: set[str] = set()

    if item.direct_url:
        seen_urls.add(item.direct_url)
        used_labels.add("原画")
        origin_items.append(
            {
                "label": "原画",
                "url": item.direct_url,
                "is_hls": ".m3u8" in item.direct_url.lower(),
                "is_origin": True,
            }
        )

    for stream in item.media_streams:
        if not stream.url or stream.url in seen_urls:
            continue
        seen_urls.add(stream.url)
        label = stream.label or ("原画" if stream.is_origin else "转码")
        if label in used_labels:
            label = f"{label} (HLS)" if stream.is_hls else f"{label} (流)"
        used_labels.add(label)

        entry: PlayerQualityItem = {
            "label": label,
            "url": stream.url,
            "is_hls": stream.is_hls,
            "is_origin": stream.is_origin,
        }
        if stream.is_origin:
            origin_items.append(entry)
        else:
            transcoded_items.append(entry)

    # 非原生浏览器封装（如 MKV/AVI）优先默认播放兼容转码流，原画保留在清晰度菜单与下载按钮
    if ext not in _NATIVE_BROWSER_VIDEO_EXTS and transcoded_items:
        return [*transcoded_items, *origin_items]
    return [*origin_items, *transcoded_items]


def build_player_file_payload(num: int, item: DriveResolvedFile) -> PlayerFilePayload:
    """将磁力解析结果转换为前端 MD3 播放页条目结构。"""
    ext = _extract_extension(item)
    kind = _classify_file_kind(ext, item.mime_type)
    qualities = _build_video_qualities(item, ext) if kind == "video" else []
    display_name = item.name or Path(item.relative_path).name or f"file-{num}"
    return {
        "num": num,
        "name": display_name,
        "ext": ext.upper() if ext else "FILE",
        "kind": kind,
        "size_text": format_file_size(item.size),
        "expire_text": _format_expire_text(item.expire_at),
        "download_url": item.direct_url,
        "qualities": qualities,
    }


def _validate_rename_target(raw: str) -> tuple[str | None, str | None]:
    cleaned = _CTRL_CHAR_RE.sub("", raw).strip()
    if not cleaned:
        return None, "文件名不能为空"
    if len(cleaned) > _MAX_FILENAME_LEN:
        return None, f"文件名过长（最多 {_MAX_FILENAME_LEN} 个字符）"
    if "/" in cleaned or "\\" in cleaned:
        return None, "文件名不能包含 / 或 \\"
    if cleaned in (".", ".."):
        return None, "文件名无效"
    return cleaned, None


def _rename_payload_fallback(old: PlayerFilePayload, new_name: str) -> PlayerFilePayload:
    ext = Path(new_name).suffix.lstrip(".").lower()[:8]
    kind = _classify_file_kind(ext, "")
    qualities: list[PlayerQualityItem] = list(old["qualities"])
    if kind == "video" and not qualities and old["download_url"]:
        qualities = [
            {
                "label": "原画",
                "url": old["download_url"],
                "is_hls": ".m3u8" in old["download_url"].lower(),
                "is_origin": True,
            }
        ]
    elif kind != "video":
        qualities = []
    return {
        "num": old["num"],
        "name": new_name,
        "ext": ext.upper() if ext else "FILE",
        "kind": kind,
        "size_text": old["size_text"],
        "expire_text": old["expire_text"],
        "download_url": old["download_url"],
        "qualities": qualities,
    }


def create_play_session(files: list[tuple[int, DriveResolvedFile]]) -> tuple[str, str, bool]:
    """创建有界 TTL 的在线播放会话并返回 (token, 播放页 URL, 是否已配置反代域名)。"""
    sources = tuple(files)
    items = tuple(build_player_file_payload(num, item) for num, item in sources)
    token = secrets.token_urlsafe(18)
    PLAY_SESSION_CACHE.set(
        token,
        MagnetPlaySession(items=items, created_at=time.time(), sources=sources),
        ttl=_PLAY_CACHE_TTL_SEC,
    )
    base_url, is_configured = get_webapp_base_url()
    play_url = f"{base_url}/javuid/p/{token}"
    logger.info(f"[JavUID·播放页] 已创建播放会话 items={len(items)}")
    return token, play_url, is_configured


@app.get("/javuid/p/{play_token}")
async def jav_play_page(play_token: str) -> Response:
    if not is_webapp_player_enabled():
        return Response(status_code=404)

    session = PLAY_SESSION_CACHE.get(play_token)
    template = _templates.get_template("jav_player.html")
    if session is None or not session.items:
        return HTMLResponse(
            template.render(
                expired=True,
                play_token="",
                initial_items=[],
                footer_text=CARD_FOOTER_TEXT,
            ),
            headers={"Cache-Control": "no-store"},
        )
    return HTMLResponse(
        template.render(
            expired=False,
            play_token=play_token,
            initial_items=list(session.items),
            footer_text=CARD_FOOTER_TEXT,
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/javuid/play/{play_token}")
async def jav_play_data(play_token: str) -> Response:
    if not is_webapp_player_enabled():
        return Response(status_code=404)

    session = PLAY_SESSION_CACHE.get(play_token)
    if session is None or not session.items:
        return JSONResponse(
            {"status": 1, "ok": False, "msg": "播放链接已失效"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        {"status": 0, "ok": True, "items": list(session.items)},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/javuid/play/{play_token}/rename")
async def jav_play_rename(play_token: str, payload: _RenameFilePayload) -> Response:
    if not is_webapp_player_enabled():
        return Response(status_code=404)

    session = PLAY_SESSION_CACHE.get(play_token)
    if session is None or not session.items:
        return JSONResponse(
            {"status": 1, "ok": False, "msg": "播放链接已失效"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )

    new_name, err = _validate_rename_target(payload.name)
    if err is not None or new_name is None:
        return JSONResponse(
            {"status": 1, "ok": False, "msg": err or "文件名无效"},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )

    target_idx = next((i for i, item in enumerate(session.items) if item["num"] == payload.num), -1)
    if target_idx < 0:
        return JSONResponse(
            {"status": 1, "ok": False, "msg": "未找到对应的文件条目"},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )

    old_item = session.items[target_idx]
    source_idx = next((i for i, (num, _) in enumerate(session.sources) if num == payload.num), -1)
    if source_idx >= 0:
        num, src = session.sources[source_idx]
        updated_src = replace(src, name=new_name)
        updated_item = build_player_file_payload(num, updated_src)
        new_sources = list(session.sources)
        new_sources[source_idx] = (num, updated_src)
        sources_tuple = tuple(new_sources)
    else:
        updated_item = _rename_payload_fallback(old_item, new_name)
        sources_tuple = session.sources

    new_items = list(session.items)
    new_items[target_idx] = updated_item
    remaining_ttl = max(1.0, _PLAY_CACHE_TTL_SEC - (time.time() - session.created_at))
    PLAY_SESSION_CACHE.set(
        play_token,
        MagnetPlaySession(
            items=tuple(new_items),
            created_at=session.created_at,
            sources=sources_tuple,
        ),
        ttl=remaining_ttl,
    )
    logger.info(
        f"[JavUID·播放页] 已重命名会话条目 num={payload.num} kind={old_item['kind']}->{updated_item['kind']}"
    )
    return JSONResponse(
        {"status": 0, "ok": True, "item": updated_item},
        headers={"Cache-Control": "no-store"},
    )
