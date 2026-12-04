from __future__ import annotations

import re
import json
import time
import asyncio
import secrets
from datetime import datetime
from dataclasses import dataclass
from urllib.parse import urlsplit, parse_qsl, quote_plus

import httpx

from gsuid_core.logger import logger

from ..jav_login.pikpak_auth import (
    PIKPAK_DRIVE_HOST,
    PIKPAK_WEB_CLIENT_ID,
    PIKPAK_WEB_CLIENT_VERSION,
    PIKPAK_CAPTCHA_REFRESH_MARGIN,
    PikPakDeviceIdentity,
    ensure_device_identity,
)
from ..utils.database.models import PikPakUser
from ..jav_login.pikpak_service import ensure_pikpak_captcha, ensure_pikpak_session

_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_HASH_RE = re.compile(r"^[A-Za-z2-7]{32}$")
_TOKEN_EXPIRED_CODES = frozenset({16, 4121, 4122})
_CAPTCHA_REJECTED_CODES = frozenset({9, 4002})
_MAX_RECURSION_DEPTH = 8
_MAX_API_ATTEMPTS = 4


@dataclass(frozen=True)
class PikPakMediaStream:
    """PikPak 单个可用清晰度播放流。"""

    label: str
    url: str
    expire_at: str
    is_origin: bool
    is_hls: bool


@dataclass(frozen=True)
class PikPakFileEntry:
    """PikPak 网盘文件或文件夹条目。"""

    file_id: str
    parent_id: str
    kind: str
    name: str
    size: int
    mime_type: str
    file_extension: str
    phase: str
    folder_type: str
    web_content_link: str
    octet_stream_url: str
    octet_stream_expire: str
    media_url: str
    media_expire: str
    media_streams: tuple[PikPakMediaStream, ...] = ()

    @property
    def is_folder(self) -> bool:
        return "folder" in self.kind.lower()

    def best_download_url(self) -> tuple[str, str]:
        if self.web_content_link:
            expire = self.octet_stream_expire or self.media_expire
            return self.web_content_link, expire
        if self.octet_stream_url:
            return self.octet_stream_url, self.octet_stream_expire
        if self.media_url:
            return self.media_url, self.media_expire
        return "", ""


@dataclass(frozen=True)
class PikPakTaskEntry:
    """PikPak 离线下载任务条目。"""

    task_id: str
    name: str
    task_type: str
    phase: str
    message: str
    file_id: str


@dataclass(frozen=True)
class PikPakCollectedFile:
    """扫描临时目录后收集到的待提取直链文件。"""

    file_id: str
    name: str
    relative_path: str
    size: int
    mime_type: str
    file_extension: str


@dataclass(frozen=True)
class PikPakResolvedFile:
    """已提取出 PikPak 直链的单个文件结果。"""

    file_id: str
    name: str
    relative_path: str
    size: int
    mime_type: str
    direct_url: str
    expire_at: str
    media_streams: tuple[PikPakMediaStream, ...] = ()


@dataclass(frozen=True)
class PikPakPreparedJob:
    """离线任务完成并扫描目录后的完整文件清单（供单文件直出或多文件按编号提取）。"""

    owner_user_id: str
    owner_bot_id: str
    account: str
    folder_path: str
    job_folder_id: str
    files: list[PikPakCollectedFile]


@dataclass(frozen=True)
class PikPakResolveResult:
    """一次磁链/链接离线解析的完整返回结果。"""

    account: str
    folder_path: str
    job_folder_id: str
    total_files: int
    files: list[PikPakResolvedFile]
    deleted_temp: bool
    warnings: list[str]


