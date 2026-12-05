from typing import Dict

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
)

CONFIG_DEFAULT: Dict[str, GSC] = {
    "proxy": GsStrConfig(
        title="代理地址",
        desc="访问 whos.tv / JavDB / PikPak 及拉取图片使用的代理（如 http://127.0.0.1:7890 或 socks5://...；"
        "whos.tv 搜图需配合干净家宽/住宅代理），留空表示直连",
        data="",
    ),
    "whos_fingerprint": GsStrConfig(
        title="whos.tv TLS 指纹",
        desc="访问 whos.tv 时 curl_cffi 模拟的浏览器 TLS 指纹（需自备干净家宽/住宅代理，若仍被拦截可尝试切换指纹）",
        data="chrome136",
        options=[
            "chrome136",
            "chrome131",
            "chrome124",
            "chrome120",
            "safari17_0",
            "firefox133",
            "chrome116",
            "chrome110",
        ],
    ),
    "max_results": GsIntConfig(
        title="最大结果条数",
        desc="单次搜图或候选列表最多展示的影片数量",
        data=3,
        max_value=10,
    ),
    "max_magnets": GsIntConfig(
        title="最大磁力条数",
        desc="单次 jav搜索 最多展示的磁力/ED2K 链接条数",
        data=5,
        max_value=20,
    ),
    "share_javdb_cookie": GsBoolConfig(
        title="共用有效 JavDB Cookie",
        desc="发起查询的用户本人未登录时，是否回退共用数据库中已保存的有效 Cookie",
        data=True,
    ),
    "timeout": GsIntConfig(
        title="请求超时（秒）",
        desc="上传图片与访问外部站点的超时时间",
        data=30,
        max_value=120,
    ),
    "javdb_base_url": GsStrConfig(
        title="JavDB 站点地址",
        desc="JavDB 基础域名（默认 https://javdb.com，可改为可用镜像站）",
        data="https://javdb.com",
    ),
    "login_url": GsStrConfig(
        title="WebApp 登录地址",
        desc="对外访问的 HTTPS/HTTP 反代域名（如 https://bot.example.com），留空则使用核心 HOST:PORT",
        data="",
    ),
    "login_qr": GsBoolConfig(
        title="二维码登录",
        desc="开启后以二维码图片发送登录链接，关闭则发送文本链接",
        data=False,
    ),
    "login_forward": GsBoolConfig(
        title="群聊合并转发登录链接",
        desc="开启后在群聊中通过合并转发节点发送登录链接或二维码",
        data=False,
    ),
    "login_ttl": GsIntConfig(
        title="登录链接有效期（秒）",
        desc="单次网页登录会话超时时间（默认 180 秒）",
        data=180,
        max_value=600,
    ),
    "pikpak_root_folder": GsStrConfig(
        title="PikPak 解析根目录",
        desc="离线解析保存的网盘目录路径（支持多级如 My Pack/JavUID，留空则存到默认目录）",
        data="JavUID",
    ),
    "pikpak_parse_timeout": GsIntConfig(
        title="PikPak 解析超时（秒）",
        desc="等待 PikPak 云端完成离线缓存的最长时间（默认 120 秒）",
        data=120,
        max_value=600,
    ),
    "pikpak_poll_interval": GsIntConfig(
        title="PikPak 轮询间隔（秒）",
        desc="等待离线完成时查询任务与目录状态的间隔（默认 3 秒）",
        data=3,
        max_value=30,
    ),
    "pikpak_max_files": GsIntConfig(
        title="PikPak 单次最多提取直链数",
        desc="单次 javpp获取 批量提取直链的上限（默认 5，避免高频触发限流）",
        data=5,
        max_value=20,
    ),
    "pikpak_auto_delete": GsBoolConfig(
        title="PikPak 单文件解析后删除临时目录",
        desc="仅对单文件直出模式生效；多文件目录树模式请保留以便按编号提取，用完可执行 javpp清理",
        data=False,
    ),
    "share_pikpak_account": GsBoolConfig(
        title="共用有效 PikPak 账号",
        desc="发起解析的用户本人未登录 PikPak 时，是否回退共用数据库中已保存的有效 PikPak 账号",
        data=False,
    ),
    "pikpak_webapp_player": GsBoolConfig(
        title="通过 WebApp 地址在线观看磁力",
        desc="开启后启用内置在线播放页（复用 login_url 地址），解析结果仅发送播放页链接；"
        "关闭时直接发送 PikPak 原始直链",
        data=False,
    ),
}
