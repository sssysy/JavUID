from __future__ import annotations

import json
import time
import uuid
import hashlib
from typing import Literal
from dataclasses import dataclass

import httpx

from gsuid_core.logger import logger

from .javdb_auth import mask_account

PIKPAK_USER_HOST = "https://user.mypikpak.com"
PIKPAK_DRIVE_HOST = "https://api-drive.mypikpak.com"
PIKPAK_WEB_CLIENT_ID = "YUMx5nI8ZU8Ap8pm"
PIKPAK_LOGIN_CLIENT_VERSION = "1.0.0"
PIKPAK_WEB_CLIENT_VERSION = "2.0.0"
PIKPAK_WEB_PACKAGE_NAME = "mypikpak.com"
PIKPAK_TOKEN_REFRESH_MARGIN = 120
PIKPAK_CAPTCHA_REFRESH_MARGIN = 30

_DEVICE_CODE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# PikPak Web 端 captcha_sign 使用的 15 轮 MD5 加盐序列
_WEB_CAPTCHA_SALTS: tuple[str, ...] = (
    "C9qPpZLN8ucRTaTiUMWYS9cQvWOE",
    "+r6CQVxjzJV6LCV",
    "F",
    "pFJRC",
    "9WXYIDGrwTCz2OiVlgZa90qpECPD6olt",
    "/750aCr4lm/Sly/c",
    "RB+DT/gZCrbV",
    "",
    "CyLsf7hdkIRxRm215hl",
    "7xHvLi2tOYP0Y92b",
    "ZGTXXxu8E/MIWaEDB+Sm/",
    "1UI3",
    "E7fP5Pfijd+7K+t6Tg/NhuLq0eEUVChpJSkrKxpO",
    "ihtqpG6FMt65+Xk+tWUH2",
    "NhXXU9rg4XXdzo7u5o",
)

_INVALID_REFRESH_ERRORS = frozenset({"invalid_grant", "unauthenticated", "invalid_token"})
_INVALID_REFRESH_CODES = frozenset({16, 4121, 4122, 4126})


@dataclass(frozen=True)
class PikPakDeviceIdentity:
    """单次 PikPak Web 设备会话标识（与浏览器端会话隔离）。"""

    device_id: str
    device_sign: str


@dataclass(frozen=True)
class PikPakQRSession:
    """一次 PikPak OAuth2 Device Code 扫码会话。"""

    device_code: str
    user_code: str
    verification_url: str
    verification_uri_complete: str
    expires_in: int
    interval: int
    client_id: str
    identity: PikPakDeviceIdentity


@dataclass(frozen=True)
class PikPakTokenPayload:
    """PikPak OAuth2 令牌响应载荷。"""

    token_type: str
    access_token: str
    refresh_token: str
    expires_in: int
    expires_at: int
    sub: str


@dataclass(frozen=True)
class PikPakPollResult:
    """单次扫码轮询结果。"""

    state: Literal["pending", "scanned", "slow_down", "confirmed", "expired", "denied", "error"]
    token: PikPakTokenPayload | None = None
    message: str = ""


@dataclass(frozen=True)
class PikPakCaptchaResult:
    """PikPak 接口级风控令牌。"""

    captcha_token: str
    expires_at: int


@dataclass(frozen=True)
class PikPakAPIError:
    """PikPak 接口返回的结构化错误。"""

    status_code: int
    error: str
    error_code: int
    message: str
    invalid_session: bool


def generate_device_identity() -> PikPakDeviceIdentity:
    """按 PikPak Web 规则生成本地设备签名与 32 位设备 ID。"""
    device_id = uuid.uuid4().hex
    device_sign = f"wdi10.{device_id}{'x' * 32}"
    return PikPakDeviceIdentity(device_id=device_id, device_sign=device_sign)