def normalize_magnet_link(raw: str) -> str:
    """清洗磁链：仅保留 xt/dn/tr，且 xt 与 tr 绝不做百分号编码以兼容 PikPak。"""
    cleaned = raw.strip()
    if not cleaned.lower().startswith("magnet:?"):
        return cleaned

    parsed = urlsplit(cleaned)
    pairs = parse_qsl(parsed.query, keep_blank_values=False)
    xt_list: list[str] = []
    dn_list: list[str] = []
    tr_list: list[str] = []

    for key, value in pairs:
        lower_key = key.lower()
        val = value.strip()
        if not val:
            continue
        if lower_key == "xt":
            xt_list.append(val)
        elif lower_key == "dn":
            dn_list.append(val)
        elif lower_key == "tr":
            tr_list.append(val)

    tr_list.sort()
    params: list[str] = []
    for val in xt_list:
        params.append(f"xt={val}")
    for val in dn_list:
        params.append(f"dn={quote_plus(val)}")
    for val in tr_list:
        params.append(f"tr={val}")

    if not params:
        return cleaned
    return "magnet:?" + "&".join(params)


def normalize_parse_source(raw: str) -> str | None:
    """校验并标准化待离线解析的链接（支持 magnet / ed2k / http(s) / ftp / 裸 infohash）。"""
    cleaned = raw.strip().strip("<>\"'`")
    if not cleaned:
        return None
    if _HEX_HASH_RE.match(cleaned) or _BASE32_HASH_RE.match(cleaned):
        return f"magnet:?xt=urn:btih:{cleaned}"
    lower = cleaned.lower()
    if lower.startswith("magnet:?"):
        return normalize_magnet_link(cleaned)
    if lower.startswith(("ed2k://", "http://", "https://", "ftp://")):
        return cleaned
    return None


def format_file_size(size: int) -> str:
    """将字节数格式化为易读体积文本。"""
    if size <= 0:
        return "未知大小"
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(size)
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} B"
    return f"{value:.2f} {units[idx]}"


def _parse_json_dict(raw: bytes) -> dict[str, object] | None:
    if not raw.strip():
        return None
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    out: dict[str, object] = {}
    for k, v in parsed.items():
        if isinstance(k, str):
            out[k] = v
    return out


def _as_dict(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, object] = {}
    for k, v in value.items():
        if isinstance(k, str):
            out[k] = v
    return out


def _str_field(data: dict[str, object], key: str, default: str = "") -> str:
    if key in data:
        val = data[key]
        if isinstance(val, str):
            return val.strip()
    return default


def _int_field(data: dict[str, object], key: str, default: int = 0) -> int:
    if key in data:
        val = data[key]
        if isinstance(val, bool):
            return default
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return default


def _bool_field(data: dict[str, object], key: str) -> bool:
    if key in data:
        val = data[key]
        if isinstance(val, bool):
            return val
    return False


def _extract_api_error(data: dict[str, object] | None, status_code: int) -> tuple[int, str, str] | None:
    if data is None:
        if 200 <= status_code < 300:
            return None
        return 0, "", f"HTTP {status_code}"
    error_name = _str_field(data, "error")
    error_code = _int_field(data, "error_code")
    if not error_name and error_code == 0 and 200 <= status_code < 300:
        return None
    description = _str_field(data, "error_description")
    message = description or error_name or f"HTTP {status_code}"
    return error_code, error_name, message


def _is_hls_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.path.lower().endswith(".m3u8") or ".m3u8" in parsed.query.lower()


def _resolve_stream_label(item: dict[str, object], *, is_origin: bool) -> tuple[str, int]:
    if is_origin:
        return "原画", 100000

    res_name = _str_field(item, "resolution_name").upper()
    height = 0
    if "video" in item:
        video_obj = _as_dict(item["video"])
        if video_obj is not None:
            height = _int_field(video_obj, "height")

    if res_name:
        if res_name in ("4K", "2160P"):
            return "4K", 2160
        if res_name.endswith("P") and res_name[:-1].isdigit():
            return res_name, int(res_name[:-1])
        return res_name, height or 720

    if height >= 2000:
        return "4K", height
    if height > 0:
        return f"{height}P", height

    media_name = _str_field(item, "media_name")
    if media_name:
        return media_name, 0
    return "转码", 0


