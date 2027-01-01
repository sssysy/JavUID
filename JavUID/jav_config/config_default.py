from typing import Dict

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsDivider,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsListStrConfig,
)

CONFIG_DEFAULT: Dict[str, GSC] = {
    "divider_network": GsDivider(
        title="网络与代理",
        desc="代理地址、分服务代理策略与网络超时配置",
        data="网络与代理",
    ),
    "proxy": GsStrConfig(
        title="代理地址",
        desc="访问勾选服务及拉取图片使用的代理（如 http://127.0.0.1:7890 或 socks5://...；"
        "whos.tv 搜图需配合干净家宽/住宅代理，avscan.cc 默认直连），留空表示全部直连",
        data="",
    ),
    "proxy_targets": GsListStrConfig(
        title="启用代理的服务",
        desc="勾选需要通过上方代理地址访问的服务，未勾选的服务将直连（国内网盘/内网服务建议保持直连）",
        data=["whos.tv", "JavDB", "PikPak"],
        options=["avscan.cc", "whos.tv", "JavDB", "PikPak", "光鸭云盘", "OpenList"],
    ),
    "timeout": GsIntConfig(
        title="请求超时（秒）",
        desc="上传图片与访问外部站点的超时时间",
        data=30,
        max_value=120,
    ),
    "whos_fingerprint": GsStrConfig(
        title="whos.tv TLS 指纹",
        desc="仅在搜图引擎选择 whos.tv 时生效：curl_cffi 模拟的浏览器 TLS 指纹"
        "（需自备干净家宽/住宅代理，若仍被拦截可尝试切换指纹）",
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
    "divider_search": GsDivider(
        title="搜图与搜车",
        desc="以图搜番与 JavDB 番号检索配置",
        data="搜图与搜车",
    ),
    "image_search_provider": GsStrConfig(
        title="搜图引擎",
        desc="选择以图搜番使用的接口（avscan.cc 默认直连免住宅代理；whos.tv 需配合干净家宽/住宅代理）",
        data="avscan.cc",
        options=["avscan.cc", "whos.tv"],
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
    "javdb_base_url": GsStrConfig(
        title="JavDB 站点地址",
        desc="JavDB 基础域名（默认 https://javdb.com，可改为可用镜像站）",
        data="https://javdb.com",
    ),
    "divider_webapp": GsDivider(
        title="WebApp 登录与在线播放",
        desc="WebApp 反代地址、登录页及磁力在线播放页配置",
        data="WebApp 登录与在线播放",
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
    "pikpak_webapp_player": GsBoolConfig(
        title="通过 WebApp 地址在线观看磁力",
        desc="开启后启用内置在线播放页（复用 login_url 地址），解析结果仅发送播放页链接；"
        "关闭时直接发送网盘原始直链",
        data=False,
    ),
    "divider_magnet": GsDivider(
        title="磁力解析",
        desc="选择默认使用的磁力解析网盘渠道",
        data="磁力解析",
    ),
    "magnet_provider": GsStrConfig(
        title="磁力解析渠道",
        desc="选择执行磁力解析时使用的网盘账号渠道"
        "（PikPak 使用 javpp登录，光鸭云盘使用 javgy登录，OpenList 在下方配置地址与令牌即可免登录接入）",
        data="PikPak",
        options=["PikPak", "光鸭云盘", "OpenList"],
    ),
    "divider_pikpak": GsDivider(
        title="PikPak 配置",
        desc="PikPak 磁力离线解析相关参数",
        data="PikPak 配置",
    ),
    "pikpak_root_folder": GsStrConfig(
        title="PikPak 解析根目录",
        desc="离线解析保存的 PikPak 目录路径（支持多级如 My Pack/JavUID，留空则存到默认目录）",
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
        desc="单次 javcl获取 批量提取直链的上限（默认 5，避免高频触发限流）",
        data=5,
        max_value=20,
    ),
    "pikpak_auto_delete": GsBoolConfig(
        title="PikPak 单文件解析后删除临时目录",
        desc="仅对单文件直出模式生效；多文件目录树模式请保留以便按编号提取，用完可执行 javcl清理",
        data=False,
    ),
    "share_pikpak_account": GsBoolConfig(
        title="共用有效 PikPak 账号",
        desc="发起解析的用户本人未登录 PikPak 时，是否回退共用数据库中已保存的有效 PikPak 账号",
        data=False,
    ),
    "divider_guangyapan": GsDivider(
        title="光鸭云盘配置",
        desc="光鸭云盘磁力离线解析相关参数",
        data="光鸭云盘配置",
    ),
    "guangyapan_client_id": GsStrConfig(
        title="光鸭云盘 Client ID",
        desc="光鸭云盘接口使用的客户端 ID（默认使用桌面端公共 ID：atcFkeidp8ndm9yC）",
        data="atcFkeidp8ndm9yC",
    ),
    "guangyapan_root_folder": GsStrConfig(
        title="光鸭云盘解析根目录",
        desc="离线解析保存的光鸭云盘目录路径（支持多级如 JavUID/Cache，留空则存到根目录）",
        data="JavUID",
    ),
    "guangyapan_parse_timeout": GsIntConfig(
        title="光鸭云盘解析超时（秒）",
        desc="等待光鸭云盘完成离线缓存的最长时间（默认 120 秒）",
        data=120,
        max_value=600,
    ),
    "guangyapan_poll_interval": GsIntConfig(
        title="光鸭云盘轮询间隔（秒）",
        desc="等待离线完成时查询任务与目录状态的间隔（默认 3 秒）",
        data=3,
        max_value=30,
    ),
    "guangyapan_max_files": GsIntConfig(
        title="光鸭云盘单次最多提取直链数",
        desc="单次 javcl获取 批量提取直链的上限（默认 5，避免高频触发限流）",
        data=5,
        max_value=20,
    ),
    "guangyapan_auto_delete": GsBoolConfig(
        title="光鸭云盘单文件解析后删除临时目录",
        desc="仅对单文件直出模式生效；多文件目录树模式请保留以便按编号提取，用完可执行 javcl清理",
        data=False,
    ),
    "share_guangyapan_account": GsBoolConfig(
        title="共用有效光鸭云盘账号",
        desc="发起解析的用户本人未登录光鸭云盘时，是否回退共用数据库中已保存的有效光鸭云盘账号",
        data=False,
    ),
    "divider_openlist": GsDivider(
        title="OpenList 配置",
        desc="通过 OpenList / AList v3 API 接入 115 等网盘的离线解析参数（无需插件内登录）",
        data="OpenList 配置",
    ),
    "openlist_base_url": GsStrConfig(
        title="OpenList 后端服务地址",
        desc="插件后端调用 OpenList / AList API 的地址（可用内网地址如 http://127.0.0.1:5244，末尾不要带路径）",
        data="",
    ),
    "openlist_public_url": GsStrConfig(
        title="OpenList 公网访问地址",
        desc="生成 /d/ 直链及供 WebApp 在线播放页访问的公网地址（如 https://pan.example.com，末尾不要带路径）；"
        "留空则复用 OpenList 后端服务地址",
        data="",
    ),
    "openlist_token": GsStrConfig(
        title="OpenList API 令牌",
        desc="在 OpenList 管理后台「设置 -> 其他 -> 令牌」获取的 Token（对应账号需具备创建离线下载任务权限）",
        data="",
    ),
    "openlist_mount_path": GsStrConfig(
        title="OpenList 解析根目录",
        desc="挂载路径及解析子目录（如 /115/JavUID 或 /115，支持多级路径；"
        "留空默认使用 /，每次解析会在此目录下创建临时 job 目录）",
        data="/115/JavUID",
    ),
    "openlist_offline_tool": GsStrConfig(
        title="OpenList 离线下载工具",
        desc="提交离线任务时使用的 tool 名称（如 115 Open、115 Cloud、PikPak、aria2、qBittorrent、SimpleHttp）；"
        "留空将尝试按挂载路径自动匹配服务器可用工具",
        data="",
    ),
    "openlist_delete_policy": GsStrConfig(
        title="OpenList 离线任务删除策略",
        desc="传递给 OpenList add_offline_download 的 delete_policy 参数",
        data="delete_on_upload_succeed",
        options=["delete_on_upload_succeed", "delete_never", "delete_always"],
    ),
    "openlist_link_mode": GsStrConfig(
        title="OpenList 直链模式",
        desc="OpenList直链(/d/)：返回服务端代理/302 链接，推荐用于 115 等校验 UA 的网盘；"
        "上游原始直链(raw_url)：直接返回网盘原始链接（注意 115 原始直链可能因 UA/IP 校验返回 403）",
        data="OpenList直链(/d/)",
        options=["OpenList直链(/d/)", "上游原始直链(raw_url)"],
    ),
    "openlist_folder_password": GsStrConfig(
        title="OpenList 目录访问密码",
        desc="若挂载目录在 OpenList 中设置了访问密码请在此填写，无密码请留空",
        data="",
    ),
    "openlist_parse_timeout": GsIntConfig(
        title="OpenList 解析超时（秒）",
        desc="等待 OpenList 离线下载完成并出现目标文件的最长时间（默认 120 秒）",
        data=120,
        max_value=600,
    ),
    "openlist_poll_interval": GsIntConfig(
        title="OpenList 轮询间隔（秒）",
        desc="等待离线完成时查询任务与目录状态的间隔（默认 3 秒）",
        data=3,
        max_value=30,
    ),
    "openlist_max_files": GsIntConfig(
        title="OpenList 单次最多提取直链数",
        desc="单次 javcl获取 批量提取直链的上限（默认 5，避免高频触发限流）",
        data=5,
        max_value=20,
    ),
    "openlist_auto_delete": GsBoolConfig(
        title="OpenList 单文件解析后删除临时目录",
        desc="当前 OpenList 已启用按链接哈希目录复用，复用目录会自动跳过删除以免影响他人或触发 10008",
        data=False,
    ),
}
