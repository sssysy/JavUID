from __future__ import annotations

import re
import json
import time
import asyncio
import secrets
from pathlib import Path
from datetime import datetime
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import httpx

from gsuid_core.logger import logger

from .drive_models import (
    DriveMediaStream,
    DrivePreparedJob,
    DriveResolvedFile,
    DriveCollectedFile,
    normalize_parse_source,
)
from ..jav_config.jav_config import PROVIDER_GUANGYAPAN
from ..utils.database.models import CloudDriveUser
from ..jav_login.drive_service import ensure_drive_session
from ..jav_login.guangyapan_auth import (
    GUANGYAPAN_API_HOST,
    ensure_device_identity,
)

_API_RATE_INTERVAL_SEC = 0.5
_MAX_RECURSION_DEPTH = 8
_MAX_API_ATTEMPTS = 4
_PAGE_SIZE = 100
_OFFLINE_STATUS_QUEUED = 0
_OFFLINE_STATUS_RUNNING = 1
_OFFLINE_STATUS_COMPLETED = 2
_OFFLINE_STATUS_FAILED = 3
_OFFLINE_STATUS_CANCELED = 4
_OFFLINE_STATUS_PARTIALLY_COMPLETED = 5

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


@dataclass(frozen=True)
class GuangYaPanFileEntry:
    """光鸭云盘文件或文件夹条目。"""

    file_id: str
    parent_id: str
    name: str
    size: int
    res_type: int

    @property
    def is_folder(self) -> bool:
        return self.res_type == 2

    @property
    def file_extension(self) -> str:
        return Path(self.name).suffix.lstrip(".").lower()


@dataclass(frozen=True)
class GuangYaPanSubfile:
    """BT/磁链预解析后的单个子文件元数据。"""

    name: str
    file_index: int
    size: int


@dataclass(frozen=True)
class GuangYaPanResolveData:
    """光鸭云盘 /cloudcollection/v1/resolve_res 响应数据。"""

    res_type: int
    url: str
    bt_file_name: str
    subfiles: tuple[GuangYaPanSubfile, ...]

    def default_name(self, fallback_url: str) -> str:
        if self.bt_file_name:
            return self.bt_file_name
        parsed = urlsplit(fallback_url)
        tail = Path(parsed.path).name.strip()
        if tail and tail not in (".", "/"):
            return unquote(tail)
        return "offline_download"

    def file_indexes(self) -> list[int]:
        if not self.subfiles:
            return []
        return [item.file_index for item in self.subfiles]


@dataclass(frozen=True)
class GuangYaPanTaskEntry:
    """光鸭云盘离线任务条目。"""

    task_id: str
    file_name: str
    total_size: int
    status: int
    progress: int
    file_id: str
    is_dir: bool
    exist: bool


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
        if isinstance(val, str) and val.strip().lstrip("-").isdigit():
            return int(val.strip())
    return default


def _bool_field(data: dict[str, object], key: str) -> bool:
    if key in data:
        val = data[key]
        if isinstance(val, bool):
            return val
    return False


def _is_success_msg(msg: str) -> bool:
    cleaned = msg.strip()
    return cleaned == "" or cleaned.lower() == "success"


def _is_api_success(data: dict[str, object]) -> bool:
    code = _int_field(data, "code", 0)
    msg = _str_field(data, "msg")
    if code != 0:
        return False
    return _is_success_msg(msg)


def _format_api_error(data: dict[str, object]) -> str:
    code = _int_field(data, "code", 0)
    msg = _str_field(data, "msg")
    if msg and code:
        return f"{msg} (code={code})"
    if msg:
        return msg
    if code:
        return f"code={code}"
    return "未知错误"


def _is_hls_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.path.lower().endswith(".m3u8") or ".m3u8" in parsed.query.lower()