def ensure_device_identity(device_id: str, device_sign: str) -> PikPakDeviceIdentity:
    """补全缺失的设备标识，优先保持已有 device_id 稳定不变。"""
    clean_id = device_id.strip()
    clean_sign = device_sign.strip()
    if clean_id and clean_sign:
        return PikPakDeviceIdentity(device_id=clean_id, device_sign=clean_sign)
    if clean_id:
        return PikPakDeviceIdentity(device_id=clean_id, device_sign=f"wdi10.{clean_id}{'x' * 32}")
    if clean_sign and "." in clean_sign:
        extracted = clean_sign.split(".", 1)[1][:32]
        if extracted:
            return PikPakDeviceIdentity(device_id=extracted, device_sign=clean_sign)
    return generate_device_identity()


def compute_web_captcha_sign(
    device_id: str,
    timestamp_ms: str,
    *,
    client_id: str = PIKPAK_WEB_CLIENT_ID,
) -> str:
    """计算 PikPak Web 端 captcha_sign（15 轮加盐 MD5）。"""
    value = f"{client_id}{PIKPAK_WEB_CLIENT_VERSION}{PIKPAK_WEB_PACKAGE_NAME}{device_id}{timestamp_ms}"
    for salt in _WEB_CAPTCHA_SALTS:
        value = hashlib.md5((value + salt).encode("utf-8")).hexdigest()
    return f"1.{value}"


def _parse_json_dict(raw: bytes) -> dict[str, object] | None:
    if not raw.strip():
        return None
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    out: dict[str, object] = {}
    for k, v in parsed.items():
        if isinstance(k, str):
            out[k] = v
    return out


def _str_field(data: dict[str, object], key: str, default: str = "") -> str:
    if key in data:
        val = data[key]
        if isinstance(val, str):
            return val.strip()
    return default


def _int_field(data: dict[str, object], key: str, default: int = 0) -> int:
    if key in data:
        val = data[key]
        if isinstance(val, bool):
            return default
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            return int(val)
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return default


def _build_headers(
    identity: PikPakDeviceIdentity,
    *,
    client_id: str = PIKPAK_WEB_CLIENT_ID,
    client_version: str = PIKPAK_LOGIN_CLIENT_VERSION,
    access_token: str = "",
    captcha_token: str = "",
) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "User-Agent": _BROWSER_USER_AGENT,
        "x-client-id": client_id,
        "x-client-version": client_version,
        "x-device-id": identity.device_id,
        "x-device-sign": identity.device_sign,
        "x-net-work-type": "NONE",
        "x-provider-name": "NONE",
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    if captcha_token:
        headers["x-captcha-token"] = captcha_token
    return headers


def _build_client(proxy: str, timeout: float) -> httpx.AsyncClient:
    cleaned_proxy = proxy.strip()
    return httpx.AsyncClient(
        http2=True,
        proxy=cleaned_proxy if cleaned_proxy else None,
        follow_redirects=True,
        timeout=timeout,
    )


def _extract_error_message(data: dict[str, object] | None, status_code: int) -> tuple[str, int, str]:
    if data is None:
        return "", 0, f"HTTP {status_code}"
    error_name = _str_field(data, "error")
    error_code = _int_field(data, "error_code")
    description = _str_field(data, "error_description")
    localized = ""
    if "details" in data and isinstance(data["details"], list):
        for item in data["details"]:
            if not isinstance(item, dict):
                continue
            msg_val = item["message"] if "message" in item else None
            if isinstance(msg_val, str) and msg_val.strip():
                localized = msg_val.strip()
                break
    message = localized or description or error_name or f"HTTP {status_code}"
    return error_name, error_code, message


def _extract_pending_state(data: dict[str, object]) -> str:
    if "details" not in data or not isinstance(data["details"], list):
        return ""
    for item in data["details"]:
        if isinstance(item, dict) and "state" in item:
            state_val = item["state"]
            if isinstance(state_val, str) and state_val.strip():
                return state_val.strip()
    return ""


def _parse_token_payload(
    data: dict[str, object],
    *,
    fallback_refresh_token: str = "",
) -> PikPakTokenPayload | None:
    access_token = _str_field(data, "access_token")
    refresh_token = _str_field(data, "refresh_token") or fallback_refresh_token
    if not access_token or not refresh_token:
        return None
    token_type = _str_field(data, "token_type", "Bearer") or "Bearer"
    expires_in = _int_field(data, "expires_in", 7200)
    if expires_in <= 0:
        expires_in = 7200
    expires_at = int(time.time()) + expires_in
    sub = _str_field(data, "sub")
    return PikPakTokenPayload(
        token_type=token_type,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
        expires_at=expires_at,
        sub=sub,
    )


