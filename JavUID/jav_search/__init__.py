from __future__ import annotations

import asyncio

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.utils.image.image_io import (
    sniff_image_mime,
    unwrap_image_url,
    decode_local_or_inline_image_bytes,
)

from .whos_api import (
    DEFAULT_WHOS_FINGERPRINT,
    WhosMatchItem,
    WhosSearchResult,
    fetch_image_bytes,
    search_image_on_whos,
)
from .javdb_api import (
    JavDBMagnetItem,
    JavDBMovieDetail,
    JavDBSearchCandidate,
    query_javdb,
)
from .avscan_api import search_image_on_avscan
from ..jav_login.javdb_auth import normalize_base_url
from ..jav_config.jav_config import (
    JAV_CONFIG,
    PROXY_TARGET_WHOS,
    PROXY_TARGET_JAVDB,
    SEARCH_PROVIDER_WHOS,
    get_proxy_for,
    get_image_search_proxy_target,
    get_selected_image_search_provider,
)
from ..utils.database.models import JavDBUser

sv_jav_search = SV("Jav搜图", pm=6, area="ALL")
sv_jav_code = SV("Jav搜车", pm=6, area="ALL")

_GROUP_IMAGE_HINT = "如需显示图片请私聊使用"


def _extract_image_source(ev: Event) -> str | None:
    """从当前事件提取图片来源（优先消息内/引用图片，其次文本中的图片 URL）。"""
    for item in ev.image_list:
        if isinstance(item, str) and item.strip():
            return item.strip()
    if isinstance(ev.image, str) and ev.image.strip():
        return ev.image.strip()
    text = ev.text.strip()
    if text.startswith(("http://", "https://")):
        return text.split()[0]
    return None


async def _load_source_image_bytes(
    source: str,
    *,
    proxy: str,
    timeout: float,
) -> bytes | str:
    """将 Event 中的图片引用（内联/本地/远程 URL）解析为有效图片字节。"""
    local_bytes, err = decode_local_or_inline_image_bytes(source, allow_raw_base64=False)
    if err is not None:
        logger.warning(f"[JavUID·搜图] 读取源图片失败: {err}")
        return "读取图片失败，请重新发送有效图片"
    if local_bytes is not None:
        if sniff_image_mime(local_bytes) is None:
            return "无法识别的图片格式，请发送 JPG / PNG / GIF / WebP 图片"
        return local_bytes

    url = unwrap_image_url(source)
    # 聊天平台图床通常直连更快，失败后再尝试代理
    img_bytes = await fetch_image_bytes(url, proxy="", timeout=timeout)
    if img_bytes is None and proxy.strip():
        img_bytes = await fetch_image_bytes(url, proxy=proxy, timeout=timeout)
    if img_bytes is None:
        return "下载待搜索图片失败，请重新发送图片"
    if sniff_image_mime(img_bytes) is None:
        return "链接内容不是有效图片，请直接发送图片"
    return img_bytes


async def _fetch_preview_image(
    item: WhosMatchItem,
    *,
    proxy: str,
    timeout: float,
    impersonate: str = "",
) -> bytes | None:
    for url in (item.cover_url, item.frame_url):
        if not url:
            continue
        data = await fetch_image_bytes(url, proxy=proxy, timeout=timeout, impersonate=impersonate)
        if data is not None and sniff_image_mime(data) is not None:
            return data
    return None


def _format_match_meta(item: WhosMatchItem) -> str:
    parts = [f"相似度：{item.similarity}"]
    if item.timestamp:
        parts.append(f"时间点：{item.timestamp}")
    return " | ".join(parts)