def _is_video_file(name: str, mime_type: str = "") -> bool:
    if mime_type.strip().lower().startswith("video/"):
        return True
    ext = Path(name).suffix.lstrip(".").lower()
    return ext in _VIDEO_EXTS


def _resolve_vod_label(height: int, resolution_name: str, *, is_origin: bool) -> tuple[str, int]:
    if is_origin:
        return "原画", 100000
    clean_res = resolution_name.strip().upper()
    if clean_res:
        if clean_res in ("4K", "2160P"):
            return "4K", 2160
        if clean_res.endswith("P") and clean_res[:-1].isdigit():
            return clean_res, int(clean_res[:-1])
        return clean_res, height or 720
    if height >= 4320:
        return "8K", height
    if height >= 2000:
        return "4K", height
    if height > 0:
        return f"{height}P", height
    return "转码", 0


class GuangYaPanDriveClient:
    """光鸭云盘异步客户端（支持令牌自动续签、按端点限流、离线解析与多清晰度提取）。"""

    def __init__(self, record: CloudDriveUser, *, proxy: str, timeout: float) -> None:
        self._record = record
        self._proxy = proxy.strip()
        self._timeout = timeout
        self._endpoint_last_ts: dict[str, float] = {}

    @property
    def account(self) -> str:
        return self._record.account or "光鸭用户"

    async def _rate_limit_wait(self, path: str) -> None:
        now = time.monotonic()
        last = self._endpoint_last_ts.get(path, 0.0)
        gap = _API_RATE_INTERVAL_SEC - (now - last)
        if gap > 0:
            await asyncio.sleep(gap)
        self._endpoint_last_ts[path] = time.monotonic()

    async def _post_api(
        self,
        path: str,
        payload: dict[str, object] | None = None,
    ) -> dict[str, object] | str:
        url = f"{GUANGYAPAN_API_HOST}{path}"
        last_error = "网盘请求重试次数超限"

        for _ in range(_MAX_API_ATTEMPTS):
            await self._rate_limit_wait(path)
            identity = ensure_device_identity(self._record.device_id, self._record.device_sign)
            headers: dict[str, str] = {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._record.access_token}",
                "Did": identity.device_id,
                "Dt": "4",
            }
            try:
                async with httpx.AsyncClient(
                    http2=True,
                    proxy=self._proxy if self._proxy else None,
                    follow_redirects=True,
                    timeout=self._timeout,
                ) as client:
                    resp = await client.post(url, headers=headers, json=payload if payload is not None else {})
            except httpx.HTTPError as exc:
                logger.warning(f"[JavUID·光鸭云盘] 请求网盘接口失败 path={path}: {exc}")
                return "请求网盘接口失败，请稍后重试。"

            if resp.status_code in (401, 403):
                refreshed = await ensure_drive_session(
                    self._record.user_id,
                    self._record.bot_id,
                    PROVIDER_GUANGYAPAN,
                    force_refresh=True,
                )
                if isinstance(refreshed, str):
                    return refreshed
                self._record = refreshed
                continue

            if resp.status_code == 429:
                last_error = "接口触发频率限制 (HTTP 429)"
                await asyncio.sleep(2.0)
                continue

            data = _parse_json_dict(resp.content)
            if resp.status_code < 200 or resp.status_code >= 300:
                if data is not None:
                    last_error = _format_api_error(data)
                else:
                    last_error = f"HTTP {resp.status_code}"
                return f"网盘接口返回错误：{last_error}"

            if data is None:
                return {}
            return data

        return f"网盘接口请求失败：{last_error}"

    async def list_files(self, parent_id: str) -> list[GuangYaPanFileEntry] | str:
        entries: list[GuangYaPanFileEntry] = []
        for page in range(1000):
            data = await self._post_api(
                "/userres/v1/file/get_file_list",
                {
                    "parentId": parent_id,
                    "page": page,
                    "pageSize": _PAGE_SIZE,
                    "orderBy": 3,
                    "sortType": 1,
                },
            )
            if isinstance(data, str):
                return data
            if not _is_api_success(data):
                return f"列举目录失败：{_format_api_error(data)}"

            body = _as_dict(data["data"]) if "data" in data else None
            if body is None:
                break
            raw_list = body["list"] if "list" in body and isinstance(body["list"], list) else []
            total = _int_field(body, "total", 0)
            for raw_item in raw_list:
                item = _as_dict(raw_item)
                if item is None:
                    continue
                entries.append(
                    GuangYaPanFileEntry(
                        file_id=_str_field(item, "fileId"),
                        parent_id=_str_field(item, "parentId", parent_id),
                        name=_str_field(item, "fileName"),
                        size=_int_field(item, "fileSize"),
                        res_type=_int_field(item, "resType"),
                    )
                )
            if len(raw_list) < _PAGE_SIZE:
                break
            if total > 0 and len(entries) >= total:
                break
        return entries

    async def create_folder(self, name: str, parent_id: str) -> GuangYaPanFileEntry | str:
        data = await self._post_api(
            "/nd.bizuserres.s/v1/file/create_dir",
            {
                "parentId": parent_id,
                "dirName": name,
            },
        )
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"创建文件夹「{name}」失败：{_format_api_error(data)}"

        body = _as_dict(data["data"]) if "data" in data else None
        if body is not None:
            fid = _str_field(body, "fileId")
            if fid:
                return GuangYaPanFileEntry(
                    file_id=fid,
                    parent_id=parent_id,
                    name=_str_field(body, "fileName", name) or name,
                    size=0,
                    res_type=_int_field(body, "resType", 2) or 2,
                )

        siblings = await self.list_files(parent_id)
        if isinstance(siblings, str):
            return siblings
        for item in siblings:
            if item.is_folder and item.name == name:
                return item
        return f"创建文件夹「{name}」失败：未返回目录 ID"

    async def ensure_folder_path(self, folder_path: str) -> tuple[str, list[str]] | str:
        parts = [seg.strip() for seg in re.split(r"[/\\]+", folder_path) if seg.strip()]
        parent_id = ""
        for part in parts:
            children = await self.list_files(parent_id)
            if isinstance(children, str):
                return children
            found_id = ""
            for child in children:
                if child.is_folder and child.name == part:
                    found_id = child.file_id
                    break
            if not found_id:
                created = await self.create_folder(part, parent_id)
                if isinstance(created, str):
                    return created
                found_id = created.file_id
            parent_id = found_id
        return parent_id, parts

    async def resolve_offline_resource(self, source_url: str) -> GuangYaPanResolveData | str:
        data = await self._post_api(
            "/cloudcollection/v1/resolve_res",
            {"url": source_url},
        )
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"预解析离线资源失败：{_format_api_error(data)}"

        body = _as_dict(data["data"]) if "data" in data else None
        if body is None:
            return GuangYaPanResolveData(res_type=0, url=source_url, bt_file_name="", subfiles=())

        res_type = _int_field(body, "resType")
        resolved_url = _str_field(body, "url") or source_url
        bt_info = _as_dict(body["btResInfo"]) if "btResInfo" in body else None
        if bt_info is None:
            for alt_key in ("urlResInfo", "emuleResInfo"):
                if alt_key in body:
                    alt = _as_dict(body[alt_key])
                    if alt is not None:
                        bt_info = alt
                        break

        bt_name = _str_field(bt_info, "fileName") if bt_info is not None else ""
        subfiles: list[GuangYaPanSubfile] = []
        if bt_info is not None and "subfiles" in bt_info and isinstance(bt_info["subfiles"], list):
            for idx, raw_sub in enumerate(bt_info["subfiles"]):
                sub = _as_dict(raw_sub)
                if sub is None:
                    continue
                has_idx = "fileIndex" in sub and sub["fileIndex"] is not None
                f_idx = _int_field(sub, "fileIndex", idx) if has_idx else idx
                subfiles.append(
                    GuangYaPanSubfile(
                        name=_str_field(sub, "fileName"),
                        file_index=f_idx,
                        size=_int_field(sub, "fileSize"),
                    )
                )
        return GuangYaPanResolveData(
            res_type=res_type,
            url=resolved_url,
            bt_file_name=bt_name,
            subfiles=tuple(subfiles),
        )

    async def create_offline_task(self, source_url: str, parent_id: str) -> GuangYaPanTaskEntry | str:
        resolved = await self.resolve_offline_resource(source_url)
        if isinstance(resolved, str):
            return resolved

        task_url = resolved.url.strip() or source_url
        name = resolved.default_name(task_url)
        body: dict[str, object] = {
            "url": task_url,
            "parentId": parent_id,
            "newName": name,
        }
        indexes = resolved.file_indexes()
        if indexes:
            body["fileIndexes"] = indexes

        data = await self._post_api("/cloudcollection/v1/create_task", body)
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"创建离线任务失败：{_format_api_error(data)}"

        resp_data = _as_dict(data["data"]) if "data" in data else None
        task_id = _str_field(resp_data, "taskId") if resp_data is not None else ""
        if not task_id:
            return "创建离线任务失败：未返回任务 ID"

        return GuangYaPanTaskEntry(
            task_id=task_id,
            file_name=name,
            total_size=0,
            status=_OFFLINE_STATUS_QUEUED,
            progress=0,
            file_id="",
            is_dir=False,
            exist=False,
        )

    async def list_offline_tasks(self, task_ids: list[str]) -> list[GuangYaPanTaskEntry] | str:
        body: dict[str, object] = {}
        if task_ids:
            body["taskIds"] = task_ids
        data = await self._post_api("/cloudcollection/v1/list_task", body)
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"查询离线任务失败：{_format_api_error(data)}"

        resp_data = _as_dict(data["data"]) if "data" in data else None
        if resp_data is None or "list" not in resp_data or not isinstance(resp_data["list"], list):
            return []

        tasks: list[GuangYaPanTaskEntry] = []
        for raw_task in resp_data["list"]:
            item = _as_dict(raw_task)
            if item is None:
                continue
            tasks.append(
                GuangYaPanTaskEntry(
                    task_id=_str_field(item, "taskId"),
                    file_name=_str_field(item, "fileName"),
                    total_size=_int_field(item, "totalSize"),
                    status=_int_field(item, "status"),
                    progress=_int_field(item, "progress"),
                    file_id=_str_field(item, "fileId"),
                    is_dir=_bool_field(item, "isDir"),
                    exist=_bool_field(item, "exist"),
                )
            )
        return tasks

    async def get_download_url(self, file_id: str) -> str | tuple[str, str]:
        """获取文件原画下载直链，成功返回 (url, '')，失败返回错误字符串。"""
        data = await self._post_api(
            "/nd.bizuserres.s/v1/get_res_download_url",
            {"fileId": file_id},
        )
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"获取下载直链失败：{_format_api_error(data)}"

        body = _as_dict(data["data"]) if "data" in data else None
        if body is None:
            return "获取下载直链失败：响应缺少 data"
        direct_url = _str_field(body, "signedURL") or _str_field(body, "downloadUrl")
        if not direct_url:
            return "获取下载直链失败：返回的直链为空"
        return direct_url, ""

    async def wait_for_download_url(
        self,
        file_id: str,
        *,
        timeout: float = 20.0,
        poll_interval: float = 2.0,
    ) -> tuple[str, str] | str:
        deadline = time.monotonic() + max(timeout, 5.0)
        last_err = ""
        while True:
            res = await self.get_download_url(file_id)
            if isinstance(res, tuple):
                return res
            last_err = res
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return f"获取文件直链超时：{last_err}" if last_err else "获取文件直链超时"
            await asyncio.sleep(min(poll_interval, remaining))

    async def get_file_detail(self, file_id: str) -> dict[str, object] | str:
        data = await self._post_api(
            "/userres/v1/file/get_file_detail",
            {"fileId": file_id},
        )
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"获取文件详情失败：{_format_api_error(data)}"
        body = _as_dict(data["data"]) if "data" in data else None
        return body if body is not None else {}

    async def get_vod_download_url(self, file_id: str, gcid: str) -> str:
        data = await self._post_api(
            "/userres/v1/file/get_vod_download_url",
            {"fileId": file_id, "gcid": gcid},
        )
        if isinstance(data, str) or not _is_api_success(data):
            return ""
        body = _as_dict(data["data"]) if "data" in data else None
        if body is None:
            return ""
        return _str_field(body, "signedURL") or _str_field(body, "downloadUrl")

    async def fetch_video_streams(self, file_id: str) -> tuple[DriveMediaStream, ...]:
        """查询光鸭云盘多清晰度转码/原画播放流（单条拉取失败时静默跳过，不影响原画兜底）。"""
        detail = await self.get_file_detail(file_id)
        if isinstance(detail, str):
            return ()

        raw_resources = detail["videoResource"] if "videoResource" in detail else None
        if not isinstance(raw_resources, list) or not raw_resources:
            return ()

        parsed_entries: list[tuple[int, bool, str, str]] = []
        seen_ids: set[str] = set()
        valid_items: list[dict[str, object]] = []
        for raw_item in raw_resources:
            item = _as_dict(raw_item)
            if item is None:
                continue
            info = _as_dict(item["info"]) if "info" in item else None
            if info is not None and "source" in info:
                source_val = _int_field(info, "source", -1)
            else:
                source_val = _int_field(item, "source", 0)
            if source_val not in (0, 1):
                continue
            valid_items.append(item)

        for item in valid_items:
            media_id = _str_field(item, "gcid") or _str_field(item, "media_id")
            if not media_id or media_id in seen_ids:
                continue
            seen_ids.add(media_id)

            info = _as_dict(item["info"]) if "info" in item else {}
            info_dict = info if info is not None else {}
            res_obj = _as_dict(info_dict["resolution"]) if "resolution" in info_dict else None
            height = _int_field(res_obj, "height") if res_obj is not None else 0
            if height <= 0:
                height = _int_field(info_dict, "height")
            res_name = _str_field(info_dict, "resolutionName")
            source_val = _int_field(info_dict, "source", _int_field(item, "source", 0))
            is_origin = (
                source_val == 0
                or _bool_field(item, "is_origin")
                or _bool_field(item, "isOrigin")
                or len(valid_items) == 1
            )
            label, rank = _resolve_vod_label(height, res_name, is_origin=is_origin)
            parsed_entries.append((rank, is_origin, media_id, label))

        parsed_entries.sort(key=lambda entry: (-entry[0], not entry[1]))

        streams: list[DriveMediaStream] = []
        seen_urls: set[str] = set()
        used_labels: set[str] = set()
        for _, is_origin, media_id, base_label in parsed_entries:
            vod_url = await self.get_vod_download_url(file_id, media_id)
            if not vod_url or vod_url in seen_urls:
                continue
            seen_urls.add(vod_url)
            is_hls = _is_hls_url(vod_url)
            label = base_label
            if label in used_labels:
                label = f"{base_label} (HLS)" if is_hls else f"{base_label} (MP4)"
            used_labels.add(label)
            streams.append(
                DriveMediaStream(
                    label=label,
                    url=vod_url,
                    expire_at="",
                    is_origin=is_origin,
                    is_hls=is_hls,
                )
            )
        return tuple(streams)

    async def collect_files_recursive(
        self,
        parent_id: str,
        prefix: str = "",
        depth: int = 0,
    ) -> list[DriveCollectedFile] | str:
        if depth > _MAX_RECURSION_DEPTH:
            return []
        entries = await self.list_files(parent_id)
        if isinstance(entries, str):
            return entries

        collected: list[DriveCollectedFile] = []
        for entry in entries:
            rel_path = f"{prefix}/{entry.name}" if prefix else entry.name
            if entry.is_folder:
                children = await self.collect_files_recursive(entry.file_id, rel_path, depth + 1)
                if isinstance(children, str):
                    return children
                collected.extend(children)
            else:
                collected.append(
                    DriveCollectedFile(
                        file_id=entry.file_id,
                        name=entry.name,
                        relative_path=rel_path,
                        size=entry.size,
                        mime_type="",
                        file_extension=entry.file_extension,
                    )
                )
        return collected

    async def _wait_async_task(self, task_id: str) -> str | None:
        for idx in range(30):
            data = await self._post_api(
                "/nd.bizuserres.s/v1/get_task_status",
                {"taskId": task_id},
            )
            if isinstance(data, str):
                return data
            if not _is_api_success(data):
                return f"查询异步操作状态失败：{_format_api_error(data)}"
            body = _as_dict(data["data"]) if "data" in data else None
            status = _int_field(body, "status", 0) if body is not None else 0
            if status == 2:
                return None
            if status in (-1, 3):
                return f"云端删除任务执行失败 (status={status})"
            if idx < 29:
                await asyncio.sleep(0.3)
        return "等待云端删除任务完成超时"

    async def delete_files(self, file_ids: list[str]) -> str | None:
        unique_ids = list(dict.fromkeys(fid.strip() for fid in file_ids if fid.strip()))
        if not unique_ids:
            return None
        data = await self._post_api(
            "/nd.bizuserres.s/v1/file/delete_file",
            {"fileIds": unique_ids},
        )
        if isinstance(data, str):
            return data
        if not _is_api_success(data):
            return f"删除云端文件失败：{_format_api_error(data)}"
        body = _as_dict(data["data"]) if "data" in data else None
        task_id = _str_field(body, "taskId") if body is not None else ""
        if not task_id:
            return None
        return await self._wait_async_task(task_id)