def _extract_media_streams(data: dict[str, object]) -> tuple[PikPakMediaStream, ...]:
    if "medias" not in data or not isinstance(data["medias"], list):
        return ()

    candidates: list[tuple[int, bool, PikPakMediaStream]] = []
    seen_urls: set[str] = set()
    used_labels: set[str] = set()

    for raw_item in data["medias"]:
        item = _as_dict(raw_item)
        if item is None or "link" not in item:
            continue
        link_obj = _as_dict(item["link"])
        if link_obj is None:
            continue
        url = _str_field(link_obj, "url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        is_origin = _bool_field(item, "is_origin")
        is_hls = _is_hls_url(url)
        expire = _str_field(link_obj, "expire")
        base_label, rank = _resolve_stream_label(item, is_origin=is_origin)
        label = base_label
        if label in used_labels:
            label = f"{base_label} (HLS)" if is_hls else f"{base_label} (MP4)"
        used_labels.add(label)

        candidates.append(
            (
                rank,
                is_hls,
                PikPakMediaStream(
                    label=label,
                    url=url,
                    expire_at=expire,
                    is_origin=is_origin,
                    is_hls=is_hls,
                ),
            )
        )

    candidates.sort(key=lambda entry: (-entry[0], entry[1]))
    return tuple(entry[2] for entry in candidates)


def _pick_best_media_link(data: dict[str, object]) -> tuple[str, str]:
    if "medias" not in data or not isinstance(data["medias"], list):
        return "", ""
    origin_pair: tuple[str, str] | None = None
    default_pair: tuple[str, str] | None = None
    first_pair: tuple[str, str] | None = None

    for raw_item in data["medias"]:
        item = _as_dict(raw_item)
        if item is None or "link" not in item:
            continue
        link_obj = _as_dict(item["link"])
        if link_obj is None:
            continue
        url = _str_field(link_obj, "url")
        if not url:
            continue
        expire = _str_field(link_obj, "expire")
        pair = (url, expire)
        if first_pair is None:
            first_pair = pair
        if _bool_field(item, "is_origin") and origin_pair is None:
            origin_pair = pair
        if _bool_field(item, "is_default") and default_pair is None:
            default_pair = pair

    if origin_pair is not None:
        return origin_pair
    if default_pair is not None:
        return default_pair
    if first_pair is not None:
        return first_pair
    return "", ""


def _parse_file_entry(data: dict[str, object]) -> PikPakFileEntry:
    octet_url = ""
    octet_expire = ""
    if "links" in data:
        links_obj = _as_dict(data["links"])
        if links_obj is not None and "application/octet-stream" in links_obj:
            stream_obj = _as_dict(links_obj["application/octet-stream"])
            if stream_obj is not None:
                octet_url = _str_field(stream_obj, "url")
                octet_expire = _str_field(stream_obj, "expire")

    media_url, media_expire = _pick_best_media_link(data)
    media_streams = _extract_media_streams(data)
    return PikPakFileEntry(
        file_id=_str_field(data, "id"),
        parent_id=_str_field(data, "parent_id"),
        kind=_str_field(data, "kind"),
        name=_str_field(data, "name"),
        size=_int_field(data, "size"),
        mime_type=_str_field(data, "mime_type"),
        file_extension=_str_field(data, "file_extension"),
        phase=_str_field(data, "phase"),
        folder_type=_str_field(data, "folder_type"),
        web_content_link=_str_field(data, "web_content_link"),
        octet_stream_url=octet_url,
        octet_stream_expire=octet_expire,
        media_url=media_url,
        media_expire=media_expire,
        media_streams=media_streams,
    )


def _parse_task_entry(data: dict[str, object]) -> PikPakTaskEntry:
    return PikPakTaskEntry(
        task_id=_str_field(data, "id"),
        name=_str_field(data, "name"),
        task_type=_str_field(data, "type"),
        phase=_str_field(data, "phase"),
        message=_str_field(data, "message"),
        file_id=_str_field(data, "file_id"),
    )


def _build_drive_headers(
    identity: PikPakDeviceIdentity,
    *,
    client_id: str,
    access_token: str,
    captcha_token: str,
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "User-Agent": _BROWSER_USER_AGENT,
        "Authorization": f"Bearer {access_token}",
        "x-client-id": client_id,
        "x-client-version": PIKPAK_WEB_CLIENT_VERSION,
        "x-device-id": identity.device_id,
        "x-device-sign": identity.device_sign,
        "x-net-work-type": "NONE",
        "x-provider-name": "NONE",
    }
    if captcha_token:
        headers["x-captcha-token"] = captcha_token
    return headers


class PikPakDriveClient:
    """PikPak 网盘异步客户端（内置令牌续期与接口级风控签名自动重试）。"""

    def __init__(self, record: PikPakUser, *, proxy: str, timeout: float) -> None:
        self._record = record
        self._proxy = proxy.strip()
        self._timeout = timeout
        self._captcha_token = record.captcha_token
        self._captcha_expires_at = record.captcha_expires_at

    @property
    def account(self) -> str:
        return self._record.account or "PikPak用户"

    def _current_captcha(self) -> str:
        if not self._captcha_token:
            return ""
        if int(time.time()) >= self._captcha_expires_at - PIKPAK_CAPTCHA_REFRESH_MARGIN:
            return ""
        return self._captcha_token

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        payload: dict[str, object] | None = None,
    ) -> dict[str, object] | str:
        url = f"{PIKPAK_DRIVE_HOST}{path}"
        last_error = "PikPak 请求重试次数超限"

        for _ in range(_MAX_API_ATTEMPTS):
            client_id = self._record.client_id.strip() or PIKPAK_WEB_CLIENT_ID
            identity = ensure_device_identity(self._record.device_id, self._record.device_sign)
            headers = _build_drive_headers(
                identity,
                client_id=client_id,
                access_token=self._record.access_token,
                captcha_token=self._current_captcha(),
            )
            try:
                async with httpx.AsyncClient(
                    http2=True,
                    proxy=self._proxy if self._proxy else None,
                    follow_redirects=True,
                    timeout=self._timeout,
                ) as client:
                    resp = await client.request(
                        method,
                        url,
                        headers=headers,
                        params=query,
                        json=payload,
                    )
            except httpx.HTTPError as exc:
                return f"请求 PikPak 网盘接口失败（请检查代理配置 proxy）：{exc}"

            data = _parse_json_dict(resp.content)
            api_err = _extract_api_error(data, resp.status_code)
            if api_err is None:
                return data if data is not None else {}

            error_code, _, message = api_err
            last_error = f"{message} (code={error_code})" if error_code else message

            if resp.status_code == 401 or error_code in _TOKEN_EXPIRED_CODES:
                refreshed = await ensure_pikpak_session(
                    self._record.user_id,
                    self._record.bot_id,
                    force_refresh=True,
                )
                if isinstance(refreshed, str):
                    return refreshed
                self._record = refreshed
                self._captcha_token = refreshed.captcha_token
                self._captcha_expires_at = refreshed.captcha_expires_at
                continue

            if error_code in _CAPTCHA_REJECTED_CODES:
                action = f"{method.upper()}:{path}"
                cap = await ensure_pikpak_captcha(self._record, action=action, force_refresh=True)
                if isinstance(cap, str):
                    return cap
                self._captcha_token = cap.captcha_token
                self._captcha_expires_at = cap.expires_at
                continue

            if error_code == 10 or resp.status_code == 429:
                await asyncio.sleep(2.0)
                continue

            return f"PikPak 接口返回错误：{last_error}"

        return f"PikPak 接口请求失败：{last_error}"

    async def list_files(self, parent_id: str) -> list[PikPakFileEntry] | str:
        filters = json.dumps(
            {
                "trashed": {"eq": False},
                "phase": {"eq": "PHASE_TYPE_COMPLETE"},
            },
            separators=(",", ":"),
        )
        files: list[PikPakFileEntry] = []
        page_token = ""

        while True:
            query: dict[str, str] = {
                "thumbnail_size": "SIZE_MEDIUM",
                "limit": "200",
                "with_audit": "true",
                "filters": filters,
            }
            if parent_id:
                query["parent_id"] = parent_id
            if page_token:
                query["page_token"] = page_token

            data = await self._request_json("GET", "/drive/v1/files", query=query)
            if isinstance(data, str):
                return data

            if "files" in data and isinstance(data["files"], list):
                for raw_file in data["files"]:
                    file_dict = _as_dict(raw_file)
                    if file_dict is not None:
                        files.append(_parse_file_entry(file_dict))

            next_token = _str_field(data, "next_page_token")
            if not next_token or next_token == page_token:
                break
            page_token = next_token

        return files

    async def create_folder(self, name: str, parent_id: str) -> PikPakFileEntry | str:
        payload: dict[str, object] = {
            "kind": "drive#folder",
            "name": name,
            "parent_id": parent_id,
        }
        data = await self._request_json("POST", "/drive/v1/files", payload=payload)
        if isinstance(data, str):
            return data

        if "file" in data:
            file_dict = _as_dict(data["file"])
            if file_dict is not None:
                entry = _parse_file_entry(file_dict)
                if entry.file_id:
                    return entry

        # 响应缺少 file.id 时回查父目录确认是否已幂等建好
        siblings = await self.list_files(parent_id)
        if isinstance(siblings, str):
            return siblings
        for item in siblings:
            if item.is_folder and item.name == name:
                return item
        return f"创建 PikPak 文件夹「{name}」失败：未返回目录 ID"

    async def ensure_folder_path(self, folder_path: str) -> tuple[str, list[str]] | str:
        parts = [seg.strip() for seg in re.split(r"[/\\]+", folder_path) if seg.strip()]
        parent_id = ""
        for depth, part in enumerate(parts):
            children = await self.list_files(parent_id)
            if isinstance(children, str):
                return children
            found_id = ""
            is_my_pack = depth == 0 and part.lower() == "my pack"
            for child in children:
                if not child.is_folder:
                    continue
                if child.name == part or (is_my_pack and child.folder_type.upper() == "DOWNLOAD"):
                    found_id = child.file_id
                    break
            if not found_id:
                created = await self.create_folder(part, parent_id)
                if isinstance(created, str):
                    return created
                found_id = created.file_id
            parent_id = found_id
        return parent_id, parts

    async def create_offline_task(self, source_url: str, parent_id: str) -> PikPakTaskEntry | str:
        payload: dict[str, object] = {
            "kind": "drive#file",
            "name": "",
            "upload_type": "UPLOAD_TYPE_URL",
            "url": {"url": source_url},
            "folder_type": "" if parent_id else "DOWNLOAD",
            "parent_id": parent_id,
        }
        data = await self._request_json("POST", "/drive/v1/files", payload=payload)
        if isinstance(data, str):
            return data

        task_dict = _as_dict(data["task"]) if "task" in data else None
        task = (
            _parse_task_entry(task_dict)
            if task_dict is not None
            else PikPakTaskEntry(task_id="", name="", task_type="offline", phase="", message="", file_id="")
        )
        if not task.file_id and "file" in data:
            file_dict = _as_dict(data["file"])
            if file_dict is not None:
                fallback_fid = _str_field(file_dict, "id")
                if fallback_fid:
                    return PikPakTaskEntry(
                        task_id=task.task_id,
                        name=task.name,
                        task_type=task.task_type,
                        phase=task.phase,
                        message=task.message,
                        file_id=fallback_fid,
                    )
        return task

    async def list_offline_tasks(self) -> list[PikPakTaskEntry] | str:
        filters = json.dumps(
            {
                "phase": {
                    "in": "PHASE_TYPE_PENDING,PHASE_TYPE_RUNNING,PHASE_TYPE_COMPLETE,PHASE_TYPE_ERROR",
                }
            },
            separators=(",", ":"),
        )
        tasks: list[PikPakTaskEntry] = []
        page_token = ""

        while True:
            query: dict[str, str] = {
                "type": "offline",
                "thumbnail_size": "SIZE_SMALL",
                "limit": "200",
                "with": "reference_resource",
                "filters": filters,
            }
            if page_token:
                query["page_token"] = page_token

            data = await self._request_json("GET", "/drive/v1/tasks", query=query)
            if isinstance(data, str):
                return data

            if "tasks" in data and isinstance(data["tasks"], list):
                for raw_task in data["tasks"]:
                    task_dict = _as_dict(raw_task)
                    if task_dict is not None:
                        tasks.append(_parse_task_entry(task_dict))

            next_token = _str_field(data, "next_page_token")
            if not next_token or next_token == page_token:
                break
            page_token = next_token

        return tasks

    async def get_file(self, file_id: str) -> PikPakFileEntry | str:
        query = {
            "_magic": "2021",
            "usage": "FETCH",
            "thumbnail_size": "SIZE_LARGE",
        }
        data = await self._request_json("GET", f"/drive/v1/files/{file_id}", query=query)
        if isinstance(data, str):
            return data
        return _parse_file_entry(data)

    async def wait_for_download_url(
        self,
        file_id: str,
        *,
        timeout: float = 24.0,
        poll_interval: float = 3.0,
    ) -> PikPakFileEntry | str:
        deadline = time.monotonic() + max(timeout, 5.0)
        last_err = ""
        while True:
            entry = await self.get_file(file_id)
            if isinstance(entry, PikPakFileEntry):
                url, _ = entry.best_download_url()
                if url:
                    return entry
            else:
                last_err = entry

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if last_err:
                    return f"获取文件直链超时：{last_err}"
                return "获取文件直链超时：PikPak 返回的直链为空"
            await asyncio.sleep(min(poll_interval, remaining))

    async def collect_files_recursive(
        self,
        parent_id: str,
        prefix: str = "",
        depth: int = 0,
    ) -> list[PikPakCollectedFile] | str:
        if depth > _MAX_RECURSION_DEPTH:
            return []
        entries = await self.list_files(parent_id)
        if isinstance(entries, str):
            return entries

        collected: list[PikPakCollectedFile] = []
        for entry in entries:
            rel_path = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.is_folder:
                children = await self.collect_files_recursive(entry.file_id, rel_path, depth + 1)
                if isinstance(children, str):
                    return children
                collected.extend(children)
            else:
                collected.append(
                    PikPakCollectedFile(
                        file_id=entry.file_id,
                        name=entry.name,
                        relative_path=rel_path,
                        size=entry.size,
                        mime_type=entry.mime_type,
                        file_extension=entry.file_extension,
                    )
                )
        return collected

    async def delete_files(self, file_ids: list[str]) -> str | None:
        unique_ids = list(dict.fromkeys(fid.strip() for fid in file_ids if fid.strip()))
        if not unique_ids:
            return None
        payload: dict[str, object] = {"ids": unique_ids}
        trash_res = await self._request_json("POST", "/drive/v1/files:batchTrash", payload=payload)
        if isinstance(trash_res, str):
            return trash_res
        del_res = await self._request_json("POST", "/drive/v1/files:batchDelete", payload=payload)
        if isinstance(del_res, str):
            return del_res
        return None


