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

from . import pikpak_auth, guangyapan_auth
from .pikpak_auth import (
    PIKPAK_WEB_CLIENT_ID,
    PIKPAK_TOKEN_REFRESH_MARGIN,
    PIKPAK_CAPTCHA_REFRESH_MARGIN,
    PikPakAPIError,
    PikPakTokenPayload,
    PikPakCaptchaResult,
    ensure_device_identity as ensure_pikpak_device_identity,
    init_web_captcha_token,
)
from .guangyapan_auth import (
    GUANGYAPAN_DEFAULT_CLIENT_ID,
    GUANGYAPAN_TOKEN_REFRESH_MARGIN,
    GuangYaPanAPIError,
    GuangYaPanTokenPayload,
    ensure_device_identity as ensure_guangyapan_device_identity,
)
from ..jav_config.jav_config import (
    JAV_CONFIG,
    PROVIDER_PIKPAK,
    PROVIDER_OPENLIST,
    PROVIDER_GUANGYAPAN,
    DriveProvider,
    normalize_provider,
    get_provider_login_cmd,
    get_proxy_for_provider,
    get_provider_display_name,
)
from ..utils.database.models import CloudDriveUser
from ..utils.resource.RESOURCE_PATH import QR_PATH

_ACTIVE_QR_SESSIONS: dict[tuple[str, str, DriveProvider], str] = {}
_REFRESH_LOCKS: dict[tuple[str, str, DriveProvider], asyncio.Lock] = {}
_KEEPALIVE_BEFORE_EXPIRY_SEC = 1800
_KEEPALIVE_INTERVAL_MIN = 60


def _get_refresh_lock(user_id: str, bot_id: str, provider: DriveProvider) -> asyncio.Lock:
    key = (user_id, bot_id, provider)
    if key not in _REFRESH_LOCKS:
        _REFRESH_LOCKS[key] = asyncio.Lock()
    return _REFRESH_LOCKS[key]


def _read_common_drive_config(provider: DriveProvider) -> tuple[str, float, bool]:
    raw_timeout: object = JAV_CONFIG.get_config("timeout").data
    raw_forward: object = JAV_CONFIG.get_config("login_forward").data

    proxy = get_proxy_for_provider(provider)
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and raw_timeout > 0 else 30.0
    use_forward = isinstance(raw_forward, bool) and raw_forward
    return proxy, timeout, use_forward


def _read_guangyapan_client_id() -> str:
    raw: object = JAV_CONFIG.get_config("guangyapan_client_id").data
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return GUANGYAPAN_DEFAULT_CLIENT_ID


def evict_drive_qr_login(user_id: str, bot_id: str, provider: DriveProvider) -> bool:
    """撤销同一用户在指定渠道未完成的旧扫码会话，避免重复轮询或过期提示干扰。"""
    key = (user_id, bot_id, provider)
    if key in _ACTIVE_QR_SESSIONS:
        del _ACTIVE_QR_SESSIONS[key]
        return True
    return False


def _is_active_session(key: tuple[str, str, DriveProvider], session_id: str) -> bool:
    return key in _ACTIVE_QR_SESSIONS and _ACTIVE_QR_SESSIONS[key] == session_id


def _format_ts(ts: int) -> str:
    if ts <= 0:
        return "未知"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _default_account_label(provider: DriveProvider) -> str:
    return "光鸭用户" if provider == PROVIDER_GUANGYAPAN else "PikPak用户"


def _refresh_margin(provider: DriveProvider) -> int:
    return GUANGYAPAN_TOKEN_REFRESH_MARGIN if provider == PROVIDER_GUANGYAPAN else PIKPAK_TOKEN_REFRESH_MARGIN