async def _collect_by_task_file_fallback(
    client: GuangYaPanDriveClient,
    task: GuangYaPanTaskEntry,
) -> list[DriveCollectedFile] | str:
    if not task.file_id:
        return []
    if task.is_dir:
        return await client.collect_files_recursive(task.file_id, task.file_name)
    name = task.file_name or task.file_id
    return [
        DriveCollectedFile(
            file_id=task.file_id,
            name=name,
            relative_path=name,
            size=task.total_size,
            mime_type="",
            file_extension=Path(name).suffix.lstrip(".").lower(),
        )
    ]


async def _wait_for_transferred_files(
    client: GuangYaPanDriveClient,
    *,
    folder_id: str,
    task: GuangYaPanTaskEntry,
    parse_timeout: float,
    poll_interval: float,
) -> list[DriveCollectedFile] | str:
    deadline = time.monotonic() + max(parse_timeout, 15.0)

    while True:
        tasks = await client.list_offline_tasks([task.task_id])
        current: GuangYaPanTaskEntry | None = None
        if isinstance(tasks, list):
            for item in tasks:
                if item.task_id == task.task_id:
                    current = item
                    break

        if current is not None:
            if current.status == _OFFLINE_STATUS_FAILED:
                return "离线任务失败：云端离线下载返回失败状态"
            if current.status == _OFFLINE_STATUS_CANCELED:
                return "离线任务已取消"
            if current.status in (_OFFLINE_STATUS_COMPLETED, _OFFLINE_STATUS_PARTIALLY_COMPLETED):
                collected = await client.collect_files_recursive(folder_id)
                if isinstance(collected, list) and collected:
                    return collected
                fallback = await _collect_by_task_file_fallback(client, current)
                if isinstance(fallback, list) and fallback:
                    return fallback
                if isinstance(collected, str):
                    return collected
                return []

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            collected = await client.collect_files_recursive(folder_id)
            if isinstance(collected, list) and collected:
                return collected
            return (
                f"等待云端离线完成超时（{int(parse_timeout)} 秒）。"
                "若是冷门无云端缓存的资源，可能仍在云端下载中，请稍后重试。"
            )
        await asyncio.sleep(min(poll_interval, remaining))


