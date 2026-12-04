from __future__ import annotations

from datetime import datetime

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from . import login_router
from .login_service import evict_user_login, start_webapp_login
from .pikpak_service import (
    ensure_pikpak_session,
    evict_pikpak_qr_login,
    start_pikpak_qr_login,
    build_pikpak_status_reply,
)
from ..utils.database.models import JavDBUser, PikPakUser

# 纯副作用引用：确保加载 jav_login 时向共享 FastAPI app 注册 WebApp 路由
_ = login_router

sv_jav_login = SV("Jav登录", pm=6, area="ALL")
sv_pikpak_login = SV("JavPikPak登录", pm=6, area="ALL")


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
    await start_pikpak_qr_login(bot, ev)


@sv_pikpak_login.on_fullmatch(
    ("pikpak状态", "PikPak状态", "pp状态", "PP状态", "pikpak登录状态", "pp登录状态"),
    block=True,
)
async def jav_pikpak_status_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    reply = await build_pikpak_status_reply(ev.user_id, ev.bot_id)
    await bot.send(reply, at_sender=at_sender)


@sv_pikpak_login.on_fullmatch(
    ("pikpak刷新", "PikPak刷新", "pp刷新", "PP刷新"),
    block=True,
)
async def jav_pikpak_refresh_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    result = await ensure_pikpak_session(ev.user_id, ev.bot_id, force_refresh=True)
    if isinstance(result, str):
        await bot.send(f"[JavUID] {result}", at_sender=at_sender)
        return
    expires = (
        datetime.fromtimestamp(result.expires_at).strftime("%Y-%m-%d %H:%M:%S") if result.expires_at > 0 else "未知"
    )
    await bot.send(
        f"[JavUID] PikPak 令牌续期成功！\n账号：{result.account or 'PikPak用户'}\n新有效期至：{expires}",
        at_sender=at_sender,
    )


@sv_pikpak_login.on_fullmatch(
    ("pikpak登出", "PikPak登出", "pikpak退出登录", "pp登出", "PP登出", "pp退出登录"),
    block=True,
)
async def jav_pikpak_logout_cmd(bot: Bot, ev: Event) -> None:
    at_sender = ev.group_id is not None
    evict_pikpak_qr_login(ev.user_id, ev.bot_id)
    deleted = await PikPakUser.delete_by_user(ev.user_id, ev.bot_id)
    if deleted <= 0:
        await bot.send("[JavUID] 当前没有已保存的 PikPak 登录态。", at_sender=at_sender)
        return
    logger.info(f"[JavUID·PikPak] 已清除用户 PikPak 登录态 user_id={ev.user_id}")
    await bot.send("[JavUID] 已退出 PikPak 登录并清除本地保存的令牌。", at_sender=at_sender)