def _items_signature(items: list[PikPakCollectedFile]) -> str:
    ordered = sorted(items, key=lambda x: (x.relative_path, x.file_id))
    return "|".join(f"{item.file_id}:{item.size}" for item in ordered)


async def _lookup_task(client: PikPakDriveClient, task_id: str) -> PikPakTaskEntry | None | str:
    tasks = await client.list_offline_tasks()
    if isinstance(tasks, str):
        return tasks
    for task in tasks:
        if task.task_id == task_id:
            return task
    return None


async def _collect_by_file_id_fallback(
    client: PikPakDriveClient,
    file_id: str,
) -> list[PikPakCollectedFile] | str:
    entry = await client.get_file(file_id)
    if isinstance(entry, str):
        return entry
    if entry.is_folder:
        return await client.collect_files_recursive(entry.file_id, entry.name)
    if not entry.file_id:
        return []
    return [
        PikPakCollectedFile(
            file_id=entry.file_id,
            name=entry.name,
            relative_path=entry.name,
            size=entry.size,
            mime_type=entry.mime_type,
            file_extension=entry.file_extension,
        )
    ]


async def _wait_for_transferred_files(
    client: PikPakDriveClient,
    *,
    folder_id: str,
    task: PikPakTaskEntry,
    parse_timeout: float,
    poll_interval: float,
) -> list[PikPakCollectedFile] | str:
    deadline = time.monotonic() + max(parse_timeout, 15.0)
    last_signature = ""
    stable_count = 0

    while True:
        items_or_err = await client.collect_files_recursive(folder_id)
        items: list[PikPakCollectedFile] = items_or_err if isinstance(items_or_err, list) else []

        if not task.task_id and items:
            sig = _items_signature(items)
            if sig == last_signature:
                stable_count += 1
            else:
                last_signature = sig
                stable_count = 1
            if stable_count >= 2:
                return items

        if task.task_id:
            current_task = await _lookup_task(client, task.task_id)
            if isinstance(current_task, PikPakTaskEntry):
                if current_task.phase == "PHASE_TYPE_ERROR":
                    reason = current_task.message or "PikPak 云端离线任务失败"
                    return f"离线任务失败：{reason}"
                if current_task.phase == "PHASE_TYPE_COMPLETE":
                    if items:
                        return items
                    rechecked = await client.collect_files_recursive(folder_id)
                    if isinstance(rechecked, list) and rechecked:
                        return rechecked
                    fallback_fid = current_task.file_id or task.file_id
                    if fallback_fid:
                        fallback_items = await _collect_by_file_id_fallback(client, fallback_fid)
                        if isinstance(fallback_items, list) and fallback_items:
                            return fallback_items

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if items:
                return items
            return (
                f"等待 PikPak 离线完成超时（{int(parse_timeout)} 秒）。"
                f"若是冷门无云端缓存的资源，文件仍在 PikPak 后台下载中，稍后可在网盘目录查看。"
            )
        await asyncio.sleep(min(poll_interval, remaining))


