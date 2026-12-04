from __future__ import annotations

import asyncio
import secrets
from typing import Literal
from dataclasses import field, dataclass

from gsuid_core.bot import Bot
from gsuid_core.config import core_config
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64

from .javdb_auth import JavDBSessionDraft, normalize_base_url
from .login_cache import TimedLoginCache
from ..jav_config.jav_config import JAV_CONFIG
from ..utils.resource.RESOURCE_PATH import QR_PATH

LOGIN_POLL_INTERVAL = 1.0
MAX_FAIL_ATTEMPTS = 5
CAPTCHA_COOLDOWN_SEC = 1.5
_MAX_CACHE_TTL_SEC = 600.0

LOGIN_CACHE: TimedLoginCache[JavLoginState] = TimedLoginCache(
    timeout=_MAX_CACHE_TTL_SEC,
    maxsize=64,
)


@dataclass
class JavLoginState:
    """单次 WebApp 登录会话状态（仅存内存，受有界 TTL 缓存管理）。"""

    user_id: str
    bot_id: str
    bot_self_id: str
    group_id: str | None
    base_url: str
    draft: JavDBSessionDraft | None = None
    phase: Literal["init", "done", "failed"] = "init"
    account: str = ""
    error_msg: str = ""
    last_captcha_ts: float = 0.0
    fail_count: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def read_login_config() -> tuple[str, str, float, int]:
    """读取代理、JavDB 基础地址、请求超时与登录会话 TTL。"""
    raw_proxy: object = JAV_CONFIG.get_config("proxy").data
    raw_base: object = JAV_CONFIG.get_config("javdb_base_url").data
    raw_timeout: object = JAV_CONFIG.get_config("timeout").data
    raw_ttl: object = JAV_CONFIG.get_config("login_ttl").data

    proxy = raw_proxy.strip() if isinstance(raw_proxy, str) else ""
    base_url = normalize_base_url(raw_base if isinstance(raw_base, str) else "")
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    ttl = raw_ttl if isinstance(raw_ttl, int) and 30 <= raw_ttl <= 600 else 180
    return proxy, base_url, timeout, ttl


def get_webapp_base_url() -> tuple[str, bool]:
    """获取 WebApp 登录基地址；严禁外联探测宿主机公网 IP。"""
    raw_url: object = JAV_CONFIG.get_config("login_url").data
    if isinstance(raw_url, str) and raw_url.strip():
        url = raw_url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        return url, True

    raw_host: object = core_config.get_config("HOST")
    raw_port: object = core_config.get_config("PORT")
    host = raw_host.strip() if isinstance(raw_host, str) else ""
    if host in ("0.0.0.0", "0.0.0.0:", "::", ""):
        host = "127.0.0.1"
    port = str(raw_port) if isinstance(raw_port, (int, str)) and str(raw_port) else "8765"
    return f"http://{host}:{port}", False


def evict_user_login(user_id: str, bot_id: str) -> int:
    """撤销同一用户未完成的旧登录会话，保证新下发的链接唯一有效。"""
    return LOGIN_CACHE.delete_where(
        lambda state: state.user_id == user_id and state.bot_id == bot_id,
    )


async def _send_login_link(
    bot: Bot,
    ev: Event,
    login_page_url: str,
    ttl_sec: int,
    is_configured: bool,
) -> None:
    at_sender = ev.group_id is not None
    raw_qr: object = JAV_CONFIG.get_config("login_qr").data
    raw_forward: object = JAV_CONFIG.get_config("login_forward").data
    use_qr = isinstance(raw_qr, bool) and raw_qr
    use_forward = isinstance(raw_forward, bool) and raw_forward and ev.group_id is not None

    ttl_min = max(1, round(ttl_sec / 60))
    extra_tip = "" if is_configured else "\n（当前未配置 login_url，外网访问请在控制台配置反代域名）"

    if use_qr:
        qr_file = QR_PATH / f"jav_login_{ev.user_id}_{secrets.token_hex(4)}.gif"
        try:
            qr_bytes = await get_qrcode_base64(login_page_url, qr_file, ev.bot_id)
            segments: list[Message] = [
                MessageSegment.text(
                    f"[JavUID] 您的 ID 为【{ev.user_id}】\n"
                    f"请扫描二维码打开网页完成 JavDB 登录（{ttl_min} 分钟内有效，请勿使用他人链接）。{extra_tip}"
                ),
                MessageSegment.image(qr_bytes),
            ]
            if use_forward:
                await bot.send(MessageSegment.node(segments))
            else:
                await bot.send(segments, at_sender=at_sender)
        finally:
            if qr_file.exists():
                qr_file.unlink()
        return

    lines = [
        f"[JavUID] 您的 ID 为【{ev.user_id}】",
        "请打开下方链接完成 JavDB 登录：",
        login_page_url,
        f"{ttl_min} 分钟内有效，请勿使用他人链接！{extra_tip}",
    ]
    if use_forward:
        await bot.send(MessageSegment.node(lines))
    else:
        await bot.send("\n".join(lines), at_sender=at_sender)


async def start_webapp_login(bot: Bot, ev: Event) -> None:
    """由 jav登录 触发：签发一次性 WebApp 登录链接并等待登录结果。"""
    at_sender = ev.group_id is not None
    evict_user_login(ev.user_id, ev.bot_id)

    _, javdb_base_url, _, ttl_sec = read_login_config()
    auth_token = secrets.token_urlsafe(16)
    state = JavLoginState(
        user_id=ev.user_id,
        bot_id=ev.bot_id,
        bot_self_id=ev.bot_self_id,
        group_id=ev.group_id,
        base_url=javdb_base_url,
    )
    LOGIN_CACHE.set(auth_token, state, ttl=float(ttl_sec))

    webapp_url, is_configured = get_webapp_base_url()
    login_page_url = f"{webapp_url}/javuid/i/{auth_token}"
    logger.info(f"[JavUID·登录] 创建 WebApp 登录会话 user_id={ev.user_id} group={bool(ev.group_id)}")

    await _send_login_link(bot, ev, login_page_url, ttl_sec, is_configured)

    try:
        async with asyncio.timeout(ttl_sec):
            while True:
                current = LOGIN_CACHE.get(auth_token)
                if current is None:
                    return
                if current.phase == "done":
                    LOGIN_CACHE.delete(auth_token)
                    await bot.send(
                        f"[JavUID] JavDB 登录成功！已保存账号【{current.account}】的登录态。",
                        at_sender=at_sender,
                    )
                    return
                if current.phase == "failed":
                    err = current.error_msg or "登录失败，请重新发起 jav登录"
                    LOGIN_CACHE.delete(auth_token)
                    await bot.send(f"[JavUID] {err}", at_sender=at_sender)
                    return
                await asyncio.sleep(LOGIN_POLL_INTERVAL)
    except TimeoutError:
        LOGIN_CACHE.delete(auth_token)
        await bot.send("[JavUID] 登录已超时，请重新发送 jav登录 获取新链接。", at_sender=at_sender)
