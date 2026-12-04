"""PikPak 文件目录树数据构建与卡片渲染入口。"""

from __future__ import annotations

import re
import math
from typing import Generic, TypeVar, Protocol
from dataclasses import field, dataclass
from collections.abc import Sequence

from .html_render import (
    DEFAULT_CARD_WIDTH,
    CardTemplateContext,
    render_card,
    render_card_img,
    render_template,
)

DEFAULT_PAGE_SIZE = 35
PIKPAK_DIR_TEMPLATE = "pikpak_dir.html"


class DirFileEntry(Protocol):
    """目录树渲染所需的文件项结构协议。"""

    @property
    def file_id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def relative_path(self) -> str: ...

    @property
    def size(self) -> int: ...


TFile = TypeVar("TFile", bound=DirFileEntry)


@dataclass(frozen=True)
class PikPakDirFileItem:
    """模板渲染用的单个文件展示项。"""

    index: int
    name: str
    size_text: str


@dataclass(frozen=True)
class PikPakDirNode:
    """模板渲染用的只读目录树节点。"""

    name: str
    files: tuple[PikPakDirFileItem, ...] = ()
    children: tuple[PikPakDirNode, ...] = ()


@dataclass(frozen=True)
class PikPakDirContext(CardTemplateContext):
    """PikPak 目录树卡片 Jinja2 渲染上下文。"""

    root: PikPakDirNode = field(default_factory=lambda: PikPakDirNode(name=""))
    total_count: int = 0
    total_size: str = "0 B"
    page: int = 1
    total_pages: int = 1
    title: str = "PikPak 文件目录"
    cmd_hint: str = "javpp获取 <编号>"


@dataclass
class _MutableTreeNode(Generic[TFile]):
    name: str
    files: list[tuple[int, TFile]] = field(default_factory=list)
    children: dict[str, _MutableTreeNode[TFile]] = field(default_factory=dict)


def _format_size(size: int) -> str:
    if size <= 0:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(size)
    idx = 0
    while value >= 1024.0 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} B"
    return f"{value:.2f} {units[idx]}"


def _natural_key(text: str) -> list[tuple[int, int | str]]:
    parts = re.split(r"(\d+)", text.lower())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p]


def _compact_tree(node: _MutableTreeNode[TFile]) -> _MutableTreeNode[TFile]:
    compacted_children: dict[str, _MutableTreeNode[TFile]] = {}
    for child in node.children.values():
        cur = _compact_tree(child)
        while not cur.files and len(cur.children) == 1:
            only_sub = next(iter(cur.children.values()))
            cur = _MutableTreeNode(
                name=f"{cur.name} / {only_sub.name}",
                files=only_sub.files,
                children=only_sub.children,
            )
        compacted_children[cur.name] = cur
    return _MutableTreeNode(name=node.name, files=node.files, children=compacted_children)


def _build_sorted_tree(indexed_files: list[tuple[int, TFile]]) -> _MutableTreeNode[TFile]:
    root: _MutableTreeNode[TFile] = _MutableTreeNode(name="")
    for idx, item in indexed_files:
        parts = [p for p in item.relative_path.split("/") if p]
        if not parts:
            parts = [item.name or item.file_id]
        cur = root
        for folder in parts[:-1]:
            if folder not in cur.children:
                cur.children[folder] = _MutableTreeNode(name=folder)
            cur = cur.children[folder]
        cur.files.append((idx, item))

    compacted = _compact_tree(root)

    def _sort_recursive(node: _MutableTreeNode[TFile]) -> None:
        node.files.sort(key=lambda pair: _natural_key(pair[1].name))
        ordered_keys = sorted(node.children.keys(), key=_natural_key)
        node.children = {key: node.children[key] for key in ordered_keys}
        for child in node.children.values():
            _sort_recursive(child)

    _sort_recursive(compacted)
    return compacted


def _freeze_tree(node: _MutableTreeNode[TFile]) -> PikPakDirNode:
    return PikPakDirNode(
        name=node.name,
        files=tuple(
            PikPakDirFileItem(
                index=idx,
                name=item.name or item.relative_path,
                size_text=_format_size(item.size),
            )
            for idx, item in node.files
        ),
        children=tuple(_freeze_tree(child) for child in node.children.values()),
    )


def order_files_by_tree(files: Sequence[TFile]) -> list[TFile]:
    """按目录树展示顺序（单链折叠 + 同级自然排序）返回稳定有序的文件列表。"""
    tree = _build_sorted_tree([(0, item) for item in files])
    ordered: list[TFile] = []

    def _collect(node: _MutableTreeNode[TFile]) -> None:
        for _, item in node.files:
            ordered.append(item)
        for child in node.children.values():
            _collect(child)

    _collect(tree)
    return ordered


def build_pikpak_dir_context(
    ordered_files: Sequence[DirFileEntry],
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> PikPakDirContext:
    """构建分页后的 PikPak 目录树模板上下文。"""
    safe_page_size = max(10, page_size)
    total_count = len(ordered_files)
    total_pages = max(1, math.ceil(total_count / safe_page_size))
    current_page = max(1, min(page, total_pages))

    start = (current_page - 1) * safe_page_size
    page_slice: list[tuple[int, DirFileEntry]] = [
        (start + offset + 1, item) for offset, item in enumerate(ordered_files[start : start + safe_page_size])
    ]
    page_tree = _freeze_tree(_build_sorted_tree(page_slice))

    return PikPakDirContext(
        root=page_tree,
        total_count=total_count,
        total_size=_format_size(sum(item.size for item in ordered_files)),
        page=current_page,
        total_pages=total_pages,
    )


def render_pikpak_dir_html(
    ordered_files: Sequence[DirFileEntry],
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[str, int, int]:
    """用 Jinja2 模板渲染 PikPak 目录树 HTML。"""
    ctx = build_pikpak_dir_context(ordered_files, page=page, page_size=page_size)
    return render_template(PIKPAK_DIR_TEMPLATE, ctx), ctx.page, ctx.total_pages


async def render_pikpak_dir_bytes(
    ordered_files: Sequence[DirFileEntry],
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[bytes, int, int]:
    """渲染 PikPak 目录树并返回原始 PNG 字节。"""
    ctx = build_pikpak_dir_context(ordered_files, page=page, page_size=page_size)
    png_bytes = await render_card(PIKPAK_DIR_TEMPLATE, ctx, width=DEFAULT_CARD_WIDTH)
    return png_bytes, ctx.page, ctx.total_pages


async def render_pikpak_dir_image(
    ordered_files: Sequence[DirFileEntry],
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[str, int, int]:
    """渲染 PikPak 目录树并经 convert_img 转换为可发送图片数据。"""
    ctx = build_pikpak_dir_context(ordered_files, page=page, page_size=page_size)
    img_data = await render_card_img(PIKPAK_DIR_TEMPLATE, ctx, width=DEFAULT_CARD_WIDTH)
    return img_data, ctx.page, ctx.total_pages
