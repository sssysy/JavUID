from __future__ import annotations

from datetime import datetime

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from . import login_router
from .drive_service import (
    ensure_drive_session,
    evict_drive_qr_login,
    start_drive_qr_login,
    build_drive_status_reply,
)
from .login_service import evict_user_login, start_webapp_login
from ..jav_config.jav_config import (
    PROVIDER_PIKPAK,
    PROVIDER_GUANGYAPAN,
    DriveProvider,
    get_provider_display_name,
)
from ..utils.database.models import JavDBUser, CloudDriveUser

# 纯副作用引用：确保加载 jav_login 时向共享 FastAPI app 注册 WebApp 路由
_ = login_router

sv_jav_login = SV("Jav登录", pm=6, area="ALL")
sv_pikpak_login = SV("JavPikPak登录", pm=6, area="ALL")
sv_guangyapan_login = SV("Jav光鸭登录", pm=6, area="ALL")


async def _handle_drive_refresh(bot: Bot, ev: Event, provider: DriveProvider) -> None:
    at_sender = ev.group_id is not None
    display_name = get_provider_display_name(provider)
    default_account = "光鸭用户" if provider == PROVIDER_GUANGYAPAN else "PikPak用户"
    result = await ensure_drive_session(ev.user_id, ev.bot_id, provider, force_refresh=True)
    if isinstance(result, str):
        await bot.send(f"[JavUID] {result}", at_sender=at_sender)
        return
    expires = (
        datetime.fromtimestamp(result.expires_at).strftime("%Y-%m-%d %H:%M:%S") if result.expires_at > 0 else "未知"
    )
    await bot.send(
        f"[JavUID] {display_name} 令牌续期成功！\n账号：{result.account or default_account}\n新有效期至：{expires}",
        at_sender=at_sender,
    )


async def _handle_drive_logout(bot: Bot, ev: Event, provider: DriveProvider) -> None:
    at_sender = ev.group_id is not None
    display_name = get_provider_display_name(provider)
    evict_drive_qr_login(ev.user_id, ev.bot_id, provider)
    deleted = await CloudDriveUser.delete_by_user(ev.user_id, ev.bot_id, provider)
    if deleted <= 0:
        await bot.send(f"[JavUID] 当前没有已保存的 {display_name} 登录态。", at_sender=at_sender)
        return
    logger.info(f"[JavUID·{display_name}] 已清除用户登录态 user_id={ev.user_id}")
    await bot.send(f"[JavUID] 已退出 {display_name} 登录并清除本地保存的令牌。", at_sender=at_sender)


@sv_jav_login.on_command(("登录", "登陆", "login"), block=True)
async def jav_login_cmd(bot: Bot, ev: Event) -> None:
    await start_webapp_login(bot, ev)


@sv_jav_login.on_fullmatch(("登录状态", "账号状态", "查看登录"), block=True)
async def jav_login_status_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    record = await JavDBUser.get_by_user(ev.user_id, ev.bot_id)
    if record is None or not record.cookie:
        await bot.send("[JavUID] 您尚未登录 JavDB，发送 jav登录 获取网页登录链接。", at_sender=at_sender)
        return

    status_label = "有效" if record.status == "valid" else "已失效（请重新 jav登录）"
    updated = (
        datetime.fromtimestamp(record.updated_at).strftime("%Y-%m-%d %H:%M:%S") if record.updated_at > 0 else "未知"
    )
    await bot.send(
        f"[JavUID] JavDB 登录状态\n账号：{record.account or 'JavDB用户'}\n状态：{status_label}\n更新时间：{updated}",
        at_sender=at_sender,
    )


@sv_jav_login.on_fullmatch(("退出登录", "退出登陆", "登出", "logout"), block=True)
async def jav_logout_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    evict_user_login(ev.user_id, ev.bot_id)
    deleted = await JavDBUser.delete_by_user(ev.user_id, ev.bot_id)
    if deleted <= 0:
        await bot.send("[JavUID] 当前没有已保存的 JavDB 登录态。", at_sender=at_sender)
        return
    logger.info(f"[JavUID·登出] 已清除用户 JavDB 登录态 user_id={ev.user_id}")
    await bot.send("[JavUID] 已退出 JavDB 登录并清除本地保存的会话 Cookie。", at_sender=at_sender)


@sv_pikpak_login.on_command(
    ("pikpak登录", "pikpak登陆", "PikPak登录", "PikPak登陆", "pp登录", "pp登陆", "PP登录", "PP登陆"),
    block=True,
)
async def jav_pikpak_login_cmd(bot: Bot, ev: Event) -> None:
    await start_drive_qr_login(bot, ev, PROVIDER_PIKPAK)


@sv_pikpak_login.on_fullmatch(
    ("pikpak状态", "PikPak状态", "pp状态", "PP状态", "pikpak登录状态", "pp登录状态"),
    block=True,
)
async def jav_pikpak_status_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    reply = await build_drive_status_reply(ev.user_id, ev.bot_id, PROVIDER_PIKPAK)
    await bot.send(reply, at_sender=at_sender)


@sv_pikpak_login.on_fullmatch(
    ("pikpak刷新", "PikPak刷新", "pp刷新", "PP刷新"),
    block=True,
)
async def jav_pikpak_refresh_cmd(bot: Bot, ev: Event) -> None:
    await _handle_drive_refresh(bot, ev, PROVIDER_PIKPAK)


@sv_pikpak_login.on_fullmatch(
    ("pikpak登出", "PikPak登出", "pikpak退出登录", "pp登出", "PP登出", "pp退出登录"),
    block=True,
)
async def jav_pikpak_logout_cmd(bot: Bot, ev: Event) -> None:
    await _handle_drive_logout(bot, ev, PROVIDER_PIKPAK)


@sv_guangyapan_login.on_command(
    ("gy登录", "gy登陆", "GY登录", "GY登陆", "光鸭登录", "光鸭登陆", "光鸭云盘登录", "光鸭云盘登陆"),
    block=True,
)
async def jav_guangyapan_login_cmd(bot: Bot, ev: Event) -> None:
    await start_drive_qr_login(bot, ev, PROVIDER_GUANGYAPAN)


@sv_guangyapan_login.on_fullmatch(
    ("gy状态", "GY状态", "gy登录状态", "光鸭状态", "光鸭登录状态", "光鸭云盘状态"),
    block=True,
)
async def jav_guangyapan_status_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    reply = await build_drive_status_reply(ev.user_id, ev.bot_id, PROVIDER_GUANGYAPAN)
    await bot.send(reply, at_sender=at_sender)


@sv_guangyapan_login.on_fullmatch(
    ("gy刷新", "GY刷新", "光鸭刷新", "光鸭云盘刷新"),
    block=True,
)
async def jav_guangyapan_refresh_cmd(bot: Bot, ev: Event) -> None:
    await _handle_drive_refresh(bot, ev, PROVIDER_GUANGYAPAN)


@sv_guangyapan_login.on_fullmatch(
    ("gy登出", "GY登出", "gy退出登录", "光鸭登出", "光鸭退出登录", "光鸭云盘登出"),
    block=True,
)
async def jav_guangyapan_logout_cmd(bot: Bot, ev: Event) -> None:
    await _handle_drive_logout(bot, ev, PROVIDER_GUANGYAPAN)
