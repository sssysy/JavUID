"""whos.tv 专用 Playwright 浏览器会话，用于尝试通过 Cloudflare 质询。

先由真实 Chromium 打开站点、自动解出 CF 挑战，再在页面内 `fetch` 发起业务请求，
复用浏览器 Cookie 与指纹。浏览器复用并带空闲/用量回收，空闲回收阈值对齐
XutheringWavesUID / EndUID 的 render_utils 实现。
"""

from __future__ import annotations

import json
import time
import base64
import asyncio
from typing import TypedDict
from contextlib import suppress
from dataclasses import dataclass
from urllib.parse import urlsplit, urlencode

from playwright.async_api import (
    Page,
    Error as PlaywrightError,
    Browser,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    ProxySettings,
    BrowserContext,
    async_playwright,
)

from gsuid_core.logger import logger

WHOS_ORIGIN = "https://whos.tv"

_BROWSER_IDLE_TTL = 3600.0
_MAX_BROWSER_USES = 1000
_CHALLENGE_WAIT_SEC = 25.0
_CHALLENGE_POLL_SEC = 0.7
_LAUNCH_ARGS = ["--no-sandbox", "--disable-setuid-sandbox", "--disable-gpu"]

_FETCH_JS = """
async (args) => {
    const opts = { method: args.method, headers: args.headers || {}, credentials: 'include' };
    if (args.file_b64) {
        const bin = atob(args.file_b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        const fd = new FormData();
        fd.append(args.file_field, new Blob([bytes], { type: args.file_mime }), args.file_name);
        opts.body = fd;
    } else if (args.body) {
        opts.body = args.body;
    }
    const resp = await fetch(args.url, opts);
    const ct = resp.headers.get('content-type') || '';
    const text = await resp.text();
    return { status: resp.status, ct: ct, text: text };
}
"""

_BYTES_JS = """
async (url) => {
    const resp = await fetch(url, { credentials: 'include' });
    const buf = await resp.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = '';
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    const ct = resp.headers.get('content-type') || '';
    return { status: resp.status, ct: ct, b64: btoa(binary) };
}
"""


@dataclass(frozen=True)
class BrowserFetchResponse:
    status: int
    content_type: str
    text: str


@dataclass(frozen=True)
class BrowserUpload:
    field: str
    filename: str
    content: bytes
    mime: str


class _FetchArgs(TypedDict):
    url: str
    method: str
    headers: dict[str, str]
    body: str
    file_b64: str
    file_name: str
    file_mime: str
    file_field: str


def _proxy_to_settings(proxy: str) -> ProxySettings | None:
    cleaned = proxy.strip()
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if not parts.scheme or not parts.hostname:
        return None
    server = f"{parts.scheme}://{parts.hostname}"
    if parts.port is not None:
        server = f"{server}:{parts.port}"
    settings: ProxySettings = {"server": server}
    if parts.username:
        settings["username"] = parts.username
    if parts.password:
        settings["password"] = parts.password
    return settings


