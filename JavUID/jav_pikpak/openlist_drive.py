from __future__ import annotations

import time
import asyncio
import posixpath
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import quote, urlparse, urlencode

import httpx

from gsuid_core.logger import logger

from .drive_models import (
    DrivePreparedJob,
    DriveResolvedFile,
    DriveCollectedFile,
    normalize_parse_source,
    compute_parse_source_key,
)
from ..jav_config.jav_config import PROVIDER_OPENLIST

_MAX_RECURSION_DEPTH = 8
_PAGE_SIZE = 100
_API_RATE_INTERVAL_SEC = 0.35

# tache.State 数值状态（OpenList / AList v3 通用任务引擎）
_STATE_SUCCEEDED = 2
_STATE_CANCELED = 4
_STATE_ERRORED = 5
_STATE_FAILED = 7

_SUCCESS_STATE_NAMES = frozenset({"succeeded", "success", "done", "completed"})
_CANCELED_STATE_NAMES = frozenset({"canceled", "cancelled"})
_FAILED_STATE_NAMES = frozenset({"failed", "errored", "error"})

_VALID_DELETE_POLICIES = frozenset({"delete_on_upload_succeed", "delete_never", "delete_always"})
_LINK_MODE_RAW = "上游原始直链(raw_url)"


@dataclass(frozen=True)
class OpenListConfig:
    """OpenList / AList v3 连接与离线解析参数。"""

    base_url: str
    public_url: str
    token: str
    mount_path: str
    offline_tool: str
    delete_policy: str
    prefer_raw_url: bool
    folder_password: str


@dataclass(frozen=True)
class OpenListFsEntry:
    """OpenList 目录列出接口返回的文件或目录条目。"""

    name: str
    path: str
    size: int
    is_dir: bool

    @property
    def file_extension(self) -> str:
        return Path(self.name).suffix.lstrip(".").lower()


@dataclass(frozen=True)
class OpenListTaskStatus:
    """OpenList 离线下载任务状态快照。"""

    task_id: str
    name: str
    state: int | str
    error: str
    status: str

    def is_succeeded(self) -> bool:
        if isinstance(self.state, int) and not isinstance(self.state, bool):
            return self.state == _STATE_SUCCEEDED
        return str(self.state).strip().lower() in _SUCCESS_STATE_NAMES

    def is_canceled(self) -> bool:
        if isinstance(self.state, int) and not isinstance(self.state, bool):
            return self.state == _STATE_CANCELED
        return str(self.state).strip().lower() in _CANCELED_STATE_NAMES

    def is_failed(self, *, from_done_list: bool = False) -> bool:
        if isinstance(self.state, int) and not isinstance(self.state, bool):
            if self.state == _STATE_FAILED:
                return True
            if from_done_list and self.state == _STATE_ERRORED:
                return True
            return False
        lower = str(self.state).strip().lower()
        if lower == "failed":
            return True
        if from_done_list and lower in _FAILED_STATE_NAMES:
            return True
        return False


def normalize_openlist_base_url(raw: str) -> str | None:
    """规范化 OpenList 服务地址（仅允许 http/https，去除末尾斜杠）。"""
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    lower = cleaned.lower()
    if not lower.startswith(("http://", "https://")):
        return None
    return cleaned


def normalize_openlist_token(raw: str) -> str:
    """清洗 API 令牌，兼容用户误粘贴的 Bearer 前缀。"""
    cleaned = raw.strip()
    if cleaned.lower().startswith("bearer "):
        cleaned = cleaned[7:].strip()
    return cleaned


def normalize_openlist_path(raw: str) -> str:
    """规范化 OpenList POSIX 路径（始终以 / 开头，防止路径穿越，无尾斜杠）。"""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned == "/":
        return "/"
    segments = [seg.strip() for seg in cleaned.split("/") if seg.strip() and seg.strip() not in (".", "..")]
    if not segments:
        return "/"
    return "/" + "/".join(segments)


def _join_openlist_path(parent: str, child: str) -> str:
    base = normalize_openlist_path(parent)
    name = child.strip().replace("\\", "/").strip("/")
    if not name or name in (".", ".."):
        return base
    return normalize_openlist_path(posixpath.join(base, name))


