"""JavUID 帮助图加载与渲染。"""

from __future__ import annotations

import json
from typing import Dict, List, Tuple
from pathlib import Path

import aiofiles
from PIL import Image

from gsuid_core.sv import get_plugin_available_prefix
from gsuid_core.pool import to_thread
from gsuid_core.help.model import PluginHelp
from gsuid_core.help.draw_new_plugin_help import get_new_help

from ..version import JavUID_version

HELP_DIR: Path = Path(__file__).resolve().parent
HELP_DATA: Path = HELP_DIR / "help.json"
ICON_PATH: Path = HELP_DIR / "icon_path"
TEXT_PATH: Path = HELP_DIR / "texture2d"
ICON: Path = HELP_DIR.parent.parent / "ICON.png"

_BANNER_SUB_TEXT = "搜图识番 · 番号磁力检索 · 多网盘离线解析"
_VERSION_BADGE_COLOR: Tuple[int, int, int] = (232, 30, 124)
_TITLE_COLOR: Tuple[int, int, int] = (248, 249, 252)
_BANNER_SUB_COLOR: Tuple[int, int, int] = (196, 200, 214)
_CAG_SUB_COLOR: Tuple[int, int, int] = (172, 178, 196)
_COLUMN = 4
_CAG_BAR_COUNT = 5


def load_plugin_icon() -> Image.Image:
    """读取根目录插件图标副本，避免长期持有文件句柄。"""
    with Image.open(ICON) as img:
        return img.convert("RGBA").copy()


def _load_image_copy(path: Path, *, mode: str | None = None) -> Image.Image:
    with Image.open(path) as img:
        return (img.convert(mode) if mode is not None else img).copy()


async def get_help_data() -> Dict[str, PluginHelp]:
    """异步读取 help.json。"""
    async with aiofiles.open(HELP_DATA, "rb") as file:
        return json.loads(await file.read())


@to_thread
def _load_textures() -> Tuple[Image.Image, Image.Image, Image.Image, List[Image.Image], Image.Image, Image.Image]:
    plugin_icon = load_plugin_icon()
    banner_bg = _load_image_copy(TEXT_PATH / "banner_bg.jpg", mode="RGB")
    help_bg = _load_image_copy(TEXT_PATH / "bg.jpg", mode="RGB")
    cag_bgs = [_load_image_copy(TEXT_PATH / f"cag_bg_{idx}.png", mode="RGBA") for idx in range(_CAG_BAR_COUNT)]
    item_bg = _load_image_copy(TEXT_PATH / "item.png", mode="RGBA")
    footer = _load_image_copy(TEXT_PATH / "footer.png", mode="RGBA")
    return plugin_icon, banner_bg, help_bg, cag_bgs, item_bg, footer


async def get_help(pm: int = 6) -> str | bytes:
    """渲染并返回 JavUID 帮助图。"""
    plugin_icon, banner_bg, help_bg, cag_bgs, item_bg, footer = await _load_textures()
    plugin_help = await get_help_data()
    prefix = get_plugin_available_prefix("JavUID")
    return await get_new_help(
        plugin_name="JavUID",
        plugin_info={f"v{JavUID_version}": _VERSION_BADGE_COLOR},  # type: ignore[dict-item]
        plugin_icon=plugin_icon,
        plugin_help=plugin_help,
        plugin_prefix=prefix,
        help_mode="dark",
        banner_bg=banner_bg,
        banner_sub_text=_BANNER_SUB_TEXT,
        help_bg=help_bg,
        cag_bg=cag_bgs,
        item_bg=item_bg,
        icon_path=ICON_PATH,
        footer=footer,
        column=_COLUMN,
        need_cover=False,
        enable_cache=True,
        pm=pm,
        banner_title_color=_TITLE_COLOR,
        banner_sub_color=_BANNER_SUB_COLOR,
        cag_title_color=_TITLE_COLOR,
        cag_sub_color=_CAG_SUB_COLOR,
        plugin_icon_size=128,
    )