async def start_qr_login(
    *,
    proxy: str,
    timeout: float,
    client_id: str = PIKPAK_WEB_CLIENT_ID,
) -> PikPakQRSession | str:
    """申请 PikPak Device Code 扫码会话，返回二维码链接与轮询参数。"""
    identity = generate_device_identity()
    headers = _build_headers(identity, client_id=client_id)
    payload = {
        "scope": "user",
        "client_id": client_id,
    }
    url = f"{PIKPAK_USER_HOST}/v1/auth/device/code"
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·PikPak] 申请扫码会话失败: {exc}")
        return "连接 PikPak 失败，请稍后重试。"

    data = _parse_json_dict(resp.content)
    if resp.status_code != 200 or data is None:
        _, error_code, message = _extract_error_message(data, resp.status_code)
        code_hint = f" (code={error_code})" if error_code else ""
        return f"获取 PikPak 登录二维码失败：{message}{code_hint}"

    device_code = _str_field(data, "device_code")
    user_code = _str_field(data, "user_code")
    verification_url = _str_field(data, "verification_url")
    verification_uri_complete = _str_field(data, "verification_uri_complete") or verification_url
    expires_in = _int_field(data, "expires_in", 300)
    interval = _int_field(data, "interval", 2)

    if not device_code or not verification_uri_complete:
        return "PikPak 返回的二维码会话缺少必要字段，请稍后重试"

    return PikPakQRSession(
        device_code=device_code,
        user_code=user_code,
        verification_url=verification_url,
        verification_uri_complete=verification_uri_complete,
        expires_in=max(60, min(expires_in, 600)),
        interval=max(2, min(interval, 10)),
        client_id=client_id,
        identity=identity,
    )


async def poll_qr_login(
    qr: PikPakQRSession,
    *,
    proxy: str,
    timeout: float,
) -> PikPakPollResult:
    """轮询一次 PikPak 扫码授权状态。"""
    headers = _build_headers(qr.identity, client_id=qr.client_id)
    payload = {
        "grant_type": _DEVICE_CODE_GRANT,
        "device_code": qr.device_code,
        "client_id": qr.client_id,
    }
    url = f"{PIKPAK_USER_HOST}/v1/auth/token"
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        logger.debug(f"[JavUID·PikPak] 扫码轮询瞬时网络错误: {exc}")
        return PikPakPollResult(state="pending")

    data = _parse_json_dict(resp.content)
    if resp.status_code == 200 and data is not None:
        token = _parse_token_payload(data)
        if token is None:
            return PikPakPollResult(state="error", message="登录响应缺少有效令牌")
        return PikPakPollResult(state="confirmed", token=token)

    error_name, error_code, message = _extract_error_message(data, resp.status_code)
    if error_name == "authorization_pending" or error_code == 4050:
        if data is not None and _extract_pending_state(data) == "WAITING_CONSENT":
            return PikPakPollResult(state="scanned", message="已扫码，等待手机端确认")
        return PikPakPollResult(state="pending")
    if error_name == "slow_down":
        return PikPakPollResult(state="slow_down")
    if error_name == "expired_token":
        return PikPakPollResult(state="expired", message="二维码已过期")
    if error_name == "access_denied":
        return PikPakPollResult(state="denied", message="您已在手机端取消授权")
    return PikPakPollResult(state="error", message=message)


async def fetch_pikpak_user_account(
    access_token: str,
    identity: PikPakDeviceIdentity,
    *,
    client_id: str = PIKPAK_WEB_CLIENT_ID,
    proxy: str,
    timeout: float,
) -> str:
    """拉取已登录 PikPak 用户的脱敏展示账号名。"""
    headers = _build_headers(
        identity,
        client_id=client_id,
        client_version=PIKPAK_WEB_CLIENT_VERSION,
        access_token=access_token,
    )
    url = f"{PIKPAK_USER_HOST}/v1/user/me"
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.debug(f"[JavUID·PikPak] 拉取用户信息失败: {exc}")
        return "PikPak用户"

    data = _parse_json_dict(resp.content)
    if resp.status_code != 200 or data is None:
        return "PikPak用户"

    raw_account = _str_field(data, "email") or _str_field(data, "name")
    if not raw_account:
        return "PikPak用户"
    return mask_account(raw_account)


