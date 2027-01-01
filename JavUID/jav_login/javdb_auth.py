from __future__ import annotations

import json
import time
from dataclasses import field, dataclass

import httpx
from bs4 import Tag, BeautifulSoup

from gsuid_core.logger import logger

DEFAULT_JAVDB_BASE_URL = "https://javdb.com"
DEFAULT_JAVDB_LOCALE = "zh-CN"

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BASE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


@dataclass
class JavDBSessionDraft:
    """一次未完成的 JavDB 登录会话草稿（保存 CSRF 与动态刷新的会话 Cookie）。"""

    base_url: str
    csrf_token: str
    cookies: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class JavDBLoginResult:
    """登录成功或 Cookie 校验通过后的结果（仅包含脱敏账号与持久化 Cookie）。"""

    account: str
    cookie: str


def normalize_base_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_JAVDB_BASE_URL
    if not cleaned.startswith(("http://", "https://")):
        cleaned = f"https://{cleaned}"
    return cleaned


def mask_account(raw: str) -> str:
    """对邮箱或用户名做脱敏，用于展示和日志。"""
    cleaned = raw.strip()
    if not cleaned:
        return "JavDB用户"
    if "@" in cleaned:
        local, domain = cleaned.split("@", 1)
        head = local[:2] if len(local) >= 2 else local[:1]
        return f"{head}***@{domain}"
    if len(cleaned) <= 3:
        return f"{cleaned[:1]}***"
    return f"{cleaned[:2]}***{cleaned[-1:]}"


def parse_cookie_string(raw_cookie: str) -> dict[str, str]:
    """将浏览器复制的 Cookie 文本或裸 _jdb_session 值归一为键值字典。"""
    cleaned = raw_cookie.strip()
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[7:].strip()
    if not cleaned:
        return {}
    if "=" not in cleaned and ";" not in cleaned:
        return {"_jdb_session": cleaned}
    cookies: dict[str, str] = {}
    for segment in cleaned.split(";"):
        part = segment.strip()
        if not part or "=" not in part:
            continue
        key, val = part.split("=", 1)
        k = key.strip()
        v = val.strip()
        if k and v:
            cookies[k] = v
    return cookies


def format_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


def _merge_response_cookies(target: dict[str, str], resp: httpx.Response) -> None:
    """从响应及其重定向链的 CookieJar 合并最新 Cookie，避免无域重复导致 CookieConflict。"""
    for past in resp.history:
        for cookie in past.cookies.jar:
            if cookie.name and cookie.value is not None:
                target[cookie.name] = cookie.value
    for cookie in resp.cookies.jar:
        if cookie.name and cookie.value is not None:
            target[cookie.name] = cookie.value