async def submit_and_collect_guangyapan_link(
    record: CloudDriveUser,
    raw_link: str,
    *,
    root_folder: str,
    proxy: str,
    timeout: float,
    parse_timeout: float,
    poll_interval: float,
) -> DrivePreparedJob | str:
    """提交光鸭云盘离线任务、等待完成并返回目标目录内的完整文件列表。"""
    source_url = normalize_parse_source(raw_link)
    if source_url is None:
        return "链接格式不支持，请提供 magnet:? 磁链、40位 InfoHash、ed2k://、thunder:// 或 http(s):// 下载链接。"

    client = GuangYaPanDriveClient(record, proxy=proxy, timeout=timeout)

    root_res = await client.ensure_folder_path(root_folder)
    if isinstance(root_res, str):
        return f"准备磁力解析目录失败：{root_res}"
    root_id, root_parts = root_res

    job_folder_name = f"job-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    job_folder = await client.create_folder(job_folder_name, root_id)
    if isinstance(job_folder, str):
        return f"创建任务临时目录失败：{job_folder}"

    folder_display = "/".join([*root_parts, job_folder_name])
    logger.info(f"[JavUID·光鸭云盘] 提交离线解析任务 folder={folder_display} user_id={record.user_id}")

    task_or_err = await client.create_offline_task(source_url, job_folder.file_id)
    if isinstance(task_or_err, str):
        await client.delete_files([job_folder.file_id])
        return f"提交离线解析任务失败：{task_or_err}"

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
        return "离线任务已完成，但目标目录中未检测到可用文件。"

    return DrivePreparedJob(
        provider=PROVIDER_GUANGYAPAN,
        owner_user_id=record.user_id,
        owner_bot_id=record.bot_id,
        account=client.account,
        folder_path=folder_display,
        job_folder_id=job_folder.file_id,
        files=collected_or_err,
    )


