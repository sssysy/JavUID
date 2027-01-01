from __future__ import annotations

import re
from dataclasses import dataclass

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment

from . import player_router
from .drive_models import (
    DrivePreparedJob,
    DriveResolvedFile,
    DriveCollectedFile,
    format_file_size,
    normalize_parse_source,
)
from .pikpak_drive import (
    delete_pikpak_folder,
    fetch_pikpak_direct_links,
    submit_and_collect_pikpak_link,
)
from ..utils.render import (
    DEFAULT_PAGE_SIZE,
    order_files_by_tree,
    render_pikpak_dir_image,
)
from .player_router import create_play_session, is_webapp_player_enabled
from .openlist_drive import (
    OpenListConfig,
    build_openlist_config,
    delete_openlist_folder,
    fetch_openlist_direct_links,
    is_openlist_reusable_folder,
    submit_and_collect_openlist_link,
)
from .guangyapan_drive import (
    delete_guangyapan_folder,
    fetch_guangyapan_direct_links,
    submit_and_collect_guangyapan_link,
)
from ..jav_config.jav_config import (
    JAV_CONFIG,
    PROVIDER_OPENLIST,
    PROVIDER_GUANGYAPAN,
    DriveProvider,
    get_provider_login_cmd,
    get_proxy_for_provider,
    get_provider_display_name,
    get_selected_magnet_provider,
)
from ..jav_login.login_cache import TimedLoginCache
from ..utils.database.models import CloudDriveUser
from ..jav_login.drive_service import ensure_drive_session

# 纯副作用引用：确保加载模块时向共享 FastAPI app 注册播放页路由
_ = player_router

sv_magnet_parse = SV("Jav磁力解析", pm=6, area="ALL")

_DIR_KV_RE = re.compile(r"^(?:目录|文件夹|dir|folder)[:=](.+)$", re.IGNORECASE)
_RANGE_RE = re.compile(r"^(\d+)\s*[-~到]\s*(\d+)$")
_DIR_CACHE_TTL_SEC = 1800.0


@dataclass(frozen=True)
class MagnetDirSession:
    """单次多文件磁力解析后的内存目录快照（编号 1..N 与 files[0..N-1] 一一对应）。"""

    provider: DriveProvider
    owner_user_id: str
    owner_bot_id: str
    account: str
    folder_path: str
    job_folder_id: str
    files: list[DriveCollectedFile]


_DIR_SESSION_CACHE: TimedLoginCache[MagnetDirSession] = TimedLoginCache(
    timeout=_DIR_CACHE_TTL_SEC,
    maxsize=128,
)


def _session_key(user_id: str, bot_id: str) -> str:
    return f"{bot_id}:{user_id}"


def _read_provider_parse_config(
    provider: DriveProvider,
) -> tuple[str, float, str, float, float, int, bool, bool, bool]:
    if provider == PROVIDER_OPENLIST:
        prefix = "openlist"
        root_key = "openlist_mount_path"
        default_root = "/115/JavUID"
        share_key = ""
    elif provider == PROVIDER_GUANGYAPAN:
        prefix = "guangyapan"
        root_key = "guangyapan_root_folder"
        default_root = "JavUID"
        share_key = "share_guangyapan_account"
    else:
        prefix = "pikpak"
        root_key = "pikpak_root_folder"
        default_root = "JavUID"
        share_key = "share_pikpak_account"

    raw_timeout: object = JAV_CONFIG.get_config("timeout").data
    raw_root_folder: object = JAV_CONFIG.get_config(root_key).data
    raw_parse_timeout: object = JAV_CONFIG.get_config(f"{prefix}_parse_timeout").data
    raw_poll_interval: object = JAV_CONFIG.get_config(f"{prefix}_poll_interval").data
    raw_max_files: object = JAV_CONFIG.get_config(f"{prefix}_max_files").data
    raw_auto_delete: object = JAV_CONFIG.get_config(f"{prefix}_auto_delete").data
    raw_share: object = JAV_CONFIG.get_config(share_key).data if share_key else False
    raw_forward: object = JAV_CONFIG.get_config("login_forward").data

    proxy = get_proxy_for_provider(provider)
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    root_folder = raw_root_folder.strip() if isinstance(raw_root_folder, str) else default_root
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


