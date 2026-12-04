from __future__ import annotations

import re
from dataclasses import dataclass

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment

from .pikpak_drive import (
    PikPakResolvedFile,
    PikPakCollectedFile,
    format_file_size,
    delete_pikpak_folder,
    normalize_parse_source,
    fetch_pikpak_direct_links,
    submit_and_collect_pikpak_link,
)
from ..utils.render import (
    DEFAULT_PAGE_SIZE,
    order_files_by_tree,
    render_pikpak_dir_image,
)
from ..jav_config.jav_config import JAV_CONFIG
from ..jav_login.login_cache import TimedLoginCache
from ..utils.database.models import PikPakUser
from ..jav_login.pikpak_service import ensure_pikpak_session

sv_pikpak_parse = SV("JavPikPak解析", pm=6, area="ALL")

_DIR_KV_RE = re.compile(r"^(?:目录|文件夹|dir|folder)[:=](.+)$", re.IGNORECASE)
_RANGE_RE = re.compile(r"^(\d+)\s*[-~到]\s*(\d+)$")
_DIR_CACHE_TTL_SEC = 1800.0

_DIR_SESSION_CACHE: TimedLoginCache[PikPakDirSession] = TimedLoginCache(
    timeout=_DIR_CACHE_TTL_SEC,
    maxsize=128,
)


@dataclass(frozen=True)
class PikPakDirSession:
    """单次多文件解析后的内存目录快照（编号 1..N 与 files[0..N-1] 一一对应）。"""

    owner_user_id: str
    owner_bot_id: str
    account: str
    folder_path: str
    job_folder_id: str
    files: list[PikPakCollectedFile]


def _session_key(user_id: str, bot_id: str) -> str:
    return f"{bot_id}:{user_id}"


def _read_parse_config() -> tuple[str, float, str, float, float, int, bool, bool, bool]:
    raw_proxy: object = JAV_CONFIG.get_config("proxy").data
    raw_timeout: object = JAV_CONFIG.get_config("timeout").data
    raw_root_folder: object = JAV_CONFIG.get_config("pikpak_root_folder").data
    raw_parse_timeout: object = JAV_CONFIG.get_config("pikpak_parse_timeout").data
    raw_poll_interval: object = JAV_CONFIG.get_config("pikpak_poll_interval").data
    raw_max_files: object = JAV_CONFIG.get_config("pikpak_max_files").data
    raw_auto_delete: object = JAV_CONFIG.get_config("pikpak_auto_delete").data
    raw_share: object = JAV_CONFIG.get_config("share_pikpak_account").data
    raw_forward: object = JAV_CONFIG.get_config("login_forward").data

    proxy = raw_proxy.strip() if isinstance(raw_proxy, str) else ""
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    root_folder = raw_root_folder.strip() if isinstance(raw_root_folder, str) else "JavUID"
    parse_timeout = (
        float(raw_parse_timeout) if isinstance(raw_parse_timeout, (int, float)) and raw_parse_timeout >= 15 else 120.0
    )
    poll_interval = (
        float(raw_poll_interval) if isinstance(raw_poll_interval, (int, float)) and raw_poll_interval >= 1 else 3.0
    )
    max_files = raw_max_files if isinstance(raw_max_files, int) and 1 <= raw_max_files <= 20 else 5
    auto_delete = isinstance(raw_auto_delete, bool) and raw_auto_delete
    share_account = isinstance(raw_share, bool) and raw_share
    use_forward = isinstance(raw_forward, bool) and raw_forward
    return (
        proxy,
        timeout,
        root_folder,
        parse_timeout,
        poll_interval,
        max_files,
        auto_delete,
        share_account,
        use_forward,
    )


def parse_command_args(raw_text: str, default_folder: str) -> tuple[str, str]:
    """解析命令参数，提取目标链接与可选的临时覆盖目录（目录=xxx / dir=xxx / -d xxx）。"""
    tokens = raw_text.strip().split()
    folder = default_folder
    remaining: list[str] = []
    idx = 0

    while idx < len(tokens):
        token = tokens[idx]
        if token in ("-d", "--dir") and idx + 1 < len(tokens):
            folder = tokens[idx + 1].strip()
            idx += 2
            continue
        matched = _DIR_KV_RE.match(token)
        if matched is not None:
            folder = matched.group(1).strip()
            idx += 1
            continue
        remaining.append(token)
        idx += 1

    for token in remaining:
        if normalize_parse_source(token) is not None:
            return token, folder
    return (" ".join(remaining).strip(), folder)


