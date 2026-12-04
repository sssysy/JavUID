from __future__ import annotations

import time
import asyncio
import secrets
from datetime import datetime

from gsuid_core.aps import scheduler
from gsuid_core.bot import Bot
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.utils.cookie_manager.qrlogin import get_qrcode_base64

from .pikpak_auth import (
    PIKPAK_WEB_CLIENT_ID,
    PIKPAK_TOKEN_REFRESH_MARGIN,
    PIKPAK_CAPTCHA_REFRESH_MARGIN,
    PikPakAPIError,
    PikPakTokenPayload,
    PikPakCaptchaResult,
    poll_qr_login,
    start_qr_login,
    refresh_pikpak_token,
    ensure_device_identity,
    init_web_captcha_token,
    fetch_pikpak_user_account,
)
from ..jav_config.jav_config import JAV_CONFIG
from ..utils.database.models import PikPakUser
from ..utils.resource.RESOURCE_PATH import QR_PATH

_ACTIVE_QR_SESSIONS: dict[tuple[str, str], str] = {}
_REFRESH_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_KEEPALIVE_BEFORE_EXPIRY_SEC = 1800
_KEEPALIVE_INTERVAL_MIN = 60


def _get_refresh_lock(user_id: str, bot_id: str) -> asyncio.Lock:
    key = (user_id, bot_id)
    if key not in _REFRESH_LOCKS:
        _REFRESH_LOCKS[key] = asyncio.Lock()
    return _REFRESH_LOCKS[key]


def _read_pikpak_config() -> tuple[str, float, bool]:
    raw_proxy: object = JAV_CONFIG.get_config("proxy").data
    raw_timeout: object = JAV_CONFIG.get_config("timeout").data
    raw_forward: object = JAV_CONFIG.get_config("login_forward").data

    proxy = raw_proxy.strip() if isinstance(raw_proxy, str) else ""
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    use_forward = isinstance(raw_forward, bool) and raw_forward
    return proxy, timeout, use_forward


def evict_pikpak_qr_login(user_id: str, bot_id: str) -> bool:
    """撤销同一用户未完成的旧扫码会话，避免重复轮询或过期提示干扰。"""
    key = (user_id, bot_id)
    if key in _ACTIVE_QR_SESSIONS:
        del _ACTIVE_QR_SESSIONS[key]
        return True
    return False


def _is_active_session(key: tuple[str, str], session_id: str) -> bool:
    return key in _ACTIVE_QR_SESSIONS and _ACTIVE_QR_SESSIONS[key] == session_id


def _format_ts(ts: int) -> str:
    if ts <= 0:
        return "未知"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


async def _send_qr_message(
    bot: Bot,
    ev: Event,
    qr_url: str,
    expires_in: int,
    *,
    use_forward: bool,
) -> None:
    at_sender = ev.group_id is not None
    ttl_min = max(1, round(expires_in / 60))
    qr_file = QR_PATH / f"pikpak_qr_{ev.user_id}_{secrets.token_hex(4)}.png"
    try:
        qr_bytes = await get_qrcode_base64(qr_url, qr_file, ev.bot_id)
        segments: list[Message] = [
            MessageSegment.text(
                f"[JavUID] PikPak 扫码登录（用户：{ev.user_id}）\n"
                f"请使用 PikPak App 扫描下方二维码并确认登录（{ttl_min} 分钟内有效，请勿扫描他人二维码）。"
            ),
            MessageSegment.image(qr_bytes),
        ]
        if use_forward and ev.group_id is not None:
            await bot.send(MessageSegment.node(segments))
        else:
            await bot.send(segments, at_sender=at_sender)
    finally:
        if qr_file.exists():
            qr_file.unlink()