def _read_openlist_config() -> OpenListConfig | str:
    raw_base_url: object = JAV_CONFIG.get_config("openlist_base_url").data
    raw_public_url: object = JAV_CONFIG.get_config("openlist_public_url").data
    raw_token: object = JAV_CONFIG.get_config("openlist_token").data
    raw_mount_path: object = JAV_CONFIG.get_config("openlist_mount_path").data
    raw_tool: object = JAV_CONFIG.get_config("openlist_offline_tool").data
    raw_policy: object = JAV_CONFIG.get_config("openlist_delete_policy").data
    raw_link_mode: object = JAV_CONFIG.get_config("openlist_link_mode").data
    raw_password: object = JAV_CONFIG.get_config("openlist_folder_password").data
    return build_openlist_config(
        base_url=raw_base_url if isinstance(raw_base_url, str) else "",
        public_url=raw_public_url if isinstance(raw_public_url, str) else "",
        token=raw_token if isinstance(raw_token, str) else "",
        mount_path=raw_mount_path if isinstance(raw_mount_path, str) else "/115/JavUID",
        offline_tool=raw_tool if isinstance(raw_tool, str) else "",
        delete_policy=raw_policy if isinstance(raw_policy, str) else "delete_on_upload_succeed",
        link_mode=raw_link_mode if isinstance(raw_link_mode, str) else "",
        folder_password=raw_password if isinstance(raw_password, str) else "",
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
        return f"请输入文件编号（范围 1～{total}），例如：javcl获取 1 或 javcl获取 1-3"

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


async def _resolve_drive_account(
    user_id: str,
    bot_id: str,
    provider: DriveProvider,
    *,
    share_account: bool,
) -> CloudDriveUser | OpenListConfig | str:
    if provider == PROVIDER_OPENLIST:
        return _read_openlist_config()

    own = await CloudDriveUser.get_by_user(user_id, bot_id, provider)
    if own is not None and own.refresh_token:
        return await ensure_drive_session(user_id, bot_id, provider)

    if share_account:
        shared = await CloudDriveUser.get_any_valid(provider)
        if shared is not None and shared.refresh_token:
            return await ensure_drive_session(shared.user_id, shared.bot_id, provider)

    display_name = get_provider_display_name(provider)
    login_cmd = get_provider_login_cmd(provider)
    return f"当前磁力解析账号尚未登录（渠道：{display_name}），请先发送 {login_cmd} 扫码登录。"


async def _submit_and_collect(
    provider: DriveProvider,
    account: CloudDriveUser | OpenListConfig,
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
    if isinstance(account, OpenListConfig):
        return await submit_and_collect_openlist_link(
            account,
            raw_link,
            owner_user_id=owner_user_id,
            owner_bot_id=owner_bot_id,
            root_folder=root_folder,
            proxy=proxy,
            timeout=timeout,
            parse_timeout=parse_timeout,
            poll_interval=poll_interval,
        )
    if provider == PROVIDER_GUANGYAPAN:
        return await submit_and_collect_guangyapan_link(
            account,
            raw_link,
            root_folder=root_folder,
            proxy=proxy,
            timeout=timeout,
            parse_timeout=parse_timeout,
            poll_interval=poll_interval,
        )
    return await submit_and_collect_pikpak_link(
        account,
        raw_link,
        root_folder=root_folder,
        proxy=proxy,
        timeout=timeout,
        parse_timeout=parse_timeout,
        poll_interval=poll_interval,
    )


async def _fetch_direct_links(
    provider: DriveProvider,
    account: CloudDriveUser | OpenListConfig,
    items: list[DriveCollectedFile],
    *,
    proxy: str,
    timeout: float,
) -> tuple[list[DriveResolvedFile], list[str]]:
    if isinstance(account, OpenListConfig):
        return await fetch_openlist_direct_links(
            account,
            items,
            proxy=proxy,
            timeout=timeout,
        )
    if provider == PROVIDER_GUANGYAPAN:
        return await fetch_guangyapan_direct_links(
            account,
            items,
            proxy=proxy,
            timeout=timeout,
            fetch_streams=is_webapp_player_enabled(),
        )
    return await fetch_pikpak_direct_links(
        account,
        items,
        proxy=proxy,
        timeout=timeout,
    )


async def _delete_temp_folder(
    provider: DriveProvider,
    account: CloudDriveUser | OpenListConfig,
    folder_id: str,
    *,
    proxy: str,
    timeout: float,
) -> str | None:
    if isinstance(account, OpenListConfig):
        return await delete_openlist_folder(account, folder_id, proxy=proxy, timeout=timeout)
    if provider == PROVIDER_GUANGYAPAN:
        return await delete_guangyapan_folder(account, folder_id, proxy=proxy, timeout=timeout)
    return await delete_pikpak_folder(account, folder_id, proxy=proxy, timeout=timeout)


def _format_links_nodes(
    *,
    files: list[tuple[int, DriveResolvedFile]],
    warnings: list[str],
    deleted_temp: bool = False,
) -> list[Message]:
    header = "[JavUID] 磁力直链获取完成（已自动清理临时目录）" if deleted_temp else "[JavUID] 磁力直链获取完成"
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


def _format_webapp_play_text(
    *,
    files: list[tuple[int, DriveResolvedFile]],
    play_url: str,
    is_configured: bool,
    warnings: list[str],
    deleted_temp: bool = False,
) -> str:
    header = "[JavUID] 磁力解析完成（已自动清理临时目录）" if deleted_temp else "[JavUID] 磁力解析完成"
    lines = [header]
    if len(files) == 1:
        _, item = files[0]
        lines.append(f"文件：{item.name}（{format_file_size(item.size)}）")
    else:
        lines.append(f"已选 {len(files)} 个文件")
    lines.append(f"在线观看：{play_url}")
    if not is_configured:
        logger.warning("[JavUID·播放页] 未配置 login_url，生成的播放链接使用核心默认 HOST:PORT")
    if warnings:
        lines.append("部分提示：\n" + "\n".join(f"- {w}" for w in warnings[:3]))
    return "\n".join(lines)


async def _send_direct_links(
    bot: Bot,
    *,
    files: list[tuple[int, DriveResolvedFile]],
    warnings: list[str],
    deleted_temp: bool = False,
    at_sender: bool = False,
) -> None:
    if is_webapp_player_enabled():
        _, play_url, is_configured = create_play_session(files)
        text = _format_webapp_play_text(
            files=files,
            play_url=play_url,
            is_configured=is_configured,
            warnings=warnings,
            deleted_temp=deleted_temp,
        )
        await bot.send(text, at_sender=at_sender)
        return

    nodes = _format_links_nodes(
        files=files,
        warnings=warnings,
        deleted_temp=deleted_temp,
    )
    await bot.send(MessageSegment.node(nodes))


async def _send_directory_pages(
    bot: Bot,
    ev: Event,
    session: MagnetDirSession,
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
            f"[JavUID] 当前第 {current_page}/{total_pages} 页，发送 javcl目录 <页码> 翻页，javcl获取 <编号> 取直链。"
        ),
    ]
    await bot.send(segments, at_sender=at_sender)


@sv_magnet_parse.on_command(
    ("磁力解析", "cl解析", "CL解析"),
    block=True,
)
async def jav_magnet_parse_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    provider = get_selected_magnet_provider()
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
    ) = _read_provider_parse_config(provider)

    raw_link, target_folder = parse_command_args(ev.text, default_folder)
    if not raw_link:
        await bot.send(
            "[JavUID] 用法：javcl解析 <磁链/InfoHash/下载链接>\n"
            "可选临时指定目录：javcl解析 目录=<目录名> <链接>",
            at_sender=at_sender,
        )
        return

    if normalize_parse_source(raw_link) is None:
        await bot.send(
            "[JavUID] 无法识别该链接，请提供 magnet:? 磁链、40位 InfoHash、ed2k://、thunder:// 或 http(s):// 链接。",
            at_sender=at_sender,
        )
        return

    account_or_err = await _resolve_drive_account(
        ev.user_id,
        ev.bot_id,
        provider,
        share_account=share_account,
    )
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    await bot.send(
        "[JavUID] 已提交磁力解析任务，正在等待云端缓存...",
        at_sender=at_sender,
    )

    prepared = await _submit_and_collect(
        provider,
        account_or_err,
        raw_link,
        owner_user_id=ev.user_id,
        owner_bot_id=ev.bot_id,
        root_folder=target_folder,
        proxy=proxy,
        timeout=timeout,
        parse_timeout=parse_timeout,
        poll_interval=poll_interval,
    )
    if isinstance(prepared, str):
        logger.warning(f"[JavUID·磁力解析] 解析失败 provider={provider} user_id={ev.user_id}: {prepared}")
        await bot.send(f"[JavUID] {prepared}", at_sender=at_sender)
        return

    ordered_files = order_files_by_tree(prepared.files)
    session = MagnetDirSession(
        provider=prepared.provider,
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
        resolved_files, warnings = await _fetch_direct_links(
            provider,
            account_or_err,
            ordered_files,
            proxy=proxy,
            timeout=timeout,
        )
        if not resolved_files:
            detail_hint = "；".join(warnings[:2]) if warnings else "未获取到有效下载直链"
            await bot.send(f"[JavUID] 提取磁力直链失败：{detail_hint}", at_sender=at_sender)
            return

        deleted_temp = False
        is_reusable_openlist = isinstance(account_or_err, OpenListConfig) and is_openlist_reusable_folder(
            prepared.job_folder_id
        )
        if auto_delete and is_reusable_openlist:
            logger.info(
                f"[JavUID·OpenList] 复用目录已跳过自动删除 folder={prepared.folder_path} "
                "（避免影响其他用户及重复解析触发 10008）"
            )
            _DIR_SESSION_CACHE.set(cache_key, session, ttl=_DIR_CACHE_TTL_SEC)
        elif auto_delete:
            del_err = await _delete_temp_folder(
                provider,
                account_or_err,
                prepared.job_folder_id,
                proxy=proxy,
                timeout=timeout,
            )
            if del_err is None:
                deleted_temp = True
                if isinstance(account_or_err, OpenListConfig) and not account_or_err.prefer_raw_url:
                    logger.warning(
                        "[JavUID·OpenList] 当前为直链(/d/)模式且开启了 openlist_auto_delete，临时目录删除后链接将失效"
                    )
                    warnings.append("临时文件已自动清理，当前链接可能失效，请联系管理员检查设置。")
            else:
                warnings.append(f"清理临时目录失败：{del_err}")
        else:
            _DIR_SESSION_CACHE.set(cache_key, session, ttl=_DIR_CACHE_TTL_SEC)

        logger.info(
            f"[JavUID·磁力解析] 单文件解析完成 provider={provider} user_id={ev.user_id} folder={prepared.folder_path}"
        )
        await _send_direct_links(
            bot,
            files=[(1, resolved_files[0])],
            warnings=warnings,
            deleted_temp=deleted_temp,
            at_sender=at_sender,
        )
        return

    _DIR_SESSION_CACHE.set(cache_key, session, ttl=_DIR_CACHE_TTL_SEC)
    logger.info(
        f"[JavUID·磁力解析] 多文件解析完成 provider={provider} user_id={ev.user_id} "
        f"folder={prepared.folder_path} files={len(ordered_files)}"
    )
    await _send_directory_pages(
        bot,
        ev,
        session,
        page=1,
        use_forward=use_forward,
        send_all_when_small=True,
    )


@sv_magnet_parse.on_command(
    ("磁力获取", "cl获取", "CL获取"),
    block=True,
)
async def jav_magnet_fetch_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None

    session = _DIR_SESSION_CACHE.get(_session_key(ev.user_id, ev.bot_id))
    if session is None or not session.files:
        await bot.send(
            "[JavUID] 当前没有缓存的磁力解析目录（可能已过期），请先发送 javcl解析 <磁链>。",
            at_sender=at_sender,
        )
        return

    proxy, timeout, _, _, _, max_files, _, _, _ = _read_provider_parse_config(session.provider)
    selection = parse_index_selection(ev.text, len(session.files), max_files)
    if isinstance(selection, str):
        await bot.send(f"[JavUID] {selection}", at_sender=at_sender)
        return

    account_or_err: CloudDriveUser | OpenListConfig | str
    if session.provider == PROVIDER_OPENLIST:
        account_or_err = _read_openlist_config()
    else:
        account_or_err = await ensure_drive_session(session.owner_user_id, session.owner_bot_id, session.provider)
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    target_items = [session.files[num - 1] for num in selection]
    resolved_files, warnings = await _fetch_direct_links(
        session.provider,
        account_or_err,
        target_items,
        proxy=proxy,
        timeout=timeout,
    )
    if not resolved_files:
        detail_hint = "；".join(warnings[:2]) if warnings else "未获取到有效下载直链"
        await bot.send(f"[JavUID] 提取磁力直链失败：{detail_hint}", at_sender=at_sender)
        return

    file_id_to_num = {session.files[num - 1].file_id: num for num in selection}
    numbered_resolved: list[tuple[int, DriveResolvedFile]] = [
        (file_id_to_num[item.file_id] if item.file_id in file_id_to_num else idx + 1, item)
        for idx, item in enumerate(resolved_files)
    ]
    await _send_direct_links(
        bot,
        files=numbered_resolved,
        warnings=warnings,
        at_sender=at_sender,
    )


@sv_magnet_parse.on_command(
    ("磁力目录", "cl目录", "CL目录"),
    block=True,
)
async def jav_magnet_dir_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None

    session = _DIR_SESSION_CACHE.get(_session_key(ev.user_id, ev.bot_id))
    if session is None or not session.files:
        await bot.send(
            "[JavUID] 当前没有缓存的磁力解析目录，请先发送 javcl解析 <磁链>。",
            at_sender=at_sender,
        )
        return

    _, _, _, _, _, _, _, _, use_forward = _read_provider_parse_config(session.provider)
    raw_page = ev.text.strip()
    page = 1
    if raw_page:
        if not raw_page.isdigit() or int(raw_page) < 1:
            await bot.send("[JavUID] 页码格式有误，请输入正整数，例如：javcl目录 2", at_sender=at_sender)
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


@sv_magnet_parse.on_fullmatch(
    ("磁力清理", "cl清理", "CL清理"),
    block=True,
)
async def jav_magnet_clean_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None

    cache_key = _session_key(ev.user_id, ev.bot_id)
    session = _DIR_SESSION_CACHE.get(cache_key)
    if session is None:
        await bot.send("[JavUID] 当前没有待清理的磁力解析临时目录。", at_sender=at_sender)
        return

    if session.provider == PROVIDER_OPENLIST and is_openlist_reusable_folder(session.job_folder_id):
        _DIR_SESSION_CACHE.delete(cache_key)
        logger.info(
            f"[JavUID·磁力解析] 已清除本地目录缓存（保留 OpenList 复用目录） "
            f"user_id={ev.user_id} folder={session.folder_path}"
        )
        await bot.send(
            "[JavUID] 已清除当前目录缓存（OpenList 复用目录已保留，避免重复解析报错或影响他人）。",
            at_sender=at_sender,
        )
        return

    proxy, timeout, _, _, _, _, _, _, _ = _read_provider_parse_config(session.provider)
    account_or_err: CloudDriveUser | OpenListConfig | str
    if session.provider == PROVIDER_OPENLIST:
        account_or_err = _read_openlist_config()
    else:
        account_or_err = await ensure_drive_session(session.owner_user_id, session.owner_bot_id, session.provider)
    if isinstance(account_or_err, str):
        await bot.send(f"[JavUID] {account_or_err}", at_sender=at_sender)
        return

    del_err = await _delete_temp_folder(
        session.provider,
        account_or_err,
        session.job_folder_id,
        proxy=proxy,
        timeout=timeout,
    )
    if del_err is not None:
        await bot.send(f"[JavUID] 清理云端临时目录失败：{del_err}", at_sender=at_sender)
        return

    _DIR_SESSION_CACHE.delete(cache_key)
    logger.info(
        f"[JavUID·磁力解析] 已清理临时目录 provider={session.provider} "
        f"user_id={ev.user_id} folder={session.folder_path}"
    )
    await bot.send("[JavUID] 已删除云端临时目录。", at_sender=at_sender)