class _WhosBrowserSession:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._proxy_key = ""
        self._uses = 0
        self._last_used = 0.0

    async def _reset_browser(self) -> None:
        page, context, browser = self._page, self._context, self._browser
        self._page = None
        self._context = None
        self._browser = None
        if page is not None:
            with suppress(PlaywrightError):
                await page.close()
        if context is not None:
            with suppress(PlaywrightError):
                await context.close()
        if browser is not None:
            with suppress(PlaywrightError):
                await browser.close()

    def _needs_restart(self, proxy_key: str, now: float) -> bool:
        if self._browser is None or not self._browser.is_connected():
            return True
        if self._proxy_key != proxy_key:
            return True
        if self._uses >= _MAX_BROWSER_USES:
            return True
        return self._last_used > 0.0 and now - self._last_used > _BROWSER_IDLE_TTL

    async def _wait_challenge(self, page: Page) -> None:
        deadline = time.monotonic() + _CHALLENGE_WAIT_SEC
        while time.monotonic() < deadline:
            title = await page.title()
            if "just a moment" not in title.strip().lower():
                return
            await asyncio.sleep(_CHALLENGE_POLL_SEC)

    async def _ensure_page(self, proxy: str) -> Page:
        now = time.monotonic()
        proxy_key = proxy.strip()
        if self._needs_restart(proxy_key, now):
            await self._reset_browser()
            if self._pw is None:
                self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=True, args=_LAUNCH_ARGS)
            self._context = await self._browser.new_context(proxy=_proxy_to_settings(proxy))
            self._page = await self._context.new_page()
            self._proxy_key = proxy_key
            self._uses = 0
            await self._page.goto(f"{WHOS_ORIGIN}/", wait_until="domcontentloaded", timeout=45000)
            await self._wait_challenge(self._page)
        page = self._page
        if page is None:
            raise PlaywrightError("浏览器页面未初始化")
        self._last_used = now
        return page

    async def request(
        self,
        method: str,
        url: str,
        *,
        proxy: str,
        headers: dict[str, str] | None,
        params: dict[str, str] | None,
        json_body: dict[str, str] | None,
        upload: BrowserUpload | None,
        timeout_sec: float,
    ) -> BrowserFetchResponse | str:
        target = url
        if params:
            separator = "&" if "?" in target else "?"
            target = f"{target}{separator}{urlencode(params)}"

        merged_headers: dict[str, str] = dict(headers) if headers else {}
        body_text = ""
        if json_body is not None:
            body_text = json.dumps(json_body, ensure_ascii=False)
            if "Content-Type" not in merged_headers:
                merged_headers["Content-Type"] = "application/json"

        file_b64 = ""
        file_name = ""
        file_mime = ""
        file_field = ""
        if upload is not None:
            file_b64 = base64.b64encode(upload.content).decode("ascii")
            file_name = upload.filename
            file_mime = upload.mime
            file_field = upload.field

        args: _FetchArgs = {
            "url": target,
            "method": method,
            "headers": merged_headers,
            "body": body_text,
            "file_b64": file_b64,
            "file_name": file_name,
            "file_mime": file_mime,
            "file_field": file_field,
        }

        raw: object = None
        async with self._lock:
            try:
                page = await self._ensure_page(proxy)
                raw = await asyncio.wait_for(page.evaluate(_FETCH_JS, args), timeout=timeout_sec)
                self._uses += 1
                self._last_used = time.monotonic()
            except (PlaywrightError, PlaywrightTimeoutError, asyncio.TimeoutError) as exc:
                await self._reset_browser()
                logger.warning(f"[JavUID·CF] 浏览器请求失败 {url}: {exc}")
                return f"Playwright 浏览器请求失败：{exc}"
        return _parse_fetch_result(raw)

    async def fetch_bytes(self, url: str, *, proxy: str, timeout_sec: float) -> bytes | None:
        raw: object = None
        async with self._lock:
            try:
                page = await self._ensure_page(proxy)
                raw = await asyncio.wait_for(page.evaluate(_BYTES_JS, url), timeout=timeout_sec)
                self._uses += 1
                self._last_used = time.monotonic()
            except (PlaywrightError, PlaywrightTimeoutError, asyncio.TimeoutError) as exc:
                await self._reset_browser()
                logger.warning(f"[JavUID·CF] 浏览器下载图片失败 {url}: {exc}")
                return None
        if not isinstance(raw, dict):
            return None
        status_val = raw["status"] if "status" in raw else None
        b64_val = raw["b64"] if "b64" in raw else ""
        if status_val != 200 or not isinstance(b64_val, str) or not b64_val:
            return None
        with suppress(ValueError):
            return base64.b64decode(b64_val)
        return None

    async def close(self) -> None:
        async with self._lock:
            await self._reset_browser()
            pw = self._pw
            self._pw = None
            if pw is not None:
                with suppress(PlaywrightError):
                    await pw.stop()


def _parse_fetch_result(raw: object) -> BrowserFetchResponse | str:
    if not isinstance(raw, dict):
        return "Playwright 浏览器返回格式异常"
    status_val = raw["status"] if "status" in raw else None
    ct_val = raw["ct"] if "ct" in raw else ""
    text_val = raw["text"] if "text" in raw else ""
    if not isinstance(status_val, int):
        return "Playwright 浏览器返回缺少状态码"
    content_type = ct_val if isinstance(ct_val, str) else ""
    text = text_val if isinstance(text_val, str) else ""
    return BrowserFetchResponse(status=status_val, content_type=content_type, text=text)


_SESSION = _WhosBrowserSession()


async def browser_request(
    method: str,
    url: str,
    *,
    proxy: str = "",
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    json_body: dict[str, str] | None = None,
    upload: BrowserUpload | None = None,
    timeout_sec: float = 60.0,
) -> BrowserFetchResponse | str:
    return await _SESSION.request(
        method,
        url,
        proxy=proxy,
        headers=headers,
        params=params,
        json_body=json_body,
        upload=upload,
        timeout_sec=timeout_sec,
    )


async def browser_fetch_bytes(url: str, *, proxy: str = "", timeout_sec: float = 30.0) -> bytes | None:
    return await _SESSION.fetch_bytes(url, proxy=proxy, timeout_sec=timeout_sec)


async def close_browser() -> None:
    await _SESSION.close()