async def submit_and_collect_pikpak_link(
    record: PikPakUser,
    raw_link: str,
    *,
    root_folder: str,
    proxy: str,
    timeout: float,
    parse_timeout: float,
    poll_interval: float,
) -> PikPakPreparedJob | str:
    """提交离线任务、等待云端缓存完成并返回目标目录内的完整文件列表。"""
    source_url = normalize_parse_source(raw_link)
    if source_url is None:
        return "链接格式不支持，请提供 magnet:? 磁链、40位 InfoHash、ed2k:// 或 http(s):// 下载链接。"

    client = PikPakDriveClient(record, proxy=proxy, timeout=timeout)

    root_res = await client.ensure_folder_path(root_folder)
    if isinstance(root_res, str):
        return f"准备 PikPak 解析目录失败：{root_res}"
    root_id, root_parts = root_res

    job_folder_name = f"job-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    job_folder = await client.create_folder(job_folder_name, root_id)
    if isinstance(job_folder, str):
        return f"创建任务临时目录失败：{job_folder}"

    folder_display = "/".join([*root_parts, job_folder_name])
    logger.info(f"[JavUID·PikPak] 提交离线解析任务 folder={folder_display} user_id={record.user_id}")

    task_or_err = await client.create_offline_task(source_url, job_folder.file_id)
    if isinstance(task_or_err, str):
        await client.delete_files([job_folder.file_id])
        return f"提交 PikPak 离线任务失败：{task_or_err}"

    collected_or_err = await _wait_for_transferred_files(
        client,
        folder_id=job_folder.file_id,
        task=task_or_err,
        parse_timeout=parse_timeout,
        poll_interval=poll_interval,
    )
    if isinstance(collected_or_err, str):
        return collected_or_err

    if not collected_or_err:
        return "PikPak 离线任务已完成，但目标目录中未检测到可用文件。"

    return PikPakPreparedJob(
        owner_user_id=record.user_id,
        owner_bot_id=record.bot_id,
        account=client.account,
        folder_path=folder_display,
        job_folder_id=job_folder.file_id,
        files=collected_or_err,
    )


