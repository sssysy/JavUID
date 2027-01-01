from __future__ import annotations

import io
import re
import math
from urllib.parse import quote, urljoin

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.utils.image.image_io import sniff_image_mime

from .whos_api import WhosMatchItem, WhosSearchResult

AVSCAN_BASE_URL = "https://www.avscan.cc"
AVSCAN_SEARCH_URL = f"{AVSCAN_BASE_URL}/search"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_MAX_SIDE = 1024
_JPEG_QUALITY = 85
_MIN_IMAGE_BYTES = 100
_MAX_VIDEOS = 5
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_COVER_STEM_RE = re.compile(r"^(.+)_cover_(?:full|left|right)$")


def _prepare_avscan_image_sync(image_bytes: bytes) -> tuple[bytes, str, str] | str:
    """按 avscan.cc 前端规范将最长边缩放到 1024px 并编码为 JPEG。"""
    mime = sniff_image_mime(image_bytes)
    final_bytes = image_bytes
    filename = "query.png" if mime == "image/png" else "query.jpg"
    content_type = mime or "image/jpeg"

    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            w, h = img.size
            longest = max(w, h)
            if longest > _MAX_SIDE and longest > 0:
                ratio = _MAX_SIDE / float(longest)
                new_w = max(1, round(w * ratio))
                new_h = max(1, round(h * ratio))
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            rgb = img if img.mode == "RGB" else img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
            final_bytes = buf.getvalue()
            filename = "query.jpg"
            content_type = "image/jpeg"
    except (UnidentifiedImageError, OSError, ValueError):
        pass

    if len(final_bytes) < _MIN_IMAGE_BYTES:
        return "图片数据过小或无法读取，请发送清晰有效的图片"
    return final_bytes, filename, content_type


@to_thread
def prepare_avscan_image(image_bytes: bytes) -> tuple[bytes, str, str] | str:
    return _prepare_avscan_image_sync(image_bytes)


def _frame_stem(image_name: str) -> str:
    name = image_name.rsplit("/", 1)[-1]
    dot_idx = name.rfind(".")
    return name[:dot_idx] if dot_idx > 0 else name


def parse_avscan_timestamp(image_name: str) -> str:
    """从 avscan.cc 帧文件名解析时间点（封面帧返回“封面”）。"""
    cleaned = image_name.strip()
    if not cleaned:
        return ""
    base = _frame_stem(cleaned)
    if _COVER_STEM_RE.match(base):
        return "封面"
    idx = base.rfind("_")
    if idx == -1:
        return ""
    ts = base[idx + 1 :].replace("-", ":").strip()
    return ts if ts else ""


