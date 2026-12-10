from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, parse_qsl, quote_plus

from ..jav_config.jav_config import DriveProvider

_HEX_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_BASE32_HASH_RE = re.compile(r"^[A-Za-z2-7]{32}$")


@dataclass(frozen=True)
class DriveMediaStream:
    """网盘单个可用清晰度播放流。"""

    label: str
    url: str
    expire_at: str
    is_origin: bool
    is_hls: bool


@dataclass(frozen=True)
class DriveCollectedFile:
    """扫描临时目录后收集到的待提取直链文件。"""

    file_id: str
    name: str
    relative_path: str
    size: int
    mime_type: str
    file_extension: str


@dataclass(frozen=True)
class DriveResolvedFile:
    """已提取出直链的单个文件结果。"""

    file_id: str
    name: str
    relative_path: str
    size: int
    mime_type: str
    direct_url: str
    expire_at: str
    media_streams: tuple[DriveMediaStream, ...] = ()


@dataclass(frozen=True)
class DrivePreparedJob:
    """离线任务完成并扫描目录后的完整文件清单（供单文件直出或多文件按编号提取）。"""

    provider: DriveProvider
    owner_user_id: str
    owner_bot_id: str
    account: str
    folder_path: str
    job_folder_id: str
    files: list[DriveCollectedFile]


@dataclass(frozen=True)
class DriveResolveResult:
    """一次磁链/链接离线解析的完整返回结果。"""

    provider: DriveProvider
    account: str
    folder_path: str
    job_folder_id: str
    total_files: int
    files: list[DriveResolvedFile]
    deleted_temp: bool
    warnings: list[str]


def normalize_magnet_link(raw: str) -> str:
    """清洗磁链：仅保留 xt/dn/tr，且 xt 与 tr 绝不做百分号编码以兼容网盘离线接口。"""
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
    """校验并标准化待离线解析的链接（支持 magnet / ed2k / thunder / http(s) / ftp / 裸 infohash）。"""
    cleaned = raw.strip().strip("<>\"'`")
    if not cleaned:
        return None
    if _HEX_HASH_RE.match(cleaned) or _BASE32_HASH_RE.match(cleaned):
        return f"magnet:?xt=urn:btih:{cleaned}"
    lower = cleaned.lower()
    if lower.startswith("magnet:?"):
        return normalize_magnet_link(cleaned)
    if lower.startswith(("ed2k://", "thunder://", "http://", "https://", "ftp://")):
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
