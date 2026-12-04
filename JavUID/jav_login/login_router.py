from __future__ import annotations

import time

from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel
from starlette.responses import Response, HTMLResponse, JSONResponse

from gsuid_core.logger import logger
from gsuid_core.webconsole.app_app import app

from .javdb_auth import (
    init_login_session,
    fetch_captcha_image,
    verify_cookie_login,
    submit_password_login,
)
from .login_service import (
    LOGIN_CACHE,
    MAX_FAIL_ATTEMPTS,
    CAPTCHA_COOLDOWN_SEC,
    JavLoginState,
    read_login_config,
)
from ..utils.database.models import JavDBUser
from ..utils.resource.RESOURCE_PATH import TEMPLATE_PATH

_templates = Environment(
    loader=FileSystemLoader(str(TEMPLATE_PATH)),
    autoescape=True,
)


class _PasswordLoginPayload(BaseModel):
    auth: str
    email: str
    password: str
    captcha: str


class _CookieLoginPayload(BaseModel):
    auth: str
    cookie: str


def _json_error(
    msg: str,
    *,
    status_code: int = 400,
    refresh_captcha: bool = False,
    expired: bool = False,
) -> JSONResponse:
    return JSONResponse(
        {
            "status": 1,
            "ok": False,
            "msg": msg,
            "refresh_captcha": refresh_captcha,
            "expired": expired,
        },
        status_code=status_code,
    )


def _record_failure(auth_token: str, state: JavLoginState, reason: str, *, refresh_captcha: bool) -> JSONResponse:
    state.fail_count += 1
    if state.fail_count >= MAX_FAIL_ATTEMPTS:
        state.phase = "failed"
        state.error_msg = "登录失败次数过多，会话已作废，请重新发送 jav登录"
        return _json_error(state.error_msg, status_code=429, expired=True)
    remain = MAX_FAIL_ATTEMPTS - state.fail_count
    return _json_error(f"{reason}（还可重试 {remain} 次）", refresh_captcha=refresh_captcha)


@app.get("/javuid/i/{auth_token}")
async def jav_login_page(auth_token: str) -> HTMLResponse:
    state = LOGIN_CACHE.get(auth_token)
    template = _templates.get_template("jav_login.html")
    if state is None or state.phase != "init":
        return HTMLResponse(
            template.render(auth="", user_id="", expired=True),
            headers={"Cache-Control": "no-store"},
        )
    return HTMLResponse(
        template.render(auth=auth_token, user_id=state.user_id, expired=False),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/javuid/login/captcha/{auth_token}")
async def jav_login_captcha(auth_token: str) -> Response:
    state = LOGIN_CACHE.get(auth_token)
    if state is None or state.phase != "init":
        return _json_error("登录会话已失效，请回到聊天重新发送 jav登录", status_code=404, expired=True)

    async with state.lock:
        now = time.monotonic()
        if state.last_captcha_ts > 0 and now - state.last_captcha_ts < CAPTCHA_COOLDOWN_SEC:
            return _json_error("刷新验证码过于频繁，请稍候再试", status_code=429)

        proxy, base_url, timeout, _ = read_login_config()
        if state.draft is None:
            draft_or_err = await init_login_session(base_url=base_url, proxy=proxy, timeout=timeout)
            if isinstance(draft_or_err, str):
                return _json_error(draft_or_err, status_code=502)
            state.draft = draft_or_err

        img_or_err = await fetch_captcha_image(state.draft, proxy=proxy, timeout=timeout)
        if isinstance(img_or_err, str):
            state.draft = None
            return _json_error(img_or_err, status_code=502)

        state.last_captcha_ts = time.monotonic()
        img_bytes, media_type = img_or_err
        return Response(
            content=img_bytes,
            media_type=media_type,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )


@app.post("/api/javuid/login/submit")
async def jav_login_submit(payload: _PasswordLoginPayload) -> JSONResponse:
    state = LOGIN_CACHE.get(payload.auth)
    if state is None or state.phase != "init":
        return _json_error("登录会话已超时或失效，请重新发送 jav登录", status_code=404, expired=True)

    email = payload.email.strip()
    password = payload.password
    captcha = payload.captcha.strip()
    if not email or not password:
        return _json_error("请输入用户名/邮箱与密码")
    if not captcha or not captcha.isalpha() or len(captcha) > 6:
        return _json_error("请输入正确的英文字母图形验证码")

    async with state.lock:
        if state.phase != "init":
            return _json_error("该登录链接已使用，请勿重复提交", expired=True)
        if state.draft is None:
            return _json_error("验证码会话未就绪，请先刷新验证码", refresh_captcha=True)

        proxy, _, timeout, _ = read_login_config()
        result = await submit_password_login(
            state.draft,
            email=email,
            password=password,
            captcha=captcha,
            proxy=proxy,
            timeout=timeout,
        )
        if isinstance(result, str):
            # JavDB 校验失败后验证码即失效，重置冷却允许前端立刻刷新新图
            state.last_captcha_ts = 0.0
            logger.warning(f"[JavUID·登录] 密码登录失败 user_id={state.user_id}: {result}")
            return _record_failure(payload.auth, state, result, refresh_captcha=True)

        await JavDBUser.upsert_session(
            user_id=state.user_id,
            bot_id=state.bot_id,
            account=result.account,
            cookie=result.cookie,
            status="valid",
        )
        state.account = result.account
        state.draft = None
        state.phase = "done"
        logger.info(f"[JavUID·登录] 账号密码登录并落库成功 user_id={state.user_id} account={result.account}")
        return JSONResponse(
            {
                "status": 0,
                "ok": True,
                "msg": f"登录成功！已保存账号 {result.account} 的登录态。",
                "data": {"account": result.account},
            }
        )


@app.post("/api/javuid/login/cookie")
async def jav_login_cookie(payload: _CookieLoginPayload) -> JSONResponse:
    state = LOGIN_CACHE.get(payload.auth)
    if state is None or state.phase != "init":
        return _json_error("登录会话已超时或失效，请重新发送 jav登录", status_code=404, expired=True)

    raw_cookie = payload.cookie.strip()
    if not raw_cookie:
        return _json_error("请粘贴 JavDB Cookie 或 _jdb_session 值")

    async with state.lock:
        if state.phase != "init":
            return _json_error("该登录链接已使用，请勿重复提交", expired=True)

        proxy, base_url, timeout, _ = read_login_config()
        result = await verify_cookie_login(
            base_url=base_url,
            raw_cookie=raw_cookie,
            proxy=proxy,
            timeout=timeout,
        )
        if isinstance(result, str):
            logger.warning(f"[JavUID·登录] Cookie 导入校验失败 user_id={state.user_id}: {result}")
            return _record_failure(payload.auth, state, result, refresh_captcha=False)

        await JavDBUser.upsert_session(
            user_id=state.user_id,
            bot_id=state.bot_id,
            account=result.account,
            cookie=result.cookie,
            status="valid",
        )
        state.account = result.account
        state.draft = None
        state.phase = "done"
        logger.info(f"[JavUID·登录] Cookie 导入并落库成功 user_id={state.user_id} account={result.account}")
        return JSONResponse(
            {
                "status": 0,
                "ok": True,
                "msg": f"Cookie 校验通过！已保存账号 {result.account} 的登录态。",
                "data": {"account": result.account},
            }
        )
