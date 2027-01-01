"""JavUID 帮助命令与 GsCore 帮助一览注册。"""

from __future__ import annotations

from gsuid_core.sv import SV, get_plugin_available_prefix
from gsuid_core.bot import Bot
from gsuid_core.models import Event
from gsuid_core.help.utils import register_help

from .get_help import get_help, load_plugin_icon

sv_jav_help = SV("Jav帮助", pm=6, area="ALL")


@sv_jav_help.on_fullmatch(("帮助", "help"), block=True)
async def send_jav_help(bot: Bot, ev: Event) -> None:
    """发送 JavUID 帮助图。"""
    at_sender = ev.group_id is not None
    await bot.send(await get_help(ev.user_pm), at_sender=at_sender)


register_help(
    "JavUID",
    f"{get_plugin_available_prefix('JavUID')}帮助",
    load_plugin_icon(),
)
