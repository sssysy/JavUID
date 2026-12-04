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
        desc="访问 whos.tv / JavDB / PikPak 及拉取图片使用的代理（如 http://127.0.0.1:7890），留空表示直连",
        data="",
    ),
    "cf_bypass": GsBoolConfig(
        title="使用 Playwright 尝试绕过 Cloudflare",
        desc="访问 whos.tv 遇到 Cloudflare 质询时，改由 Playwright 真实浏览器通过验证后再请求；"
        "需已安装 chromium（首次可执行 playwright install chromium）",
        data=False,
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
}