def format_group_reply(result: WhosSearchResult, max_results: int) -> str:
    """构造群聊纯文本回复（番号、相似度、可选时间点/链接及私聊看图提示）。"""
    shown = result.items[:max_results]
    lines: list[str] = [f"🔍 搜图结果（共 {result.total_count} 条，展示前 {len(shown)} 条）："]
    for idx, item in enumerate(shown, start=1):
        lines.append(f"{idx}. {item.code} | {_format_match_meta(item)}")
        if item.detail_url:
            lines.append(f"   链接：{item.detail_url}")
    if result.result_url:
        lines.append(f"\n结果页：{result.result_url}")
    lines.append(_GROUP_IMAGE_HINT)
    return "\n".join(lines)


async def build_direct_reply(
    result: WhosSearchResult,
    max_results: int,
    *,
    proxy: str,
    timeout: float,
    impersonate: str = "",
) -> list[Message]:
    """构造私聊图文回复（在番号、相似度、可选时间点/链接基础上附带图片）。"""
    shown = result.items[:max_results]
    previews = await asyncio.gather(
        *[_fetch_preview_image(item, proxy=proxy, timeout=timeout, impersonate=impersonate) for item in shown]
    )
    messages: list[Message] = [
        MessageSegment.text(f"🔍 搜图结果（共 {result.total_count} 条，展示前 {len(shown)} 条）：")
    ]
    for idx, (item, img_bytes) in enumerate(zip(shown, previews), start=1):
        text = f"\n{idx}. {item.code} | {_format_match_meta(item)}"
        if item.detail_url:
            text += f"\n链接：{item.detail_url}"
        messages.append(MessageSegment.text(text))
        if img_bytes is not None:
            messages.append(MessageSegment.image(img_bytes))
    if result.result_url:
        messages.append(MessageSegment.text(f"\n结果页：{result.result_url}"))
    return messages


def _read_config(service: str = PROXY_TARGET_WHOS) -> tuple[str, int, float]:
    raw_max: object = JAV_CONFIG.get_config("max_results").data
    raw_timeout: object = JAV_CONFIG.get_config("timeout").data

    proxy = get_proxy_for(service)
    max_results = raw_max if isinstance(raw_max, int) and raw_max >= 1 else 3
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    return proxy, min(max_results, 10), timeout


def _read_whos_fingerprint() -> str:
    raw: object = JAV_CONFIG.get_config("whos_fingerprint").data
    return raw.strip() if isinstance(raw, str) and raw.strip() else DEFAULT_WHOS_FINGERPRINT


def _read_javdb_search_config() -> tuple[str, str, int, int, float, bool]:
    proxy, max_results, timeout = _read_config(PROXY_TARGET_JAVDB)
    raw_base: object = JAV_CONFIG.get_config("javdb_base_url").data
    raw_magnets: object = JAV_CONFIG.get_config("max_magnets").data
    raw_share: object = JAV_CONFIG.get_config("share_javdb_cookie").data

    base_url = normalize_base_url(raw_base if isinstance(raw_base, str) else "")
    max_magnets = raw_magnets if isinstance(raw_magnets, int) and raw_magnets >= 1 else 5
    share_cookie = raw_share if isinstance(raw_share, bool) else True
    return proxy, base_url, max_results, min(max_magnets, 20), timeout, share_cookie


async def _resolve_javdb_cookie(
    user_id: str,
    bot_id: str,
    *,
    share_cookie: bool,
) -> tuple[str, JavDBUser | None]:
    """按优先级解析 JavDB Cookie：本人有效 Cookie -> 库内共用有效 Cookie -> 游客。"""
    own = await JavDBUser.get_by_user(user_id, bot_id)
    if own is not None and own.status == "valid" and own.cookie:
        return own.cookie, own
    if share_cookie:
        shared = await JavDBUser.get_any_valid()
        if shared is not None and shared.cookie:
            return shared.cookie, shared
    return "", None