def _is_loopback_url(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").strip().lower()
    return hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def build_openlist_config(
    *,
    base_url: str,
    public_url: str = "",
    token: str,
    mount_path: str,
    offline_tool: str = "",
    delete_policy: str = "delete_on_upload_succeed",
    link_mode: str = "",
    folder_password: str = "",
) -> OpenListConfig | str:
    """校验并构建 OpenList 配置对象；缺少必填项或格式有误时返回中文错误提示。"""
    norm_url = normalize_openlist_base_url(base_url)
    if norm_url is None:
        logger.warning("[JavUID·OpenList] openlist_base_url 未配置或格式有误")
        return "磁力解析服务未就绪，请联系管理员。"

    cleaned_public_url = public_url.strip()
    if cleaned_public_url:
        norm_public_url = normalize_openlist_base_url(cleaned_public_url)
        if norm_public_url is None:
            logger.warning("[JavUID·OpenList] openlist_public_url 格式有误")
            return "磁力解析服务未就绪，请联系管理员。"
    else:
        norm_public_url = norm_url

    norm_token = normalize_openlist_token(token)
    if not norm_token:
        logger.warning("[JavUID·OpenList] openlist_token 未配置")
        return "磁力解析服务未就绪，请联系管理员。"

    cleaned_policy = delete_policy.strip()
    norm_policy = cleaned_policy if cleaned_policy in _VALID_DELETE_POLICIES else "delete_on_upload_succeed"
    prefer_raw = link_mode.strip() == _LINK_MODE_RAW
    if not prefer_raw and not cleaned_public_url and _is_loopback_url(norm_public_url):
        logger.warning(
            "[JavUID·OpenList] 未配置 openlist_public_url 且后端地址为本机地址，"
            "生成的 /d/ 直链与 WebApp 播放页可能无法被外部访问"
        )
    return OpenListConfig(
        base_url=norm_url,
        public_url=norm_public_url,
        token=norm_token,
        mount_path=normalize_openlist_path(mount_path),
        offline_tool=offline_tool.strip(),
        delete_policy=norm_policy,
        prefer_raw_url=prefer_raw,
        folder_password=folder_password,
    )


def _parse_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.lstrip("-").isdigit():
            return int(cleaned)
    return default


def _parse_task_entry(raw: object) -> OpenListTaskStatus | None:
    if not isinstance(raw, dict):
        return None
    task_id = str(raw.get("id") or raw.get("tid") or "").strip()
    if not task_id:
        return None
    state_raw = raw.get("state")
    state: int | str
    if isinstance(state_raw, int) and not isinstance(state_raw, bool):
        state = state_raw
    else:
        state_str = str(state_raw if state_raw is not None else "").strip()
        state = int(state_str) if state_str.isdigit() else state_str
    return OpenListTaskStatus(
        task_id=task_id,
        name=str(raw.get("name") or "").strip(),
        state=state,
        error=str(raw.get("error") or "").strip(),
        status=str(raw.get("status") or "").strip(),
    )


def _pick_auto_tool(available_tools: list[str], mount_path: str) -> str | None:
    if not available_tools:
        return None
    lower_mount = mount_path.lower()
    preferred_keywords: list[str] = []
    if "115" in lower_mount:
        preferred_keywords.extend(["115 open", "115 cloud", "115"])
    elif "pikpak" in lower_mount:
        preferred_keywords.append("pikpak")
    elif "thunder" in lower_mount or "xunlei" in lower_mount:
        preferred_keywords.append("thunder")

    for keyword in preferred_keywords:
        for tool in available_tools:
            if tool.strip().lower() == keyword:
                return tool
        for tool in available_tools:
            if keyword in tool.strip().lower():
                return tool

    if len(available_tools) == 1:
        return available_tools[0]
    return None


def _build_direct_d_url(base_url: str, file_path: str, sign: str) -> str:
    norm_path = normalize_openlist_path(file_path).lstrip("/")
    quoted = quote(norm_path, safe="/")
    url = f"{base_url}/d/{quoted}"
    if sign:
        return f"{url}?{urlencode({'sign': sign})}"
    return url


def _is_already_exists_message(msg: str) -> bool:
    lower = msg.lower()
    return (
        "exist" in lower
        or "已存在" in msg
        or "already" in lower
        or "duplicated" in lower
    )


def _is_task_already_exists_message(msg: str) -> bool:
    lower = msg.lower()
    return (
        "10008" in msg
        or "任务已存在" in msg
        or "请勿输入重复" in msg
        or "already exist" in lower
        or "task exist" in lower
        or "duplicated" in lower
    )


def is_openlist_reusable_folder(folder_path: str) -> bool:
    """判断 OpenList 目录是否为按链接哈希命名的复用目录。"""
    return posixpath.basename(normalize_openlist_path(folder_path)).startswith("hash-")


class OpenListDriveClient:
    """OpenList / AList v3 异步客户端（支持离线下载、目录遍历、直链解析与临时目录清理）。"""

    def __init__(self, config: OpenListConfig, *, proxy: str = "", timeout: float = 30.0) -> None:
        self.config = config
        self.proxy = proxy.strip()
        self.timeout = max(timeout, 10.0)
        self._last_req_ts = 0.0
        self._rate_lock = asyncio.Lock()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": self.config.token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _client_kwargs(self) -> dict[str, object]:
        kwargs: dict[str, object] = {
            "timeout": httpx.Timeout(self.timeout),
            "follow_redirects": True,
        }
        if self.proxy:
            kwargs["proxy"] = self.proxy
        return kwargs

    async def _throttle(self) -> None:
        async with self._rate_lock:
            now = time.monotonic()
            wait_sec = _API_RATE_INTERVAL_SEC - (now - self._last_req_ts)
            if wait_sec > 0:
                await asyncio.sleep(wait_sec)
            self._last_req_ts = time.monotonic()

    async def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, object] | None = None,
        auth: bool = True,
    ) -> dict[str, object] | str:
        await self._throttle()
        url = f"{self.config.base_url}{endpoint}"
        headers = self._headers() if auth else {"Accept": "application/json"}
        kwargs = self._client_kwargs()

        try:
            async with httpx.AsyncClient(**kwargs) as client:  # type: ignore[arg-type]
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
        except httpx.TimeoutException:
            logger.warning(f"[JavUID·OpenList] 请求超时 endpoint={endpoint}")
            return "请求磁力解析服务超时，请稍后重试。"
        except httpx.HTTPError as exc:
            logger.warning(f"[JavUID·OpenList] 连接失败 endpoint={endpoint}: {exc}")
            return "连接磁力解析服务失败，请稍后重试。"

        try:
            payload: object = resp.json()
        except ValueError:
            logger.warning(f"[JavUID·OpenList] 返回非 JSON 响应 endpoint={endpoint} status={resp.status_code}")
            return f"磁力解析服务返回异常响应（HTTP {resp.status_code}）。"

        if not isinstance(payload, dict):
            logger.warning(f"[JavUID·OpenList] 返回格式异常 endpoint={endpoint} status={resp.status_code}")
            return f"磁力解析服务返回格式异常（HTTP {resp.status_code}）。"

        code = _parse_int(payload.get("code"), resp.status_code)
        msg = str(payload.get("message") or "").strip()
        if code != 200:
            if code == 401:
                logger.warning(f"[JavUID·OpenList] 鉴权失败 endpoint={endpoint} msg={msg}")
                return "磁力解析服务鉴权失败，请联系管理员。"
            if code == 403:
                logger.warning(f"[JavUID·OpenList] 权限不足 endpoint={endpoint} msg={msg}")
                return "磁力解析服务权限不足，请联系管理员。"
            logger.warning(f"[JavUID·OpenList] 接口报错 endpoint={endpoint} code={code} msg={msg}")
            return "磁力解析服务返回错误，请稍后重试。"
        return payload

    async def list_offline_download_tools(self) -> list[str] | str:
        res = await self._request_json("GET", "/api/public/offline_download_tools", auth=False)
        if isinstance(res, str):
            return res
        data = res.get("data")
        if not isinstance(data, list):
            return []
        return [str(item).strip() for item in data if isinstance(item, str) and item.strip()]

    async def resolve_offline_tool(self) -> str | None:
        if self.config.offline_tool:
            return self.config.offline_tool
        tools = await self.list_offline_download_tools()
        if isinstance(tools, str):
            return None
        return _pick_auto_tool(tools, self.config.mount_path)

    async def make_dir(self, path: str) -> str | None:
        norm_path = normalize_openlist_path(path)
        if norm_path == "/":
            return None
        res = await self._request_json("POST", "/api/fs/mkdir", json_body={"path": norm_path})
        if isinstance(res, str):
            if _is_already_exists_message(res):
                return None
            return res
        return None

    async def remove_path(self, full_path: str) -> str | None:
        norm_path = normalize_openlist_path(full_path)
        if norm_path == "/":
            return "拒绝删除根目录。"
        parent = posixpath.dirname(norm_path) or "/"
        name = posixpath.basename(norm_path)
        if not name:
            return "目标目录名称为空，无法清理。"
        res = await self._request_json(
            "POST",
            "/api/fs/remove",
            json_body={"dir": parent, "names": [name]},
        )
        if isinstance(res, str):
            return res
        return None

    async def list_dir(self, path: str, *, refresh: bool = True) -> list[OpenListFsEntry] | str:
        norm_path = normalize_openlist_path(path)
        entries: list[OpenListFsEntry] = []
        page = 1
        while True:
            res = await self._request_json(
                "POST",
                "/api/fs/list",
                json_body={
                    "path": norm_path,
                    "password": self.config.folder_password,
                    "page": page,
                    "per_page": _PAGE_SIZE,
                    "refresh": refresh if page == 1 else False,
                },
            )
            if isinstance(res, str):
                return res
            data = res.get("data")
            if not isinstance(data, dict):
                return entries
            content = data.get("content")
            if not isinstance(content, list) or not content:
                return entries

            for raw_item in content:
                if not isinstance(raw_item, dict):
                    continue
                name = str(raw_item.get("name") or "").strip()
                if not name:
                    continue
                is_dir = bool(raw_item.get("is_dir"))
                size = _parse_int(raw_item.get("size"), 0)
                entries.append(
                    OpenListFsEntry(
                        name=name,
                        path=_join_openlist_path(norm_path, name),
                        size=size,
                        is_dir=is_dir,
                    )
                )

            total = _parse_int(data.get("total"), len(entries))
            if len(entries) >= total or len(content) < _PAGE_SIZE:
                return entries
            page += 1

    async def collect_files_recursive(self, root_path: str) -> list[DriveCollectedFile] | str:
        norm_root = normalize_openlist_path(root_path)
        collected: list[DriveCollectedFile] = []

        async def _walk(current_path: str, prefix: str, depth: int) -> str | None:
            if depth > _MAX_RECURSION_DEPTH:
                return None
            items = await self.list_dir(current_path, refresh=True)
            if isinstance(items, str):
                return items
            for entry in items:
                rel_path = f"{prefix}/{entry.name}" if prefix else entry.name
                if entry.is_dir:
                    err = await _walk(entry.path, rel_path, depth + 1)
                    if err is not None:
                        return err
                else:
                    collected.append(
                        DriveCollectedFile(
                            file_id=entry.path,
                            name=entry.name,
                            relative_path=rel_path,
                            size=entry.size,
                            mime_type="",
                            file_extension=entry.file_extension,
                        )
                    )
            return None

        err = await _walk(norm_root, "", 0)
        if err is not None and not collected:
            return err
        return collected

    async def add_offline_download(self, source_url: str, target_path: str, tool: str) -> list[str] | str:
        norm_path = normalize_openlist_path(target_path)
        res = await self._request_json(
            "POST",
            "/api/fs/add_offline_download",
            json_body={
                "urls": [source_url],
                "path": norm_path,
                "tool": tool,
                "delete_policy": self.config.delete_policy,
            },
        )
        if isinstance(res, str):
            return res
        data = res.get("data")
        task_ids: list[str] = []
        if isinstance(data, dict):
            tasks = data.get("tasks")
            if isinstance(tasks, list):
                for raw_task in tasks:
                    parsed = _parse_task_entry(raw_task)
                    if parsed is not None:
                        task_ids.append(parsed.task_id)
        return task_ids

    async def get_offline_task_info(self, task_id: str) -> OpenListTaskStatus | None:
        res = await self._request_json(
            "POST",
            "/api/task/offline_download/info",
            params={"tid": task_id},
        )
        if isinstance(res, str):
            return None
        return _parse_task_entry(res.get("data"))

    async def list_offline_tasks(self, bucket: str) -> list[OpenListTaskStatus] | None:
        res = await self._request_json("GET", f"/api/task/offline_download/{bucket}")
        if isinstance(res, str):
            return None
        data = res.get("data")
        if not isinstance(data, list):
            return None
        tasks: list[OpenListTaskStatus] = []
        for raw_task in data:
            parsed = _parse_task_entry(raw_task)
            if parsed is not None:
                tasks.append(parsed)
        return tasks

    async def get_file_direct_link(self, file_path: str) -> tuple[str, str] | str:
        norm_path = normalize_openlist_path(file_path)
        res = await self._request_json(
            "POST",
            "/api/fs/get",
            json_body={
                "path": norm_path,
                "password": self.config.folder_password,
            },
        )
        if isinstance(res, str):
            return res
        data = res.get("data")
        if not isinstance(data, dict):
            return "未获取到文件详情信息"
        if bool(data.get("is_dir")):
            return "目标路径是目录而非文件"

        raw_url = str(data.get("raw_url") or "").strip()
        sign = str(data.get("sign") or "").strip()
        if self.config.prefer_raw_url:
            if raw_url:
                return raw_url, ""
            return _build_direct_d_url(self.config.public_url, norm_path, sign), ""

        # 默认返回 OpenList /d/ 直链（使用公网访问地址），由 OpenList 服务端处理 115 等网盘的 UA/代理策略
        return _build_direct_d_url(self.config.public_url, norm_path, sign), ""