def _build_headers(
    extra: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = dict(_BASE_HEADERS)
    if extra is not None:
        headers.update(extra)
    if cookies:
        cookie_str = format_cookie_header(cookies)
        if cookie_str:
            headers["Cookie"] = cookie_str
    return headers


def _build_client(proxy: str, timeout: float) -> httpx.AsyncClient:
    cleaned_proxy = proxy.strip()
    return httpx.AsyncClient(
        http2=True,
        headers=_BASE_HEADERS,
        proxy=cleaned_proxy if cleaned_proxy else None,
        follow_redirects=True,
        timeout=timeout,
    )


def _check_blocked_html(text: str) -> str | None:
    if "Just a moment" in text or "cf-turnstile" in text or "Cloudflare" in text:
        logger.warning("[JavUID·登录] 访问 JavDB 被 Cloudflare 拦截，请检查代理节点")
        return "访问 JavDB 被 Cloudflare 拦截，请稍后重试。"
    if "Due to copyright restrictions" in text:
        logger.warning("[JavUID·登录] 访问 JavDB 触发版权地区限制，请更换非日本代理节点")
        return "当前访问地区受版权限制，请稍后重试或联系管理员。"
    return None


def _extract_csrf_token(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    meta = soup.find("meta", attrs={"name": "csrf-token"})
    if isinstance(meta, Tag) and "content" in meta.attrs:
        val = meta.attrs["content"]
        if isinstance(val, str):
            return val.strip()
    return ""


_PROFILE_IGNORED_LABELS = frozenset(
    {
        "個人信息",
        "个人信息",
        "個人中心",
        "个人中心",
        "個人資料",
        "个人资料",
        "我的帳戶",
        "我的账户",
        "會員中心",
        "会员中心",
        "帳戶設定",
        "账户设置",
        "profile",
        "my account",
    }
)


def _extract_profile_account(html: str, fallback: str) -> str:
    """从 /users/profile 提取真实用户名/邮箱并脱敏；若无明确账号节点则回退至 fallback。"""
    cleaned_fallback = fallback.strip()
    if cleaned_fallback and cleaned_fallback != "Cookie账号":
        return mask_account(cleaned_fallback)

    soup = BeautifulSoup(html, "html.parser")
    for sel in (".user-name", ".navbar-item .username", 'a[href="/users/profile"]'):
        node = soup.select_one(sel)
        if node is None:
            continue
        text = " ".join(node.get_text(" ", strip=True).split())
        if text and len(text) <= 40 and "JavDB" not in text and text.lower() not in _PROFILE_IGNORED_LABELS:
            return mask_account(text)
    for sel in ('input[name="user[username]"]', 'input[name="username"]', 'input[name="email"]'):
        inp = soup.select_one(sel)
        if isinstance(inp, Tag) and "value" in inp.attrs:
            val = inp.attrs["value"]
            if isinstance(val, str) and val.strip():
                return mask_account(val)
    return cleaned_fallback or "JavDB用户"


def _decode_signin_error(payload: dict[str, object]) -> str:
    if "errors" in payload:
        errors = payload["errors"]
        if isinstance(errors, dict):
            messages: list[str] = []
            for val in errors.values():
                if isinstance(val, str) and val.strip():
                    messages.append(val.strip())
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            messages.append(item.strip())
            if messages:
                return "；".join(messages)
    if "message" in payload:
        msg = payload["message"]
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    if "code" in payload and payload["code"] == "session_expired":
        return "JavDB 登录会话已过期，请刷新验证码后重试"
    return "登录失败，请检查账号、密码或验证码"


async def init_login_session(
    *,
    base_url: str,
    proxy: str = "",
    timeout: float = 30.0,
) -> JavDBSessionDraft | str:
    """请求 JavDB /login 获取初始 _jdb_session 与 CSRF Token。"""
    root = normalize_base_url(base_url)
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.get(f"{root}/login?locale={DEFAULT_JAVDB_LOCALE}")
            if resp.status_code != 200:
                return f"无法打开 JavDB 登录页（HTTP {resp.status_code}）"
            blocked = _check_blocked_html(resp.text)
            if blocked is not None:
                return blocked
            csrf_token = _extract_csrf_token(resp.text)
            if not csrf_token:
                return "未能在 JavDB 登录页解析到 CSRF Token"
            cookies: dict[str, str] = {}
            _merge_response_cookies(cookies, resp)
            return JavDBSessionDraft(base_url=root, csrf_token=csrf_token, cookies=cookies)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·登录] 初始化 JavDB 登录页失败: {exc}")
        return "连接 JavDB 失败，请稍后重试。"


async def fetch_captcha_image(
    draft: JavDBSessionDraft,
    *,
    proxy: str = "",
    timeout: float = 20.0,
) -> tuple[bytes, str] | str:
    """使用同一登录会话拉取 RuCaptcha 图形验证码，并同步更新 _rucaptcha_session_id 与 _jdb_session。"""
    ts = int(time.time() * 1000)
    url = f"{draft.base_url}/rucaptcha/?t={ts}"
    headers = _build_headers(
        {
            "Referer": f"{draft.base_url}/login",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
        cookies=draft.cookies,
    )
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200 or not resp.content:
                return f"获取验证码图片失败（HTTP {resp.status_code}）"
            _merge_response_cookies(draft.cookies, resp)
            content_type = resp.headers["content-type"] if "content-type" in resp.headers else "image/gif"
            media_type = content_type.split(";", 1)[0].strip() or "image/gif"
            return resp.content, media_type
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·登录] 拉取 JavDB 验证码失败: {exc}")
        return "拉取验证码失败，请稍后重试。"


async def _verify_session_cookies(
    base_url: str,
    cookies: dict[str, str],
    *,
    fallback_account: str,
    proxy: str,
    timeout: float,
) -> JavDBLoginResult | str:
    """访问 /users/profile 校验登录态是否生效（未登录会返回 openAuthModal 脚本）。"""
    root = normalize_base_url(base_url)
    headers = _build_headers({"Referer": f"{root}/"}, cookies=cookies)
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.get(f"{root}/users/profile?locale={DEFAULT_JAVDB_LOCALE}", headers=headers)
            if resp.status_code != 200:
                return f"校验登录态失败（HTTP {resp.status_code}）"
            text = resp.text
            blocked = _check_blocked_html(text)
            if blocked is not None:
                return blocked
            if "openAuthModal" in text or 'window.location.href="/login"' in text or "/login" in str(resp.url):
                return "登录态未生效或 Cookie 已失效"
            merged = dict(cookies)
            _merge_response_cookies(merged, resp)
            cookie_str = format_cookie_header(merged)
            if "_jdb_session" not in merged:
                return "登录成功但未获取到 _jdb_session Cookie"
            account = _extract_profile_account(text, fallback_account)
            return JavDBLoginResult(account=account, cookie=cookie_str)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·登录] 校验 JavDB 登录态失败: {exc}")
        return "校验登录态失败，请稍后重试。"