async def start_pikpak_qr_login(bot: Bot, ev: Event) -> None:
    """触发 PikPak 扫码登录：发二维码、轮询换取令牌并落库。"""
    at_sender = ev.group_id is not None
    proxy, timeout, use_forward = _read_pikpak_config()

    qr_or_err = await start_qr_login(proxy=proxy, timeout=timeout)
    if isinstance(qr_or_err, str):
        await bot.send(f"[JavUID] {qr_or_err}", at_sender=at_sender)
        return

    qr = qr_or_err
    key = (ev.user_id, ev.bot_id)
    session_id = secrets.token_urlsafe(12)
    _ACTIVE_QR_SESSIONS[key] = session_id
    logger.info(f"[JavUID·PikPak] 创建扫码登录会话 user_id={ev.user_id} expires_in={qr.expires_in}s")

    try:
        await _send_qr_message(
            bot,
            ev,
            qr.verification_uri_complete,
            qr.expires_in,
            use_forward=use_forward,
        )

        interval = float(qr.interval)
        deadline = time.monotonic() + float(qr.expires_in)
        notified_scanned = False

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await bot.send(
                    "[JavUID] PikPak 登录二维码已超时，请重新发送 javpp登录 获取新二维码。",
                    at_sender=at_sender,
                )
                return

            await asyncio.sleep(min(interval, remaining))
            if not _is_active_session(key, session_id):
                return

            poll = await poll_qr_login(qr, proxy=proxy, timeout=timeout)
            if not _is_active_session(key, session_id):
                return

            if poll.state == "pending":
                continue
            if poll.state == "slow_down":
                interval = min(interval * 2.0, 10.0)
                continue
            if poll.state == "scanned":
                if not notified_scanned:
                    notified_scanned = True
                    await bot.send(
                        "[JavUID] 已检测到 PikPak 扫码，请在手机 App 中点击确认登录...",
                        at_sender=at_sender,
                    )
                continue
            if poll.state == "confirmed":
                token = poll.token
                if token is None:
                    await bot.send("[JavUID] PikPak 登录确认失败：未返回有效令牌。", at_sender=at_sender)
                    return

                account = await fetch_pikpak_user_account(
                    token.access_token,
                    qr.identity,
                    client_id=qr.client_id,
                    proxy=proxy,
                    timeout=timeout,
                )
                await PikPakUser.upsert_session(
                    user_id=ev.user_id,
                    bot_id=ev.bot_id,
                    account=account,
                    pikpak_user_id=token.sub,
                    client_id=qr.client_id,
                    device_id=qr.identity.device_id,
                    device_sign=qr.identity.device_sign,
                    access_token=token.access_token,
                    refresh_token=token.refresh_token,
                    expires_at=token.expires_at,
                    status="valid",
                )
                logger.info(f"[JavUID·PikPak] 扫码登录并落库成功 user_id={ev.user_id} account={account}")
                await bot.send(
                    f"[JavUID] PikPak 登录成功！\n"
                    f"账号：{account}\n"
                    f"访问令牌有效期至：{_format_ts(token.expires_at)}\n"
                    f"（后续将在过期前自动续期）",
                    at_sender=at_sender,
                )
                return
            if poll.state == "expired":
                await bot.send(
                    "[JavUID] PikPak 登录二维码已过期，请重新发送 javpp登录 获取新二维码。",
                    at_sender=at_sender,
                )
                return
            if poll.state == "denied":
                await bot.send("[JavUID] 您已取消 PikPak 登录授权。", at_sender=at_sender)
                return

            await bot.send(
                f"[JavUID] PikPak 登录失败：{poll.message or '未知错误'}",
                at_sender=at_sender,
            )
            return
    finally:
        if _is_active_session(key, session_id):
            del _ACTIVE_QR_SESSIONS[key]


async def ensure_pikpak_session(
    user_id: str,
    bot_id: str,
    *,
    force_refresh: bool = False,
) -> PikPakUser | str:
    """获取指定用户可用的 PikPak 会话；访问令牌临近过期或失效时自动续期并落库。"""
    lock = _get_refresh_lock(user_id, bot_id)
    async with lock:
        record = await PikPakUser.get_by_user(user_id, bot_id)
        if record is None or not record.refresh_token:
            return "您尚未登录 PikPak，请先发送 javpp登录 或 javpikpak登录 扫码登录。"

        now = int(time.time())
        if (
            not force_refresh
            and record.status == "valid"
            and record.access_token
            and now < record.expires_at - PIKPAK_TOKEN_REFRESH_MARGIN
        ):
            return record

        proxy, timeout, _ = _read_pikpak_config()
        client_id = record.client_id.strip() or PIKPAK_WEB_CLIENT_ID
        identity = ensure_device_identity(record.device_id, record.device_sign)
        refreshed = await refresh_pikpak_token(
            refresh_token=record.refresh_token,
            identity=identity,
            client_id=client_id,
            proxy=proxy,
            timeout=timeout,
        )
        if isinstance(refreshed, PikPakTokenPayload):
            updated = await PikPakUser.update_tokens(
                user_id=user_id,
                bot_id=bot_id,
                access_token=refreshed.access_token,
                refresh_token=refreshed.refresh_token,
                expires_at=refreshed.expires_at,
                pikpak_user_id=refreshed.sub or record.pikpak_user_id,
                clear_captcha=True,
            )
            logger.info(f"[JavUID·PikPak] 令牌续期成功 user_id={user_id} expires_at={_format_ts(refreshed.expires_at)}")
            if updated is not None:
                return updated
            latest = await PikPakUser.get_by_user(user_id, bot_id)
            if latest is not None:
                return latest
            return "PikPak 令牌已刷新但读取记录失败，请重试。"

        if isinstance(refreshed, PikPakAPIError):
            if refreshed.invalid_session:
                await PikPakUser.mark_invalid(user_id, bot_id)
                logger.warning(
                    f"[JavUID·PikPak] 令牌续期失败且会话已失效 user_id={user_id} "
                    f"code={refreshed.error_code} msg={refreshed.message}"
                )
                return f"PikPak 登录态已失效（{refreshed.message}），请重新发送 javpp登录 扫码登录。"
            return f"PikPak 令牌续期失败：{refreshed.message}"

        return refreshed