async def fetch_pikpak_direct_links(
    record: PikPakUser,
    items: list[PikPakCollectedFile],
    *,
    proxy: str,
    timeout: float,
) -> tuple[list[PikPakResolvedFile], list[str]]:
    """按需为选中的文件列表逐个拉取新鲜 PikPak 直链。"""
    client = PikPakDriveClient(record, proxy=proxy, timeout=timeout)
    resolved_files: list[PikPakResolvedFile] = []
    warnings: list[str] = []

    for idx, item in enumerate(items):
        if idx > 0:
            await asyncio.sleep(0.35)
        detail = await client.wait_for_download_url(item.file_id)
        if isinstance(detail, str):
            warnings.append(f"{item.name}：{detail}")
            continue
        direct_url, expire_at = detail.best_download_url()
        if not direct_url:
            warnings.append(f"{item.name}：PikPak 返回的直链为空")
            continue
        resolved_files.append(
            PikPakResolvedFile(
                file_id=item.file_id,
                name=detail.name or item.name,
                relative_path=item.relative_path,
                size=detail.size or item.size,
                mime_type=detail.mime_type or item.mime_type,
                direct_url=direct_url,
                expire_at=expire_at,
                media_streams=detail.media_streams,
            )
        )
    return resolved_files, warnings


async def delete_pikpak_folder(
    record: PikPakUser,
    folder_id: str,
    *,
    proxy: str,
    timeout: float,
) -> str | None:
    """清理指定 PikPak 临时目录（先移入回收站再彻底删除）。"""
    client = PikPakDriveClient(record, proxy=proxy, timeout=timeout)
    return await client.delete_files([folder_id])