def parse_index_selection(raw_text: str, total: int, max_count: int) -> list[int] | str:
    """解析用户输入的编号选择（支持 3 / 1 2 5 / 1,3,5 / 1-3），返回去重后的 1-based 编号列表。"""
    cleaned = raw_text.strip()
    if not cleaned:
        return f"请输入文件编号（范围 1～{total}），例如：javpp获取 1 或 javpp获取 1-3"

    parts = [seg.strip() for seg in re.split(r"[\s,，、]+", cleaned) if seg.strip()]
    selected: list[int] = []
    seen: set[int] = set()

    for part in parts:
        range_match = _RANGE_RE.match(part)
        if range_match is not None:
            start = int(range_match.group(1))
            end = int(range_match.group(2))
            if start > end:
                start, end = end, start
            if start < 1 or end > total:
                return f"编号范围 {start}-{end} 超出有效范围（1～{total}）。"
            if end - start + 1 > max_count:
                return f"单次最多提取 {max_count} 个文件直链，请缩小区间后分批获取。"
            for num in range(start, end + 1):
                if num not in seen:
                    seen.add(num)
                    selected.append(num)
            continue

        if not part.isdigit():
            return f"无法识别编号「{part}」，请输入纯数字或区间（如 1 2 5 或 1-3）。"
        num = int(part)
        if num < 1 or num > total:
            return f"编号 {num} 超出有效范围（1～{total}）。"
        if num not in seen:
            seen.add(num)
            selected.append(num)

    if not selected:
        return f"请输入有效文件编号（1～{total}）。"
    if len(selected) > max_count:
        return f"单次最多提取 {max_count} 个文件直链（当前选择了 {len(selected)} 个），请分批获取。"
    return selected


async def _resolve_pikpak_account(
    user_id: str,
    bot_id: str,
    *,
    share_account: bool,
) -> PikPakUser | str:
    own = await PikPakUser.get_by_user(user_id, bot_id)
    if own is not None and own.refresh_token:
        return await ensure_pikpak_session(user_id, bot_id)

    if share_account:
        shared = await PikPakUser.get_any_valid()
        if shared is not None and shared.refresh_token:
            return await ensure_pikpak_session(shared.user_id, shared.bot_id)

    return "您尚未登录 PikPak，请先发送 javpp登录 或 javpikpak登录 扫码登录。"


def _format_links_nodes(
    *,
    account: str,
    folder_path: str,
    files: list[tuple[int, PikPakResolvedFile]],
    warnings: list[str],
    deleted_temp: bool = False,
) -> list[Message]:
    location_line = f"云端目录：{folder_path}（已自动清理）" if deleted_temp else f"云端目录：{folder_path}"
    header = f"[JavUID] PikPak 直链获取完成（账号：{account}）\n{location_line}"
    nodes: list[Message] = [MessageSegment.text(header)]

    for num, item in files:
        lines = [
            f"[{num}] {item.relative_path}",
            f"大小：{format_file_size(item.size)}",
        ]
        if item.expire_at:
            lines.append(f"有效期：{item.expire_at}")
        lines.append(f"直链：{item.direct_url}")
        nodes.append(MessageSegment.text("\n".join(lines)))

    if warnings:
        nodes.append(MessageSegment.text("部分提示：\n" + "\n".join(f"- {w}" for w in warnings[:3])))
    return nodes


def _format_links_text(
    *,
    account: str,
    folder_path: str,
    files: list[tuple[int, PikPakResolvedFile]],
    warnings: list[str],
    deleted_temp: bool = False,
) -> str:
    location_line = f"云端目录：{folder_path}（已自动清理）" if deleted_temp else f"云端目录：{folder_path}"
    lines: list[str] = [
        f"[JavUID] PikPak 直链获取完成（账号：{account}）",
        location_line,
    ]
    for num, item in files:
        lines.append(f"\n[{num}] {item.relative_path}（{format_file_size(item.size)}）")
        if item.expire_at:
            lines.append(f"有效期：{item.expire_at}")
        lines.append(item.direct_url)

    if warnings:
        lines.append("\n部分提示：" + "；".join(warnings[:3]))
    return "\n".join(lines)


async def _send_direct_links(
    bot: Bot,
    ev: Event,
    *,
    account: str,
    folder_path: str,
    files: list[tuple[int, PikPakResolvedFile]],
    warnings: list[str],
    use_forward: bool,
    deleted_temp: bool = False,
) -> None:
    at_sender = ev.group_id is not None
    if ev.group_id is not None and (use_forward or len(files) > 2):
        nodes = _format_links_nodes(
            account=account,
            folder_path=folder_path,
            files=files,
            warnings=warnings,
            deleted_temp=deleted_temp,
        )
        await bot.send(MessageSegment.node(nodes))
        return

    text = _format_links_text(
        account=account,
        folder_path=folder_path,
        files=files,
        warnings=warnings,
        deleted_temp=deleted_temp,
    )
    await bot.send(text, at_sender=at_sender)