def build_javdb_candidates_node(
    query: str,
    candidates: list[JavDBSearchCandidate],
    max_results: int,
) -> Message:
    """未精确命中番号时，将候选影片列表组装为合并转发节点（每部候选一条节点）。"""
    limit = max(max_results, 5)
    shown = candidates[:limit]
    nodes: list[Message] = [
        MessageSegment.text(
            f"🔎 未精确匹配「{query}」，找到 {len(candidates)} 部候选影片（展示前 {len(shown)} 部）\n"
            "请发送「jav搜索 番号」查看详情与磁力链接"
        )
    ]
    for idx, cand in enumerate(shown, start=1):
        meta_parts: list[str] = []
        if cand.release_date:
            meta_parts.append(cand.release_date)
        if cand.tags:
            meta_parts.append(" ".join(f"[{t}]" for t in cand.tags))
        meta_suffix = f" | {' '.join(meta_parts)}" if meta_parts else ""
        cand_lines: list[str] = [f"{idx}. {cand.code}{meta_suffix}"]
        if cand.title:
            cand_lines.append(cand.title)
        cand_lines.append(f"链接：{cand.detail_url}")
        nodes.append(MessageSegment.text("\n".join(cand_lines)))
    return MessageSegment.node(nodes)


def format_javdb_intro_text(
    detail: JavDBMovieDetail,
    max_magnets: int,
    *,
    include_group_hint: bool,
) -> str:
    """构造 JavDB 影片介绍节点文本（含元数据、磁力统计及可选私聊看图提示）。"""
    lines: list[str] = [f"🎬 {detail.code}"]
    if detail.title and detail.title != detail.code:
        lines.append(f"标题：{detail.title}")
    if detail.release_date:
        lines.append(f"发行日期：{detail.release_date}")
    if detail.runtime:
        lines.append(f"时长：{detail.runtime}")
    if detail.studio:
        lines.append(f"片商：{detail.studio}")
    if detail.series:
        lines.append(f"系列：{detail.series}")
    if detail.actors:
        lines.append(f"演员：{', '.join(detail.actors)}")
    if detail.tags:
        lines.append(f"标签：{', '.join(detail.tags[:12])}")
    if detail.score:
        lines.append(f"评分：{detail.score}")
    lines.append(f"详情：{detail.detail_url}")

    if detail.magnets:
        shown_count = min(len(detail.magnets), max_magnets)
        lines.append(f"\n🧲 磁力/资源链接：共 {len(detail.magnets)} 条，下方展示前 {shown_count} 条")
    else:
        lines.append("\n🧲 暂未收录磁力链接")

    if include_group_hint:
        lines.append(f"\n{_GROUP_IMAGE_HINT}")
    return "\n".join(lines)


def format_javdb_magnet_text(idx: int, item: JavDBMagnetItem) -> str:
    """构造单条磁力/ED2K 资源节点文本（信息与链接同节点）。"""
    tag_prefix = "".join(f"[{t}]" for t in item.tags)
    info_parts = [p for p in (item.meta, item.date) if p]
    info_suffix = f"（{' | '.join(info_parts)}）" if info_parts else ""
    return f"{idx}. {tag_prefix}{item.name}{info_suffix}\n{item.link}"


async def build_javdb_detail_node(
    detail: JavDBMovieDetail,
    max_magnets: int,
    *,
    include_cover: bool,
    include_group_hint: bool,
    proxy: str,
    timeout: float,
) -> Message:
    """构造 JavDB 详情合并转发：node[封面图(仅私聊), 所有介绍, 磁力1, 磁力2, ...]。"""
    nodes: list[Message] = []
    if include_cover and detail.cover_url:
        cover_bytes = await fetch_image_bytes(detail.cover_url, proxy=proxy, timeout=timeout)
        if cover_bytes is not None and sniff_image_mime(cover_bytes) is not None:
            nodes.append(MessageSegment.image(cover_bytes))

    nodes.append(
        MessageSegment.text(format_javdb_intro_text(detail, max_magnets, include_group_hint=include_group_hint))
    )
    for idx, item in enumerate(detail.magnets[:max_magnets], start=1):
        nodes.append(MessageSegment.text(format_javdb_magnet_text(idx, item)))
    return MessageSegment.node(nodes)