async def fetch_guangyapan_direct_links(
    record: CloudDriveUser,
    items: list[DriveCollectedFile],
    *,
    proxy: str,
    timeout: float,
    fetch_streams: bool = True,
) -> tuple[list[DriveResolvedFile], list[str]]:
    """按需为选中的文件列表逐个拉取光鸭云盘原画直链及可选多清晰度视频流。"""
    client = GuangYaPanDriveClient(record, proxy=proxy, timeout=timeout)
    resolved_files: list[DriveResolvedFile] = []
    warnings: list[str] = []

    for item in items:
        res = await client.wait_for_download_url(item.file_id)
        if isinstance(res, str):
            warnings.append(f"{item.name}：{res}")
            continue
        direct_url, expire_at = res
        media_streams: tuple[DriveMediaStream, ...] = ()
        if fetch_streams and _is_video_file(item.name, item.mime_type):
            media_streams = await client.fetch_video_streams(item.file_id)

        resolved_files.append(
            DriveResolvedFile(
                file_id=item.file_id,
                name=item.name,
                relative_path=item.relative_path,
                size=item.size,
                mime_type=item.mime_type,
                direct_url=direct_url,
                expire_at=expire_at,
                media_streams=media_streams,
            )
        )
    return resolved_files, warnings


async def delete_guangyapan_folder(
    record: CloudDriveUser,
    folder_id: str,
    *,
    proxy: str,
    timeout: float,
) -> str | None:
    """清理指定光鸭云盘临时目录。"""
    client = GuangYaPanDriveClient(record, proxy=proxy, timeout=timeout)
    return await client.delete_files([folder_id])