async def _send_directory_pages(
    bot: Bot,
    ev: Event,
    session: PikPakDirSession,
    *,
    page: int,
    use_forward: bool,
    send_all_when_small: bool,
) -> None:
    at_sender = ev.group_id is not None
    first_img, current_page, total_pages = await render_pikpak_dir_image(
        session.files,
        page=page,
        page_size=DEFAULT_PAGE_SIZE,
    )

    if total_pages == 1:
        await bot.send(MessageSegment.image(first_img), at_sender=at_sender)
        return

    if send_all_when_small and total_pages <= 3 and current_page == 1:
        images: list[Message] = [MessageSegment.image(first_img)]
        for next_page in range(2, total_pages + 1):
            img_data, _, _ = await render_pikpak_dir_image(
                session.files,
                page=next_page,
                page_size=DEFAULT_PAGE_SIZE,
            )
            images.append(MessageSegment.image(img_data))
        if ev.group_id is not None or use_forward:
            await bot.send(MessageSegment.node(images))
        else:
            await bot.send(images, at_sender=at_sender)
        return

    segments: list[Message] = [
        MessageSegment.image(first_img),
        MessageSegment.text(
            f"[JavUID] 当前第 {current_page}/{total_pages} 页，发送 javpp目录 <页码> 翻页，javpp获取 <编号> 取直链。"
        ),
    ]
    await bot.send(segments, at_sender=at_sender)


@sv_pikpak_parse.on_command(
    ("pp解析", "PP解析", "pikpak解析", "PikPak解析"),
    block=True,
)
async def jav_pikpak_parse_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    (
        proxy,
        timeout,
        default_folder,
        parse_timeout,
        poll_interval,
        _,
        auto_delete,
        share_account,
        use_forward,
    ) = _read_parse_config()

    raw_link, target_folder = parse_command_args(ev.text, default_folder)
    if not raw_link:
        await bot.send(
            "[JavUID] 用法：javpp解析 <磁链/InfoHash/下载链接>\n"
            "可选临时指定目录：javpp解析 目录=My Pack/JavUID <链接>\n"
            f"当前默认保存目录：{default_folder or '默认下载目录'}",
            at_sender=at_sender,
        )
        return

    if normalize_parse_source(raw_link) is None:
        await bot.send(
            "[JavUID] 无法识别该链接，请提供 magnet:? 磁链、40位 InfoHash、ed2k:// 或 http(s):// 链接。",
            at_sender=at_sender,
        )
        return

    account_or_err = await _resolve_pikpak_account(
        ev.user_id,
        ev.bot_id,
        share_account=share_account,
    )
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    folder_tip = target_folder or "默认下载目录"
    await bot.send(
        f"[JavUID] 已向 PikPak 提交解析任务（保存至：{folder_tip}），正在等待云端缓存...",
        at_sender=at_sender,
    )

    prepared = await submit_and_collect_pikpak_link(
        account_or_err,
        raw_link,
        root_folder=target_folder,
        proxy=proxy,
        timeout=timeout,
        parse_timeout=parse_timeout,
        poll_interval=poll_interval,
    )
    if isinstance(prepared, str):
        logger.warning(f"[JavUID·PikPak] 解析失败 user_id={ev.user_id}: {prepared}")
        await bot.send(f"[JavUID] {prepared}", at_sender=at_sender)
        return

    ordered_files = order_files_by_tree(prepared.files)
    session = PikPakDirSession(
        owner_user_id=prepared.owner_user_id,
        owner_bot_id=prepared.owner_bot_id,
        account=prepared.account,
        folder_path=prepared.folder_path,
        job_folder_id=prepared.job_folder_id,
        files=ordered_files,
    )
    cache_key = _session_key(ev.user_id, ev.bot_id)

    # 单文件磁链直接一步出直链，省去二次输入编号
    if len(ordered_files) == 1:
        resolved_files, warnings = await fetch_pikpak_direct_links(
            account_or_err,
            ordered_files,
            proxy=proxy,
            timeout=timeout,
        )
        if not resolved_files:
            detail_hint = "；".join(warnings[:2]) if warnings else "未获取到有效下载直链"
            await bot.send(f"[JavUID] 提取 PikPak 直链失败：{detail_hint}", at_sender=at_sender)
            return

        deleted_temp = False
        if auto_delete:
            del_err = await delete_pikpak_folder(
                account_or_err,
                prepared.job_folder_id,
                proxy=proxy,
                timeout=timeout,
            )
            if del_err is None:
                deleted_temp = True
            else:
                warnings.append(f"清理临时目录失败：{del_err}")
        else:
            _DIR_SESSION_CACHE.set(cache_key, session, ttl=_DIR_CACHE_TTL_SEC)

        logger.info(f"[JavUID·PikPak] 单文件解析完成 user_id={ev.user_id} folder={prepared.folder_path}")
        await _send_direct_links(
            bot,
            ev,
            account=prepared.account,
            folder_path=prepared.folder_path,
            files=[(1, resolved_files[0])],
            warnings=warnings,
            use_forward=use_forward,
            deleted_temp=deleted_temp,
        )
        return

    _DIR_SESSION_CACHE.set(cache_key, session, ttl=_DIR_CACHE_TTL_SEC)
    logger.info(
        f"[JavUID·PikPak] 多文件解析完成 user_id={ev.user_id} folder={prepared.folder_path} files={len(ordered_files)}"
    )
    await _send_directory_pages(
        bot,
        ev,
        session,
        page=1,
        use_forward=use_forward,
        send_all_when_small=True,
    )