async def _query_task_state(
    client: OpenListDriveClient,
    task_id: str,
) -> tuple[OpenListTaskStatus | None, bool]:
    info = await client.get_offline_task_info(task_id)
    if info is not None:
        if info.is_succeeded() or info.is_canceled() or info.is_failed(from_done_list=False):
            return info, False
        # 如果 info 停留在 Errored (5)，再查一次 done 列表确认是否已结束而非等待重试
        if isinstance(info.state, int) and info.state == _STATE_ERRORED:
            done_tasks = await client.list_offline_tasks("done")
            if done_tasks:
                for entry in done_tasks:
                    if entry.task_id == task_id:
                        return entry, True
        return info, False

    done_tasks = await client.list_offline_tasks("done")
    if done_tasks:
        for entry in done_tasks:
            if entry.task_id == task_id:
                return entry, True

    undone_tasks = await client.list_offline_tasks("undone")
    if undone_tasks:
        for entry in undone_tasks:
            if entry.task_id == task_id:
                return entry, False
    return None, False


async def _wait_for_openlist_files(
    client: OpenListDriveClient,
    *,
    job_folder_path: str,
    task_ids: list[str],
    parse_timeout: float,
    poll_interval: float,
) -> list[DriveCollectedFile] | str:
    deadline = time.monotonic() + max(parse_timeout, 15.0)
    target_tid = task_ids[0] if task_ids else ""
    task_succeeded = False

    while True:
        if target_tid and not task_succeeded:
            task_status, from_done = await _query_task_state(client, target_tid)
            if task_status is not None:
                if task_status.is_canceled():
                    return "离线任务已取消。"
                if task_status.is_failed(from_done_list=from_done):
                    detail = task_status.error or task_status.status or "未知错误"
                    logger.warning(f"[JavUID·OpenList] 离线任务失败 tid={target_tid} detail={detail}")
                    return "离线任务执行失败，请稍后重试。"
                if task_status.is_succeeded():
                    task_succeeded = True

        # 任务已成功或未返回 tid 时，轮询目标目录等待文件出现（兼容 transfer 搬运耗时）
        if task_succeeded or not target_tid:
            collected = await client.collect_files_recursive(job_folder_path)
            if isinstance(collected, list) and collected:
                return collected

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            collected = await client.collect_files_recursive(job_folder_path)
            if isinstance(collected, list) and collected:
                return collected
            if task_succeeded:
                logger.warning(
                    f"[JavUID·OpenList] 离线任务完成但同步文件超时 folder={job_folder_path} timeout={int(parse_timeout)}s"
                )
                return f"离线任务已完成，但等待文件同步超时（{int(parse_timeout)} 秒），请稍后重试。"
            return (
                f"等待离线解析超时（{int(parse_timeout)} 秒）。"
                "若是冷门无云端缓存的资源，可能仍在后台处理中，请稍后重试。"
            )
        await asyncio.sleep(min(poll_interval, remaining))