async def submit_password_login(
    draft: JavDBSessionDraft,
    *,
    email: str,
    password: str,
    captcha: str,
    proxy: str = "",
    timeout: float = 30.0,
) -> JavDBLoginResult | str:
    """提交账号密码 + 图形验证码至 /auth/signin，并回写已登录 Cookie。"""
    headers = _build_headers(
        {
            "X-CSRF-Token": draft.csrf_token,
            "Accept": "application/json",
            "Origin": draft.base_url,
            "Referer": f"{draft.base_url}/login",
        },
        cookies=draft.cookies,
    )
    form_fields = {
        "page": (None, "1"),
        "email": (None, email.strip()),
        "password": (None, password),
        "_rucaptcha": (None, captcha.strip()),
        "remember": (None, "1"),
    }
    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.post(
                f"{draft.base_url}/auth/signin",
                files=form_fields,
                headers=headers,
            )
            _merge_response_cookies(draft.cookies, resp)
            try:
                parsed: object = resp.json()
            except json.JSONDecodeError:
                blocked = _check_blocked_html(resp.text)
                if blocked is not None:
                    return blocked
                return f"JavDB 返回非 JSON 响应（HTTP {resp.status_code}）"
            if not isinstance(parsed, dict):
                return f"JavDB 登录响应格式异常（HTTP {resp.status_code}）"
            payload: dict[str, object] = {}
            for k, v in parsed.items():
                if isinstance(k, str):
                    payload[k] = v
            if "ok" not in payload or payload["ok"] is not True:
                return _decode_signin_error(payload)
            merged_cookies = dict(draft.cookies)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·登录] 提交 JavDB 登录失败: {exc}")
        return "提交登录请求失败，请稍后重试。"

    return await _verify_session_cookies(
        draft.base_url,
        merged_cookies,
        fallback_account=email,
        proxy=proxy,
        timeout=timeout,
    )


async def verify_cookie_login(
    *,
    base_url: str,
    raw_cookie: str,
    proxy: str = "",
    timeout: float = 30.0,
) -> JavDBLoginResult | str:
    """校验用户手动导入的 JavDB Cookie 并返回标准化持久化 Cookie。"""
    cookies = parse_cookie_string(raw_cookie)
    if "_jdb_session" not in cookies:
        return "Cookie 中缺少 _jdb_session 字段，请复制完整的 JavDB Cookie 或 _jdb_session 值"
    return await _verify_session_cookies(
        base_url,
        cookies,
        fallback_account="Cookie账号",
        proxy=proxy,
        timeout=timeout,
    )