@sv_pikpak_parse.on_command(
    ("pp获取", "PP获取", "pikpak获取", "PikPak获取"),
    block=True,
)
async def jav_pikpak_fetch_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    proxy, timeout, _, _, _, max_files, _, _, use_forward = _read_parse_config()

    session = _DIR_SESSION_CACHE.get(_session_key(ev.user_id, ev.bot_id))
    if session is None or not session.files:
        await bot.send(
            "[JavUID] 当前没有缓存的 PikPak 解析目录（可能已过期），请先发送 javpp解析 <磁链>。",
            at_sender=at_sender,
        )
        return

    selection = parse_index_selection(ev.text, len(session.files), max_files)
    if isinstance(selection, str):
        await bot.send(f"[JavUID] {selection}", at_sender=at_sender)
        return

    account_or_err = await ensure_pikpak_session(session.owner_user_id, session.owner_bot_id)
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    target_items = [session.files[num - 1] for num in selection]
    resolved_files, warnings = await fetch_pikpak_direct_links(
        account_or_err,
        target_items,
        proxy=proxy,
        timeout=timeout,
    )
    if not resolved_files:
        detail_hint = "；".join(warnings[:2]) if warnings else "未获取到有效下载直链"
        await bot.send(f"[JavUID] 提取 PikPak 直链失败：{detail_hint}", at_sender=at_sender)
        return

    file_id_to_num = {session.files[num - 1].file_id: num for num in selection}
    numbered_resolved: list[tuple[int, PikPakResolvedFile]] = [
        (file_id_to_num[item.file_id] if item.file_id in file_id_to_num else idx + 1, item)
        for idx, item in enumerate(resolved_files)
    ]
    await _send_direct_links(
        bot,
        ev,
        account=session.account,
        folder_path=session.folder_path,
        files=numbered_resolved,
        warnings=warnings,
        use_forward=use_forward,
    )


@sv_pikpak_parse.on_command(
    ("pp目录", "PP目录", "pikpak目录", "PikPak目录"),
    block=True,
)
async def jav_pikpak_dir_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    _, _, _, _, _, _, _, _, use_forward = _read_parse_config()

    session = _DIR_SESSION_CACHE.get(_session_key(ev.user_id, ev.bot_id))
    if session is None or not session.files:
        await bot.send(
            "[JavUID] 当前没有缓存的 PikPak 解析目录，请先发送 javpp解析 <磁链>。",
            at_sender=at_sender,
        )
        return

    raw_page = ev.text.strip()
    page = 1
    if raw_page:
        if not raw_page.isdigit() or int(raw_page) < 1:
            await bot.send("[JavUID] 页码格式有误，请输入正整数，例如：javpp目录 2", at_sender=at_sender)
            return
        page = int(raw_page)

    await _send_directory_pages(
        bot,
        ev,
        session,
        page=page,
        use_forward=use_forward,
        send_all_when_small=False,
    )


@sv_pikpak_parse.on_fullmatch(
    ("pp清理", "PP清理", "pikpak清理", "PikPak清理"),
    block=True,
)
async def jav_pikpak_clean_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    proxy, timeout, _, _, _, _, _, _, _ = _read_parse_config()

    cache_key = _session_key(ev.user_id, ev.bot_id)
    session = _DIR_SESSION_CACHE.get(cache_key)
    if session is None:
        await bot.send("[JavUID] 当前没有待清理的 PikPak 临时目录。", at_sender=at_sender)
        return

    account_or_err = await ensure_pikpak_session(session.owner_user_id, session.owner_bot_id)
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    del_err = await delete_pikpak_folder(
        account_or_err,
        session.job_folder_id,
        proxy=proxy,
        timeout=timeout,
    )
    if del_err is not None:
        await bot.send(f"[JavUID] 清理云端临时目录失败：{del_err}", at_sender=at_sender)
        return

    _DIR_SESSION_CACHE.delete(cache_key)
    logger.info(f"[JavUID·PikPak] 已清理临时目录 user_id={ev.user_id} folder={session.folder_path}")
    await bot.send(f"[JavUID] 已删除 PikPak 云端临时目录：{session.folder_path}", at_sender=at_sender)
