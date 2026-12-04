from __future__ import annotations

from datetime import datetime

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event

from . import login_router
from .login_service import evict_user_login, start_webapp_login
from ..utils.database.models import JavDBUser

# 纯副作用引用：确保加载 jav_login 时向共享 FastAPI app 注册 WebApp 路由
_ = login_router

sv_jav_login = SV("Jav登录", pm=6, area="ALL")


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