async def refresh_pikpak_token(
    *,
    refresh_token: str,
    identity: PikPakDeviceIdentity,
    client_id: str = PIKPAK_WEB_CLIENT_ID,
    proxy: str,
    timeout: float,
) -> PikPakTokenPayload | PikPakAPIError | str:
    """使用 refresh_token 向 PikPak 续期并轮换新令牌。"""
    headers = _build_headers(identity, client_id=client_id)
    payload = {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    url = f"{PIKPAK_USER_HOST}/v1/auth/token"
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·PikPak] 令牌续期网络失败: {exc}")
        return "PikPak 令牌续期网络异常，请稍后重试。"

    data = _parse_json_dict(resp.content)
    if resp.status_code == 200 and data is not None:
        token = _parse_token_payload(data, fallback_refresh_token=refresh_token)
        if token is not None:
            return token
        return "PikPak 续期响应缺少有效访问令牌"

    error_name, error_code, message = _extract_error_message(data, resp.status_code)
    invalid_session = (
        resp.status_code in (400, 401) or error_name in _INVALID_REFRESH_ERRORS or error_code in _INVALID_REFRESH_CODES
    )
    return PikPakAPIError(
        status_code=resp.status_code,
        error=error_name,
        error_code=error_code,
        message=message,
        invalid_session=invalid_session,
    )


async def init_web_captcha_token(
    *,
    action: str,
    user_id: str,
    identity: PikPakDeviceIdentity,
    access_token: str = "",
    client_id: str = PIKPAK_WEB_CLIENT_ID,
    proxy: str,
    timeout: float,
) -> PikPakCaptchaResult | str:
    """按 PikPak Web 协议申请接口级 x-captcha-token（供网盘接口风控续签）。"""
    timestamp_ms = str(int(time.time() * 1000))
    captcha_sign = compute_web_captcha_sign(identity.device_id, timestamp_ms, client_id=client_id)
    headers = _build_headers(
        identity,
        client_id=client_id,
        client_version=PIKPAK_WEB_CLIENT_VERSION,
        access_token=access_token,
    )
    payload: dict[str, object] = {
        "client_id": client_id,
        "action": action,
        "device_id": identity.device_id,
        "meta": {
            "captcha_sign": captcha_sign,
            "client_version": PIKPAK_WEB_CLIENT_VERSION,
            "package_name": PIKPAK_WEB_PACKAGE_NAME,
            "user_id": user_id,
            "timestamp": timestamp_ms,
        },
    }
    url = f"{PIKPAK_USER_HOST}/v1/shield/captcha/init"
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·PikPak] 申请风控令牌网络失败: {exc}")
        return "申请 PikPak 风控令牌网络失败，请稍后重试。"

    data = _parse_json_dict(resp.content)
    if resp.status_code != 200 or data is None:
        _, error_code, message = _extract_error_message(data, resp.status_code)
        code_hint = f" (code={error_code})" if error_code else ""
        return f"申请 PikPak 风控令牌失败：{message}{code_hint}"

    verify_url = _str_field(data, "url")
    if verify_url:
        logger.warning(f"[JavUID·PikPak] 触发人机验证 verify_url={verify_url}")
        return "PikPak 触发人机验证，暂时无法自动完成，请稍后重试或联系管理员。"

    captcha_token = _str_field(data, "captcha_token")
    if not captcha_token:
        return "PikPak 返回空的风控令牌"
    expires_in = _int_field(data, "expires_in", 300)
    if expires_in <= 0:
        expires_in = 300
    return PikPakCaptchaResult(
        captcha_token=captcha_token,
        expires_at=int(time.time()) + expires_in,
    )
