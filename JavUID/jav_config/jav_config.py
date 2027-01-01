from __future__ import annotations

from typing import Literal

from gsuid_core.utils.plugins_config.gs_config import StringConfig

from .config_default import CONFIG_DEFAULT
from ..utils.resource.RESOURCE_PATH import CONFIG_PATH

JAV_CONFIG = StringConfig("JavUID", CONFIG_PATH, CONFIG_DEFAULT)

DriveProvider = Literal["pikpak", "guangyapan", "openlist"]
ImageSearchProvider = Literal["avscan", "whos"]

PROVIDER_PIKPAK: DriveProvider = "pikpak"
PROVIDER_GUANGYAPAN: DriveProvider = "guangyapan"
PROVIDER_OPENLIST: DriveProvider = "openlist"

SEARCH_PROVIDER_AVSCAN: ImageSearchProvider = "avscan"
SEARCH_PROVIDER_WHOS: ImageSearchProvider = "whos"

PROXY_TARGET_AVSCAN = "avscan.cc"
PROXY_TARGET_WHOS = "whos.tv"
PROXY_TARGET_JAVDB = "JavDB"
PROXY_TARGET_PIKPAK = "PikPak"
PROXY_TARGET_GUANGYAPAN = "光鸭云盘"
PROXY_TARGET_OPENLIST = "OpenList"

_IMAGE_SEARCH_PROXY_TARGET: dict[ImageSearchProvider, str] = {
    SEARCH_PROVIDER_AVSCAN: PROXY_TARGET_AVSCAN,
    SEARCH_PROVIDER_WHOS: PROXY_TARGET_WHOS,
}

_IMAGE_SEARCH_DISPLAY_NAME: dict[ImageSearchProvider, str] = {
    SEARCH_PROVIDER_AVSCAN: "avscan.cc",
    SEARCH_PROVIDER_WHOS: "whos.tv",
}

_PROVIDER_PROXY_TARGET: dict[DriveProvider, str] = {
    PROVIDER_PIKPAK: PROXY_TARGET_PIKPAK,
    PROVIDER_GUANGYAPAN: PROXY_TARGET_GUANGYAPAN,
    PROVIDER_OPENLIST: PROXY_TARGET_OPENLIST,
}

_PROVIDER_DISPLAY_NAME: dict[DriveProvider, str] = {
    PROVIDER_PIKPAK: "PikPak",
    PROVIDER_GUANGYAPAN: "光鸭云盘",
    PROVIDER_OPENLIST: "OpenList",
}

_PROVIDER_LOGIN_CMD: dict[DriveProvider, str] = {
    PROVIDER_PIKPAK: "javpp登录",
    PROVIDER_GUANGYAPAN: "javgy登录",
    PROVIDER_OPENLIST: "控制台配置 openlist_base_url 与 openlist_token",
}


def normalize_provider(raw: object) -> DriveProvider:
    """将配置或别名规范化为内部网盘渠道标识。"""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("guangyapan", "gy", "光鸭", "光鸭云盘", "光鸭网盘"):
            return PROVIDER_GUANGYAPAN
        if cleaned in ("openlist", "alist", "ol", "115", "115open", "115cloud"):
            return PROVIDER_OPENLIST
    return PROVIDER_PIKPAK


def get_selected_magnet_provider() -> DriveProvider:
    """读取当前配置选中的磁力解析渠道。"""
    raw: object = JAV_CONFIG.get_config("magnet_provider").data
    return normalize_provider(raw)


def get_provider_display_name(provider: DriveProvider) -> str:
    return _PROVIDER_DISPLAY_NAME[provider]


def get_provider_login_cmd(provider: DriveProvider) -> str:
    return _PROVIDER_LOGIN_CMD[provider]


def get_proxy_for(service: str) -> str:
    """按 proxy_targets 策略返回指定服务使用的代理地址；未勾选或未配置时返回空串（直连）。"""
    raw_proxy: object = JAV_CONFIG.get_config("proxy").data
    proxy = raw_proxy.strip() if isinstance(raw_proxy, str) else ""
    if not proxy:
        return ""

    raw_targets: object = JAV_CONFIG.get_config("proxy_targets").data
    if not isinstance(raw_targets, list):
        return proxy
    targets = {item.strip().lower() for item in raw_targets if isinstance(item, str) and item.strip()}
    if service.strip().lower() in targets:
        return proxy
    return ""


def get_proxy_for_provider(provider: DriveProvider) -> str:
    return get_proxy_for(_PROVIDER_PROXY_TARGET[provider])


def normalize_image_search_provider(raw: object) -> ImageSearchProvider:
    """将配置或别名规范化为内部搜图引擎标识。"""
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        if cleaned in ("whos", "whos.tv", "whostv"):
            return SEARCH_PROVIDER_WHOS
    return SEARCH_PROVIDER_AVSCAN


def get_selected_image_search_provider() -> ImageSearchProvider:
    """读取当前配置选中的以图搜番引擎。"""
    raw: object = JAV_CONFIG.get_config("image_search_provider").data
    return normalize_image_search_provider(raw)


def get_image_search_proxy_target(provider: ImageSearchProvider) -> str:
    return _IMAGE_SEARCH_PROXY_TARGET[provider]


def get_image_search_display_name(provider: ImageSearchProvider) -> str:
    return _IMAGE_SEARCH_DISPLAY_NAME[provider]