async def submit_and_collect_openlist_link(
    config: OpenListConfig,
    raw_link: str,
    *,
    owner_user_id: str,
    owner_bot_id: str,
    root_folder: str,
    proxy: str,
    timeout: float,
    parse_timeout: float,
    poll_interval: float,
) -> DrivePreparedJob | str:
    """向 OpenList 提交离线下载任务、等待完成并递归收集目标目录内文件列表。"""
    source_url = normalize_parse_source(raw_link)
    if source_url is None:
        return "链接格式不支持，请提供 magnet:? 磁链、40位 InfoHash、ed2k://、thunder:// 或 http(s):// 下载链接。"

    client = OpenListDriveClient(config, proxy=proxy, timeout=timeout)

    tool = config.offline_tool
    if not tool:
        tools_or_err = await client.list_offline_download_tools()
        if isinstance(tools_or_err, str):
            logger.warning(f"[JavUID·OpenList] 查询离线下载工具失败: {tools_or_err}")
            return "磁力解析服务暂不可用，请联系管理员。"
        picked = _pick_auto_tool(tools_or_err, root_folder)
        if picked is None:
            tool_list_text = "、".join(tools_or_err) if tools_or_err else "（无可用工具）"
            logger.warning(
                f"[JavUID·OpenList] 未配置 openlist_offline_tool 且无法自动匹配；当前可用工具：{tool_list_text}"
            )
            return "磁力解析服务配置未完成，请联系管理员。"
        tool = picked

    target_root = normalize_openlist_path(root_folder)
    root_err = await client.make_dir(target_root)
    if root_err is not None:
        logger.warning(f"[JavUID·OpenList] 准备解析目录失败 root={target_root}: {root_err}")
        return "准备解析目录失败，请稍后重试或联系管理员。"

    source_key = compute_parse_source_key(source_url)
    if source_key is None:
        return "链接格式不支持，请提供 magnet:? 磁链、40位 InfoHash、ed2k://、thunder:// 或 http(s):// 下载链接。"
    job_folder_name = f"hash-{source_key}"
    job_folder_path = _join_openlist_path(target_root, job_folder_name)

    # 先检查是否已存在可复用的解析目录，避免重复提交触发网盘 10008「任务已存在」
    existing_files = await client.collect_files_recursive(job_folder_path)
    if isinstance(existing_files, list) and existing_files:
        logger.info(
            f"[JavUID·OpenList] 命中复用目录 folder={job_folder_path} "
            f"files={len(existing_files)} user_id={owner_user_id}"
        )
        return DrivePreparedJob(
            provider=PROVIDER_OPENLIST,
            owner_user_id=owner_user_id,
            owner_bot_id=owner_bot_id,
            account=f"OpenList({tool})",
            folder_path=job_folder_path,
            job_folder_id=job_folder_path,
            files=existing_files,
        )

    job_err = await client.make_dir(job_folder_path)
    if job_err is not None:
        logger.warning(f"[JavUID·OpenList] 创建任务目录失败 folder={job_folder_path}: {job_err}")
        return "创建任务目录失败，请稍后重试。"

    logger.info(
        f"[JavUID·OpenList] 提交离线解析任务 tool={tool} folder={job_folder_path} user_id={owner_user_id}"
    )

    task_ids_or_err = await client.add_offline_download(source_url, job_folder_path, tool)
    duplicate_task = False
    if isinstance(task_ids_or_err, str):
        if _is_task_already_exists_message(task_ids_or_err):
            duplicate_task = True
            logger.info(
                f"[JavUID·OpenList] 离线任务已存在，尝试复用或等待目录 folder={job_folder_path} "
                f"user_id={owner_user_id}: {task_ids_or_err}"
            )
            task_ids_or_err = []
        else:
            current_entries = await client.list_dir(job_folder_path, refresh=True)
            if isinstance(current_entries, list) and not current_entries:
                await client.remove_path(job_folder_path)
            logger.warning(f"[JavUID·OpenList] 提交离线任务失败 tool={tool}: {task_ids_or_err}")
            return "提交离线任务失败，请稍后重试。"

    effective_timeout = parse_timeout
    if duplicate_task:
        reused_now = await client.collect_files_recursive(job_folder_path)
        if isinstance(reused_now, list) and reused_now:
            return DrivePreparedJob(
                provider=PROVIDER_OPENLIST,
                owner_user_id=owner_user_id,
                owner_bot_id=owner_bot_id,
                account=f"OpenList({tool})",
                folder_path=job_folder_path,
                job_folder_id=job_folder_path,
                files=reused_now,
            )
        # 若 OpenList 当前无未完成任务，缩短兜底等待时间，避免历史残留记录导致长时间阻塞
        undone_tasks = await client.list_offline_tasks("undone")
        if undone_tasks is not None and not undone_tasks:
            effective_timeout = min(parse_timeout, 15.0)

    collected_or_err = await _wait_for_openlist_files(
        client,
        job_folder_path=job_folder_path,
        task_ids=task_ids_or_err,
        parse_timeout=effective_timeout,
        poll_interval=poll_interval,
    )
    if isinstance(collected_or_err, str):
        if duplicate_task:
            logger.warning(
                f"[JavUID·OpenList] 命中重复任务但未获取到文件 folder={job_folder_path}: {collected_or_err}"
            )
            return (
                "检测到云端已存在相同的离线任务记录，但复用目录中未找到文件；"
                "可能此前文件已被清理，请联系管理员清理云端离线记录后重试。"
            )
        return collected_or_err

    if not collected_or_err:
        return "离线任务已完成，但未检测到可用文件。"

    return DrivePreparedJob(
        provider=PROVIDER_OPENLIST,
        owner_user_id=owner_user_id,
        owner_bot_id=owner_bot_id,
        account=f"OpenList({tool})",
        folder_path=job_folder_path,
        job_folder_id=job_folder_path,
        files=collected_or_err,
    )