def build_avscan_thumb_url(code: str, frame: dict[str, object]) -> str:
    """构造 avscan.cc 帧缩略图地址（优先使用服务端返回的带 token 路径）。"""
    raw_thumb = frame.get("thumb")
    if isinstance(raw_thumb, str) and raw_thumb.strip():
        return urljoin(AVSCAN_BASE_URL, raw_thumb.strip())

    raw_name = frame.get("image_name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ""
    base = _frame_stem(raw_name.strip())
    if not base:
        return ""
    cover_match = _COVER_STEM_RE.match(base)
    if cover_match is not None:
        return f"{AVSCAN_BASE_URL}/thumb/covers/{quote(cover_match.group(1), safe='')}.webp"
    if not code:
        return ""
    return f"{AVSCAN_BASE_URL}/thumb/{quote(code, safe='')}/{quote(base, safe='')}.webp"


def build_avscan_detail_url(code: str) -> str:
    """构造 avscan.cc 官方跳转链接（服务端 302 跳转至对应影片页）。"""
    cleaned = code.strip()
    if not _CODE_RE.fullmatch(cleaned):
        return ""
    return f"{AVSCAN_BASE_URL}/go/m/zh/{cleaned.lower()}?s=r"


def _format_similarity(raw_sim: object) -> str:
    if isinstance(raw_sim, bool) or not isinstance(raw_sim, (int, float)):
        return "未知"
    value = float(raw_sim)
    if not math.isfinite(value):
        return "未知"
    clamped = max(0.0, min(100.0, value))
    return f"{clamped:.2f}%"


def parse_avscan_response(payload: object) -> WhosSearchResult | str:
    """解析 avscan.cc `/search` 返回的 JSON 数据。"""
    if not isinstance(payload, dict):
        return "avscan.cc 返回格式异常"

    raw_results = payload.get("results")
    if raw_results is None:
        return WhosSearchResult(result_url="", items=[], total_count=0)
    if not isinstance(raw_results, list):
        return "avscan.cc 响应中的 results 字段格式异常"

    items: list[WhosMatchItem] = []
    for entry in raw_results[:_MAX_VIDEOS]:
        if not isinstance(entry, dict):
            continue
        raw_code = entry.get("video_code")
        code = raw_code.strip() if isinstance(raw_code, str) and raw_code.strip() else "未知番号"
        similarity = _format_similarity(entry.get("best_similarity"))
        detail_url = build_avscan_detail_url(code)

        frame_url = ""
        timestamp = ""
        raw_frames = entry.get("frames")
        if isinstance(raw_frames, list) and raw_frames and isinstance(raw_frames[0], dict):
            first_frame: dict[str, object] = {}
            for k, v in raw_frames[0].items():
                if isinstance(k, str):
                    first_frame[k] = v
            frame_url = build_avscan_thumb_url(code, first_frame)
            raw_name = first_frame.get("image_name")
            if isinstance(raw_name, str):
                timestamp = parse_avscan_timestamp(raw_name)

        items.append(
            WhosMatchItem(
                code=code,
                similarity=similarity,
                detail_url=detail_url,
                frame_url=frame_url,
                timestamp=timestamp,
            )
        )

    return WhosSearchResult(
        result_url="",
        items=items,
        total_count=len(items),
    )


def _format_avscan_http_error(resp: httpx.Response) -> str:
    if resp.status_code == 429:
        return "avscan.cc 搜索过于频繁，已触发限流保护，请稍候几秒后再试"
    if resp.status_code == 403:
        cf_mitigated = resp.headers.get("cf-mitigated", "")
        if cf_mitigated or "Just a moment" in resp.text or "challenges.cloudflare.com" in resp.text:
            logger.warning(
                "[JavUID] 访问 avscan.cc 触发 Cloudflare 质询拦截（HTTP 403），"
                "可尝试在插件配置中勾选 avscan.cc 代理，或将搜图引擎切换为 whos.tv"
            )
            return "搜图服务暂时受限（HTTP 403），请稍后再试或联系管理员。"
    detail = ""
    try:
        err_payload = resp.json()
        if isinstance(err_payload, dict) and isinstance(err_payload.get("detail"), str):
            detail = err_payload["detail"].strip()
    except ValueError:
        pass
    if detail:
        return f"avscan.cc 搜图失败（HTTP {resp.status_code}）：{detail}"
    return f"avscan.cc 搜图失败（HTTP {resp.status_code}）"


async def search_image_on_avscan(
    image_bytes: bytes,
    *,
    proxy: str = "",
    timeout: float = 30.0,
) -> WhosSearchResult | str:
    """使用纯 httpx 调用 avscan.cc `/search` 同步以图搜番接口。"""
    prepared = await prepare_avscan_image(image_bytes)
    if isinstance(prepared, str):
        return prepared
    upload_bytes, filename, content_type = prepared
    cleaned_proxy = proxy.strip()

    try:
        async with httpx.AsyncClient(
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
            proxy=cleaned_proxy if cleaned_proxy else None,
            follow_redirects=True,
            timeout=timeout,
        ) as client:
            resp = await client.post(
                AVSCAN_SEARCH_URL,
                files={"file": (filename, upload_bytes, content_type)},
            )
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID] 请求 avscan.cc 失败: {exc}")
        return "搜图请求失败，请稍后重试。"

    if resp.status_code != 200:
        return _format_avscan_http_error(resp)

    try:
        payload: object = resp.json()
    except ValueError:
        return f"avscan.cc 返回了非 JSON 响应（HTTP {resp.status_code}）"
    return parse_avscan_response(payload)
