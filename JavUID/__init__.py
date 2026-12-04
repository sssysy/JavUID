"""init"""

from gsuid_core.sv import Plugins

Plugins(
    name="JavUID",
    force_prefix=["jav", "JAV", "Jav"],
    allow_empty_prefix=False,
    alias=["jav"],
)