async def resolve_pikpak_link(
    record: PikPakUser,
    raw_link: str,
    *,
    root_folder: str,
    proxy: str,
    timeout: float,
    parse_timeout: float,
    poll_interval: float,
    max_files: int,
    auto_delete: bool,
) -> PikPakResolveResult | str:
    """一次性执行提交、等待与提取直链（供单次直出或外部直接调用）。"""
    prepared = await submit_and_collect_pikpak_link(
        record,
        raw_link,
        root_folder=root_folder,
        proxy=proxy,
        timeout=timeout,
        parse_timeout=parse_timeout,
        poll_interval=poll_interval,
    )
    if isinstance(prepared, str):
        return prepared

    ordered = sorted(prepared.files, key=lambda item: (-item.size, item.relative_path))
    resolved_files, warnings = await fetch_pikpak_direct_links(
        record,
        ordered[: max(1, max_files)],
        proxy=proxy,
        timeout=timeout,
    )
    if not resolved_files:
        detail_hint = "；".join(warnings[:2]) if warnings else "未获取到有效下载直链"
        return f"提取 PikPak 文件直链失败：{detail_hint}"

    deleted_temp = False
    if auto_delete:
        del_err = await delete_pikpak_folder(record, prepared.job_folder_id, proxy=proxy, timeout=timeout)
        if del_err is None:
            deleted_temp = True
        else:
            warnings.append(f"清理临时目录失败：{del_err}")

    return PikPakResolveResult(
        account=prepared.account,
        folder_path=prepared.folder_path,
        job_folder_id=prepared.job_folder_id,
        total_files=len(prepared.files),
        files=resolved_files,
        deleted_temp=deleted_temp,
        warnings=warnings,
    )
