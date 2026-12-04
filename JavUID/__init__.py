"""init"""

from gsuid_core.sv import Plugins
from gsuid_core.server import on_core_shutdown

Plugins(
    name="JavUID",
    force_prefix=["jav", "JAV", "Jav"],
    allow_empty_prefix=False,
    alias=["jav"],
)


@on_core_shutdown
async def _close_jav_browser() -> None:
    from .utils.browser_fetch import close_browser

    await close_browser()