async def ensure_pikpak_captcha(
    record: PikPakUser,
    *,
    action: str,
    force_refresh: bool = False,
) -> PikPakCaptchaResult | str:
    """获取或刷新 PikPak 接口级风控令牌，并持久化缓存供后续网盘请求复用。"""
    now = int(time.time())
    if not force_refresh and record.captcha_token and now < record.captcha_expires_at - PIKPAK_CAPTCHA_REFRESH_MARGIN:
        return PikPakCaptchaResult(
            captcha_token=record.captcha_token,
            expires_at=record.captcha_expires_at,
        )

    proxy, timeout, _ = _read_pikpak_config()
    client_id = record.client_id.strip() or PIKPAK_WEB_CLIENT_ID
    identity = ensure_device_identity(record.device_id, record.device_sign)
    result = await init_web_captcha_token(
        action=action,
        user_id=record.pikpak_user_id,
        identity=identity,
        access_token=record.access_token,
        client_id=client_id,
        proxy=proxy,
        timeout=timeout,
    )
    if isinstance(result, str):
        return result

    await PikPakUser.update_captcha(
        user_id=record.user_id,
        bot_id=record.bot_id,
        captcha_token=result.captcha_token,
        captcha_expires_at=result.expires_at,
    )
    return result


async def build_pikpak_status_reply(user_id: str, bot_id: str) -> str:
    """查询用户 PikPak 登录态；若访问令牌临近过期则自动续期后展示最新状态。"""
    record = await PikPakUser.get_by_user(user_id, bot_id)
    if record is None or not record.refresh_token:
        return "[JavUID] 您尚未登录 PikPak，发送 javpp登录 或 javpikpak登录 扫码登录。"

    renew_note = ""
    now = int(time.time())
    if record.status == "valid" and now >= record.expires_at - PIKPAK_TOKEN_REFRESH_MARGIN:
        ensured = await ensure_pikpak_session(user_id, bot_id, force_refresh=True)
        if isinstance(ensured, PikPakUser):
            record = ensured
            renew_note = "\n续期提示：检测到令牌临近过期，已自动完成续期。"
        else:
            refreshed_record = await PikPakUser.get_by_user(user_id, bot_id)
            if refreshed_record is not None:
                record = refreshed_record
            renew_note = f"\n续期提示：{ensured}"

    status_label = "有效" if record.status == "valid" else "已失效（请重新 javpp登录）"
    return (
        f"[JavUID] PikPak 登录状态\n"
        f"账号：{record.account or 'PikPak用户'}\n"
        f"状态：{status_label}\n"
        f"令牌有效期至：{_format_ts(record.expires_at)}\n"
        f"更新时间：{_format_ts(record.updated_at)}"
        f"{renew_note}"
    )


async def refresh_all_expiring_pikpak_tokens() -> None:
    """定时保活续期：为即将过期的有效 PikPak 会话静默刷新令牌。"""
    records = await PikPakUser.get_all_valid()
    if not records:
        return
    now = int(time.time())
    for record in records:
        if now < record.expires_at - _KEEPALIVE_BEFORE_EXPIRY_SEC:
            continue
        result = await ensure_pikpak_session(record.user_id, record.bot_id, force_refresh=True)
        if isinstance(result, str):
            logger.warning(f"[JavUID·PikPak] 定时续期失败 user_id={record.user_id}: {result}")
        await asyncio.sleep(2.0)


@scheduler.scheduled_job(
    "interval",
    minutes=_KEEPALIVE_INTERVAL_MIN,
    id="javuid_pikpak_token_keepalive",
    replace_existing=True,
)
async def _scheduled_pikpak_token_keepalive() -> None:
    await refresh_all_expiring_pikpak_tokens()