async def fetch_openlist_direct_links(
    config: OpenListConfig,
    items: list[DriveCollectedFile],
    *,
    proxy: str,
    timeout: float,
) -> tuple[list[DriveResolvedFile], list[str]]:
    """逐个向 OpenList 请求文件直链（默认返回 /d/ 代理或 302 链接）。"""
    client = OpenListDriveClient(config, proxy=proxy, timeout=timeout)
    resolved_files: list[DriveResolvedFile] = []
    warnings: list[str] = []

    for item in items:
        res = await client.get_file_direct_link(item.file_id)
        if isinstance(res, str):
            warnings.append(f"{item.name}：{res}")
            continue
        direct_url, expire_at = res
        resolved_files.append(
            DriveResolvedFile(
                file_id=item.file_id,
                name=item.name,
                relative_path=item.relative_path,
                size=item.size,
                mime_type=item.mime_type,
                direct_url=direct_url,
                expire_at=expire_at,
            )
        )
    return resolved_files, warnings


async def delete_openlist_folder(
    config: OpenListConfig,
    folder_path: str,
    *,
    proxy: str,
    timeout: float,
) -> str | None:
    """清理指定 OpenList 临时任务目录。"""
    client = OpenListDriveClient(config, proxy=proxy, timeout=timeout)
    return await client.remove_path(folder_path)