async def _send_qr_message(
    bot: Bot,
    ev: Event,
    provider: DriveProvider,
    qr_url: str,
    expires_in: int,
    *,
    use_forward: bool,
) -> None:
    at_sender = ev.group_id is not None
    ttl_min = max(1, round(expires_in / 60))
    display_name = get_provider_display_name(provider)
    app_name = "光鸭云盘 App" if provider == PROVIDER_GUANGYAPAN else "PikPak App"
    qr_file = QR_PATH / f"{provider}_qr_{ev.user_id}_{secrets.token_hex(4)}.png"
    try:
        qr_bytes = await get_qrcode_base64(qr_url, qr_file, ev.bot_id)
        segments: list[Message] = [
            MessageSegment.text(
                f"[JavUID] {display_name} 扫码登录（用户：{ev.user_id}）\n"
                f"请使用 {app_name} 扫描下方二维码并确认登录（{ttl_min} 分钟内有效，请勿扫描他人二维码）。"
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


async def start_drive_qr_login(bot: Bot, ev: Event, provider: DriveProvider) -> None:
    """触发指定网盘渠道的 App 扫码登录：发二维码、轮询换取令牌并落库。"""
    at_sender = ev.group_id is not None
    if provider == PROVIDER_OPENLIST:
        await bot.send(
            "[JavUID] OpenList 渠道无需扫码登录，请在控制台配置 openlist_base_url 与 openlist_token。",
            at_sender=at_sender,
        )
        return
    proxy, timeout, use_forward = _read_common_drive_config(provider)
    display_name = get_provider_display_name(provider)
    login_cmd = get_provider_login_cmd(provider)

    if provider == PROVIDER_GUANGYAPAN:
        qr_or_err: pikpak_auth.PikPakQRSession | guangyapan_auth.GuangYaPanQRSession | str = (
            await guangyapan_auth.start_qr_login(
                proxy=proxy,
                timeout=timeout,
                client_id=_read_guangyapan_client_id(),
            )
        )
    else:
        qr_or_err = await pikpak_auth.start_qr_login(proxy=proxy, timeout=timeout)

    if isinstance(qr_or_err, str):
        await bot.send(f"[JavUID] {qr_or_err}", at_sender=at_sender)
        return

    qr = qr_or_err
    key = (ev.user_id, ev.bot_id, provider)
    session_id = secrets.token_urlsafe(12)
    _ACTIVE_QR_SESSIONS[key] = session_id
    logger.info(f"[JavUID·{display_name}] 创建扫码登录会话 user_id={ev.user_id} expires_in={qr.expires_in}s")

    try:
        await _send_qr_message(
            bot,
            ev,
            provider,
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
                    f"[JavUID] {display_name} 登录二维码已超时，请重新发送 {login_cmd} 获取新二维码。",
                    at_sender=at_sender,
                )
                return

            await asyncio.sleep(min(interval, remaining))
            if not _is_active_session(key, session_id):
                return

            if isinstance(qr, guangyapan_auth.GuangYaPanQRSession):
                poll: pikpak_auth.PikPakPollResult | guangyapan_auth.GuangYaPanPollResult = (
                    await guangyapan_auth.poll_qr_login(qr, proxy=proxy, timeout=timeout)
                )
            else:
                poll = await pikpak_auth.poll_qr_login(qr, proxy=proxy, timeout=timeout)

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
                        f"[JavUID] 已检测到 {display_name} 扫码，请在手机 App 中点击确认登录...",
                        at_sender=at_sender,
                    )
                continue
            if poll.state == "confirmed":
                token = poll.token
                if token is None:
                    await bot.send(f"[JavUID] {display_name} 登录确认失败：未返回有效令牌。", at_sender=at_sender)
                    return

                remote_uid = token.sub
                if isinstance(qr, guangyapan_auth.GuangYaPanQRSession):
                    account, fetched_sub = await guangyapan_auth.fetch_guangyapan_user_account(
                        token.access_token,
                        qr.identity,
                        client_id=qr.client_id,
                        proxy=proxy,
                        timeout=timeout,
                    )
                    if not remote_uid:
                        remote_uid = fetched_sub
                else:
                    account = await pikpak_auth.fetch_pikpak_user_account(
                        token.access_token,
                        qr.identity,
                        client_id=qr.client_id,
                        proxy=proxy,
                        timeout=timeout,
                    )

                await CloudDriveUser.upsert_session(
                    user_id=ev.user_id,
                    bot_id=ev.bot_id,
                    provider=provider,
                    account=account,
                    remote_user_id=remote_uid,
                    client_id=qr.client_id,
                    device_id=qr.identity.device_id,
                    device_sign=qr.identity.device_sign,
                    access_token=token.access_token,
                    refresh_token=token.refresh_token,
                    expires_at=token.expires_at,
                    status="valid",
                )
                logger.info(f"[JavUID·{display_name}] 扫码登录并落库成功 user_id={ev.user_id} account={account}")
                await bot.send(
                    f"[JavUID] {display_name} 登录成功！\n"
                    f"账号：{account}\n"
                    f"访问令牌有效期至：{_format_ts(token.expires_at)}\n"
                    f"（后续将在过期前自动续期）",
                    at_sender=at_sender,
                )
                return
            if poll.state == "expired":
                await bot.send(
                    f"[JavUID] {display_name} 登录二维码已过期，请重新发送 {login_cmd} 获取新二维码。",
                    at_sender=at_sender,
                )
                return
            if poll.state == "denied":
                await bot.send(f"[JavUID] 您已取消 {display_name} 登录授权。", at_sender=at_sender)
                return

            await bot.send(
                f"[JavUID] {display_name} 登录失败：{poll.message or '未知错误'}",
                at_sender=at_sender,
            )
            return
    finally:
        if _is_active_session(key, session_id):
            del _ACTIVE_QR_SESSIONS[key]


async def ensure_drive_session(
    user_id: str,
    bot_id: str,
    provider: DriveProvider,
    *,
    force_refresh: bool = False,
) -> CloudDriveUser | str:
    """获取指定用户在指定渠道的可用会话；访问令牌临近过期或失效时自动续期并落库。"""
    if provider == PROVIDER_OPENLIST:
        return "OpenList 渠道无需登录态续期，请在控制台配置 openlist_base_url 与 openlist_token。"
    display_name = get_provider_display_name(provider)
    login_cmd = get_provider_login_cmd(provider)
    lock = _get_refresh_lock(user_id, bot_id, provider)

    async with lock:
        record = await CloudDriveUser.get_by_user(user_id, bot_id, provider)
        if record is None or not record.refresh_token:
            return f"您尚未登录 {display_name}，请先发送 {login_cmd} 扫码登录。"

        now = int(time.time())
        margin = _refresh_margin(provider)
        if (
            not force_refresh
            and record.status == "valid"
            and record.access_token
            and now < record.expires_at - margin
        ):
            return record

        proxy, timeout, _ = _read_common_drive_config(provider)

        if provider == PROVIDER_GUANGYAPAN:
            client_id = record.client_id.strip() or _read_guangyapan_client_id()
            gy_identity = ensure_guangyapan_device_identity(record.device_id, record.device_sign)
            refreshed: (
                PikPakTokenPayload
                | PikPakAPIError
                | GuangYaPanTokenPayload
                | GuangYaPanAPIError
                | str
            ) = await guangyapan_auth.refresh_guangyapan_token(
                refresh_token=record.refresh_token,
                identity=gy_identity,
                client_id=client_id,
                proxy=proxy,
                timeout=timeout,
            )
        else:
            client_id = record.client_id.strip() or PIKPAK_WEB_CLIENT_ID
            pp_identity = ensure_pikpak_device_identity(record.device_id, record.device_sign)
            refreshed = await pikpak_auth.refresh_pikpak_token(
                refresh_token=record.refresh_token,
                identity=pp_identity,
                client_id=client_id,
                proxy=proxy,
                timeout=timeout,
            )

        if isinstance(refreshed, (PikPakTokenPayload, GuangYaPanTokenPayload)):
            updated = await CloudDriveUser.update_tokens(
                user_id=user_id,
                bot_id=bot_id,
                provider=provider,
                access_token=refreshed.access_token,
                refresh_token=refreshed.refresh_token,
                expires_at=refreshed.expires_at,
                remote_user_id=refreshed.sub or record.remote_user_id,
                clear_captcha=(provider == PROVIDER_PIKPAK),
            )
            logger.info(
                f"[JavUID·{display_name}] 令牌续期成功 user_id={user_id} expires_at={_format_ts(refreshed.expires_at)}"
            )
            if updated is not None:
                return updated
            latest = await CloudDriveUser.get_by_user(user_id, bot_id, provider)
            if latest is not None:
                return latest
            return f"{display_name} 令牌已刷新但读取记录失败，请重试。"

        if isinstance(refreshed, (PikPakAPIError, GuangYaPanAPIError)):
            if refreshed.invalid_session:
                await CloudDriveUser.mark_invalid(user_id, bot_id, provider)
                logger.warning(
                    f"[JavUID·{display_name}] 令牌续期失败且会话已失效 user_id={user_id} "
                    f"code={refreshed.error_code} msg={refreshed.message}"
                )
                return f"{display_name} 登录态已失效（{refreshed.message}），请重新发送 {login_cmd} 扫码登录。"
            return f"{display_name} 令牌续期失败：{refreshed.message}"

        return refreshed


async def ensure_pikpak_captcha(
    record: CloudDriveUser,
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

    proxy, timeout, _ = _read_common_drive_config(PROVIDER_PIKPAK)
    client_id = record.client_id.strip() or PIKPAK_WEB_CLIENT_ID
    identity = ensure_pikpak_device_identity(record.device_id, record.device_sign)
    result = await init_web_captcha_token(
        action=action,
        user_id=record.remote_user_id,
        identity=identity,
        access_token=record.access_token,
        client_id=client_id,
        proxy=proxy,
        timeout=timeout,
    )
    if isinstance(result, str):
        return result

    await CloudDriveUser.update_captcha(
        user_id=record.user_id,
        bot_id=record.bot_id,
        provider=PROVIDER_PIKPAK,
        captcha_token=result.captcha_token,
        captcha_expires_at=result.expires_at,
    )
    return result


async def build_drive_status_reply(user_id: str, bot_id: str, provider: DriveProvider) -> str:
    """查询指定渠道登录态；若访问令牌临近过期则自动续期后展示最新状态。"""
    display_name = get_provider_display_name(provider)
    login_cmd = get_provider_login_cmd(provider)
    record = await CloudDriveUser.get_by_user(user_id, bot_id, provider)
    if record is None or not record.refresh_token:
        return f"[JavUID] 您尚未登录 {display_name}，发送 {login_cmd} 扫码登录。"

    renew_note = ""
    now = int(time.time())
    if record.status == "valid" and now >= record.expires_at - _refresh_margin(provider):
        ensured = await ensure_drive_session(user_id, bot_id, provider, force_refresh=True)
        if isinstance(ensured, CloudDriveUser):
            record = ensured
            renew_note = "\n续期提示：检测到令牌临近过期，已自动完成续期。"
        else:
            refreshed_record = await CloudDriveUser.get_by_user(user_id, bot_id, provider)
            if refreshed_record is not None:
                record = refreshed_record
            renew_note = f"\n续期提示：{ensured}"

    status_label = "有效" if record.status == "valid" else f"已失效（请重新 {login_cmd}）"
    return (
        f"[JavUID] {display_name} 登录状态\n"
        f"账号：{record.account or _default_account_label(provider)}\n"
        f"状态：{status_label}\n"
        f"令牌有效期至：{_format_ts(record.expires_at)}\n"
        f"更新时间：{_format_ts(record.updated_at)}"
        f"{renew_note}"
    )


async def refresh_all_expiring_drive_tokens() -> None:
    """定时保活续期：为即将过期的所有有效网盘会话静默刷新令牌。"""
    records = await CloudDriveUser.get_all_valid()
    if not records:
        return
    now = int(time.time())
    for record in records:
        if now < record.expires_at - _KEEPALIVE_BEFORE_EXPIRY_SEC:
            continue
        provider = normalize_provider(record.provider)
        if provider == PROVIDER_OPENLIST:
            continue
        result = await ensure_drive_session(record.user_id, record.bot_id, provider, force_refresh=True)
        if isinstance(result, str):
            logger.warning(
                f"[JavUID·{get_provider_display_name(provider)}] 定时续期失败 user_id={record.user_id}: {result}"
            )
        await asyncio.sleep(2.0)


@scheduler.scheduled_job(
    "interval",
    minutes=_KEEPALIVE_INTERVAL_MIN,
    id="javuid_drive_token_keepalive",
    replace_existing=True,
)
async def _scheduled_drive_token_keepalive() -> None:
    await refresh_all_expiring_drive_tokens()