@sv_jav_search.on_command(("搜图", "识图", "以图搜番", "以图搜片"), block=True)
async def jav_image_search(bot: Bot, ev: Event) -> None:
    image_source = _extract_image_source(ev)
    if image_source is None:
        resp = await bot.receive_resp("请发送要搜索的图片（60秒内有效）", timeout=60)
        if resp is None:
            await bot.send("等待图片超时，请重新触发搜图命令")
            return
        image_source = _extract_image_source(resp)
        if image_source is None:
            await bot.send("未检测到图片，请附带图片后重试")
            return

    provider = get_selected_image_search_provider()
    proxy_target = get_image_search_proxy_target(provider)
    proxy, max_results, timeout = _read_config(proxy_target)
    impersonate = _read_whos_fingerprint() if provider == SEARCH_PROVIDER_WHOS else ""
    image_bytes = await _load_source_image_bytes(image_source, proxy=proxy, timeout=timeout)
    if isinstance(image_bytes, str):
        await bot.send(image_bytes)
        return

    if provider == SEARCH_PROVIDER_WHOS:
        result = await search_image_on_whos(image_bytes, proxy=proxy, timeout=timeout, impersonate=impersonate)
    else:
        result = await search_image_on_avscan(image_bytes, proxy=proxy, timeout=timeout)
    if isinstance(result, str):
        await bot.send(f"搜图失败：{result}")
        return
    if not result.items:
        empty_msg = "未找到匹配的影片。"
        if result.result_url:
            empty_msg += f"\n结果页：{result.result_url}"
        await bot.send(empty_msg)
        return

    if ev.user_type == "direct":
        direct_messages = await build_direct_reply(
            result,
            max_results,
            proxy=proxy,
            timeout=timeout,
            impersonate=impersonate,
        )
        await bot.send(direct_messages)
        return

    await bot.send(format_group_reply(result, max_results))


@sv_jav_code.on_command(("搜索", "搜车"), block=True)
async def jav_code_search(bot: Bot, ev: Event) -> None:
    query = ev.text.strip()
    if not query:
        await bot.send("请输入要搜索的番号或关键词，例如：jav搜索 SSNI-242")
        return

    proxy, base_url, max_results, max_magnets, timeout, share_cookie = _read_javdb_search_config()
    cookie, cookie_owner = await _resolve_javdb_cookie(
        ev.user_id,
        ev.bot_id,
        share_cookie=share_cookie,
    )

    outcome = await query_javdb(
        query,
        base_url=base_url,
        cookie=cookie,
        proxy=proxy,
        timeout=timeout,
    )

    if cookie_owner is not None and outcome.refreshed_cookie:
        await JavDBUser.update_cookie(cookie_owner.user_id, cookie_owner.bot_id, outcome.refreshed_cookie)

    if outcome.need_login:
        if cookie_owner is not None:
            await JavDBUser.mark_invalid(cookie_owner.user_id, cookie_owner.bot_id)
            await bot.send("已保存的 JavDB 登录态已失效，请重新发送 jav登录 后再试。")
            return
        await bot.send("该页面需要登录 JavDB 才能查看，请发送 jav登录 完成登录后重试。")
        return

    if outcome.rate_limited:
        if cookie_owner is None:
            await bot.send("JavDB 游客搜索触发访问频控（HTTP 403），建议发送 jav登录 绑定账号后重试，或稍后再试。")
            return
        await bot.send("JavDB 搜索接口触发访问频控（HTTP 403），请稍后再试。")
        return

    if outcome.error:
        await bot.send(outcome.error)
        return

    if outcome.detail is None:
        await bot.send(build_javdb_candidates_node(query, outcome.candidates, max_results))
        return

    is_direct = ev.user_type == "direct"
    detail_node = await build_javdb_detail_node(
        outcome.detail,
        max_magnets,
        include_cover=is_direct,
        include_group_hint=not is_direct,
        proxy=proxy,
        timeout=timeout,
    )
    await bot.send(detail_node)
