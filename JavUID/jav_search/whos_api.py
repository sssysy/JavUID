from __future__ import annotations

import io
import re
import json
import asyncio
from typing import Any, cast
from dataclasses import dataclass
from urllib.parse import urljoin

import httpx
from bs4 import Tag, BeautifulSoup
from PIL import Image, ImageOps, UnidentifiedImageError
from curl_cffi import CurlMime, CurlError
from curl_cffi.requests import (
    Response as CurlResponse,
    BrowserType,
    AsyncSession,
    RequestsError,
)

from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.utils.image.image_io import sniff_image_mime

WHOS_BASE_URL = "https://whos.tv"
WHOS_UPLOAD_URL = f"{WHOS_BASE_URL}/api/upload-image-v2"
WHOS_SEARCH_URL = f"{WHOS_BASE_URL}/upload-search-v2"
WHOS_SEARCH_INFO_URL = f"{WHOS_BASE_URL}/search-info"

DEFAULT_WHOS_FINGERPRINT = "chrome136"
WHOS_FINGERPRINTS: tuple[str, ...] = (
    "chrome136",
    "chrome131",
    "chrome124",
    "chrome120",
    "safari17_0",
    "firefox133",
    "chrome116",
    "chrome110",
)
_SUPPORTED_BROWSER_TYPES: frozenset[str] = frozenset(item.value for item in BrowserType)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TARGET_HEIGHT = 224
_MAX_UPLOAD_BYTES = 5 * 1024 * 1024
_POLL_INTERVAL_SEC = 0.8
_MAX_POLL_ATTEMPTS = 25
_SIMILARITY_RE = re.compile(r"\d+(?:\.\d+)?%")
_VIDEO_SLUG_RE = re.compile(r"/videos/([^/?#]+)")


@dataclass(frozen=True)
class WhosMatchItem:
    code: str
    similarity: str
    detail_url: str
    cover_url: str = ""
    frame_url: str = ""
    title: str = ""
    timestamp: str = ""


@dataclass(frozen=True)
class WhosSearchResult:
    result_url: str
    items: list[WhosMatchItem]
    total_count: int


def decode_cover_src(hex_str: str) -> str:
    """解码 whos.tv 封面的单字节 XOR 混淆地址（末尾 1 字节为密钥）。"""
    cleaned = hex_str.strip()
    if len(cleaned) < 4 or len(cleaned) % 2 != 0:
        return ""
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError:
        return ""
    key = raw[-1]
    try:
        decoded = bytes(b ^ key for b in raw[:-1]).decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return decoded if decoded.startswith(("http://", "https://")) else ""


def _prepare_upload_image_sync(image_bytes: bytes) -> tuple[bytes, str, str]:
    """按 whos.tv 前端规范缩放到高度 224px 并编码为 JPEG/PNG。"""
    mime = sniff_image_mime(image_bytes)
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            img = ImageOps.exif_transpose(opened)
            w, h = img.size
            if h > _TARGET_HEIGHT and w > 0:
                scale = _TARGET_HEIGHT / float(h)
                new_w = max(1, round(w * scale))
                img = img.resize((new_w, _TARGET_HEIGHT), Image.Resampling.LANCZOS)
            rgb = img if img.mode == "RGB" else img.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92, optimize=True)
            data = buf.getvalue()
            if len(data) <= _MAX_UPLOAD_BYTES:
                return data, "query.jpg", "image/jpeg"
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=75, optimize=True)
            return buf.getvalue(), "query.jpg", "image/jpeg"
    except (UnidentifiedImageError, OSError, ValueError):
        fallback_mime = mime or "image/jpeg"
        ext = "png" if fallback_mime == "image/png" else "jpg"
        return image_bytes, f"query.{ext}", fallback_mime


@to_thread
def prepare_upload_image(image_bytes: bytes) -> tuple[bytes, str, str]:
    return _prepare_upload_image_sync(image_bytes)


def _str_attr(tag: Tag, name: str) -> str:
    if name not in tag.attrs:
        return ""
    val = tag.attrs[name]
    return val if isinstance(val, str) else ""


def _find_card_container(cover_div: Tag) -> Tag:
    """从封面节点向上查找单条影片卡片根节点。"""
    current: Tag = cover_div
    for _ in range(6):
        parent = current.parent
        if not isinstance(parent, Tag):
            break
        current = parent
        if current.select_one('a[href^="/frames/"]') is not None:
            return current
        if len(current.select('a[href^="/videos/"]')) >= 2:
            return current
    return current


def _extract_code_from_card(card: Tag, video_href: str) -> str:
    for link in card.select('a[href^="/videos/"]'):
        primary = link.select_one("span.text-primary")
        if primary is not None:
            code_text = primary.get_text(strip=True)
            if code_text:
                return code_text
    matched = _VIDEO_SLUG_RE.search(video_href)
    if matched is not None:
        return matched.group(1).upper()
    return "未知番号"


def _extract_title_from_card(cover_div: Tag, card: Tag, code: str) -> str:
    alt = _str_attr(cover_div, "alt").strip()
    if alt:
        return alt
    for link in card.select('a[href^="/videos/"]'):
        text = " ".join(link.get_text(" ", strip=True).split())
        if text and text != code and not _SIMILARITY_RE.fullmatch(text):
            return text
    return ""


def _parse_json_ld_fallback(soup: BeautifulSoup) -> list[WhosMatchItem]:
    items: list[WhosMatchItem] = []
    seen_urls: set[str] = set()
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_text = script.string
        if not isinstance(raw_text, str) or not raw_text.strip():
            continue
        try:
            parsed: object = json.loads(raw_text)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict) or "mainEntity" not in parsed:
            continue
        entities: object = parsed["mainEntity"]
        if not isinstance(entities, list):
            continue
        for entry in entities:
            if not isinstance(entry, dict):
                continue
            raw_url: object = entry["url"] if "url" in entry else ""
            raw_name: object = entry["name"] if "name" in entry else ""
            raw_img: object = entry["contentUrl"] if "contentUrl" in entry else ""
            if not isinstance(raw_url, str) or not raw_url:
                continue
            slug_match = _VIDEO_SLUG_RE.search(raw_url)
            slug = slug_match.group(1) if slug_match is not None else ""
            detail_url = f"{WHOS_BASE_URL}/videos/{slug}" if slug else raw_url
            if detail_url in seen_urls:
                continue
            seen_urls.add(detail_url)
            code = slug.upper() if slug else "未知番号"
            title = raw_name if isinstance(raw_name, str) else ""
            frame_url = raw_img if isinstance(raw_img, str) else ""
            items.append(
                WhosMatchItem(
                    code=code,
                    similarity="未知",
                    detail_url=detail_url,
                    frame_url=frame_url,
                    title=title,
                )
            )
    return items


def _select_result_scope(soup: BeautifulSoup) -> Tag | BeautifulSoup:
    """定位结果列表单端容器，避开 header 的移动端菜单以及双端重复渲染。"""
    main_tag = soup.find("main")
    root: Tag | BeautifulSoup = main_tag if isinstance(main_tag, Tag) else soup
    for candidate in root.select("div.lg\\:hidden"):
        if candidate.select_one("[data-cover-src]") is not None:
            return candidate
    return root


def parse_search_result_html(html: str, result_url: str) -> WhosSearchResult:
    """解析 whos.tv 搜图结果页 HTML（自动避开双端重复渲染并解码封面）。"""
    soup = BeautifulSoup(html, "html.parser")
    scope = _select_result_scope(soup)

    items: list[WhosMatchItem] = []
    seen_urls: set[str] = set()

    for cover_div in scope.select("[data-cover-src]"):
        card = _find_card_container(cover_div)
        video_link = card.select_one('a[href^="/videos/"]')
        if video_link is None:
            continue
        video_href = _str_attr(video_link, "href")
        if not video_href:
            continue
        detail_url = urljoin(WHOS_BASE_URL, video_href)
        if detail_url in seen_urls:
            continue
        seen_urls.add(detail_url)

        sim_match = _SIMILARITY_RE.search(card.get_text(" ", strip=True))
        similarity = sim_match.group(0) if sim_match is not None else "未知"
        code = _extract_code_from_card(card, video_href)
        cover_url = decode_cover_src(_str_attr(cover_div, "data-cover-src"))
        frame_img = card.select_one("img[src]")
        frame_url = _str_attr(frame_img, "src") if frame_img is not None else ""
        title = _extract_title_from_card(cover_div, card, code)

        items.append(
            WhosMatchItem(
                code=code,
                similarity=similarity,
                detail_url=detail_url,
                cover_url=cover_url,
                frame_url=frame_url,
                title=title,
            )
        )

    if not items:
        items = _parse_json_ld_fallback(soup)

    return WhosSearchResult(
        result_url=result_url,
        items=items,
        total_count=len(items),
    )


def _parse_json_text(text: str, status_code: int) -> dict[str, object] | str:
    try:
        parsed: object = json.loads(text)
    except json.JSONDecodeError:
        return f"whos.tv 返回了非 JSON 响应（HTTP {status_code}）"
    if not isinstance(parsed, dict):
        return f"whos.tv 返回格式异常（HTTP {status_code}）"
    out: dict[str, object] = {}
    for k, v in parsed.items():
        if isinstance(k, str):
            out[k] = v
    return out


def _extract_api_data(payload: dict[str, object], action_name: str) -> dict[str, object] | str:
    code = payload["code"] if "code" in payload else None
    msg = payload["message"] if "message" in payload else ""
    msg_str = msg if isinstance(msg, str) and msg else "未知错误"
    if code != 200000:
        return f"whos.tv {action_name}失败（code={code}）：{msg_str}"
    data = payload["data"] if "data" in payload else None
    if not isinstance(data, dict):
        return f"whos.tv {action_name}响应缺少 data 字段"
    out: dict[str, object] = {}
    for k, v in data.items():
        if isinstance(k, str):
            out[k] = v
    return out


def resolve_fingerprint(impersonate: str) -> str:
    """校验并规范化 curl_cffi TLS 指纹名，不可用时回退到受支持的默认指纹。"""
    cleaned = impersonate.strip()
    if cleaned and cleaned in _SUPPORTED_BROWSER_TYPES:
        return cleaned
    if cleaned:
        logger.warning(f"[JavUID] 当前 curl_cffi 不支持指纹 {cleaned!r}，回退到默认指纹")
    for candidate in WHOS_FINGERPRINTS:
        if candidate in _SUPPORTED_BROWSER_TYPES:
            return candidate
    return "chrome"


def _build_proxies(proxy: str) -> dict[str, str] | None:
    cleaned = proxy.strip()
    if not cleaned:
        return None
    return {"http": cleaned, "https": cleaned}


def _build_whos_session(proxy: str, timeout: float, impersonate: str) -> AsyncSession:
    fp = resolve_fingerprint(impersonate)
    return AsyncSession(
        impersonate=cast(Any, fp),
        proxies=cast(Any, _build_proxies(proxy)),
        timeout=timeout,
        allow_redirects=True,
    )


def _build_client(proxy: str, timeout: float) -> httpx.AsyncClient:
    cleaned_proxy = proxy.strip()
    return httpx.AsyncClient(
        headers={"User-Agent": _USER_AGENT},
        proxy=cleaned_proxy if cleaned_proxy else None,
        follow_redirects=True,
        timeout=timeout,
    )


async def fetch_image_bytes(
    url: str,
    *,
    proxy: str = "",
    timeout: float = 20.0,
    impersonate: str = "",
) -> bytes | None:
    """异步下载远程图片字节，失败时返回 None；传入 impersonate 时走 curl_cffi 指纹会话。"""
    cleaned = url.strip()
    if not cleaned.startswith(("http://", "https://")):
        return None
    if impersonate.strip():
        try:
            async with _build_whos_session(proxy, timeout, impersonate) as session:
                resp = await session.get(cleaned)
        except (RequestsError, CurlError) as exc:
            logger.warning(f"[JavUID] 指纹模式下载图片失败 {cleaned}: {exc}")
            return None
        if resp.status_code != 200 or not resp.content:
            return None
        return resp.content

    try:
        async with _build_client(proxy, timeout) as client:
            resp = await client.get(cleaned)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID] 下载图片失败 {cleaned}: {exc}")
        return None
    if resp.status_code != 200 or not resp.content:
        return None
    return resp.content


def _format_http_error(resp: CurlResponse, action: str) -> str:
    if resp.status_code == 403:
        cf_mitigated = resp.headers.get("cf-mitigated", "")
        if cf_mitigated or "Just a moment" in resp.text or "challenges.cloudflare.com" in resp.text:
            logger.warning(
                "[JavUID] 访问 whos.tv 触发 Cloudflare 质询拦截（HTTP 403），"
                "请自备干净的家宽/住宅代理并在插件配置中填写 proxy，或尝试切换 whos_fingerprint 指纹"
            )
            return "搜图服务暂时受限（HTTP 403），请稍后再试或联系管理员。"
    return f"{action}失败（HTTP {resp.status_code}）"


async def search_image_on_whos(
    image_bytes: bytes,
    *,
    proxy: str = "",
    timeout: float = 30.0,
    impersonate: str = DEFAULT_WHOS_FINGERPRINT,
) -> WhosSearchResult | str:
    """使用 curl_cffi TLS 指纹模式调用 whos.tv V2 搜图接口（上传 -> 搜索/轮询 -> 解析结果页）。"""
    upload_bytes, filename, content_type = await prepare_upload_image(image_bytes)
    json_headers = {
        "Accept": "application/json",
        "Origin": WHOS_BASE_URL,
        "Referer": f"{WHOS_BASE_URL}/",
    }

    try:
        async with _build_whos_session(proxy, timeout, impersonate) as session:
            mp = CurlMime()
            mp.addpart(
                name="file",
                content_type=content_type,
                filename=filename,
                data=upload_bytes,
            )
            try:
                up_resp = await session.post(
                    WHOS_UPLOAD_URL,
                    multipart=mp,
                    headers=json_headers,
                )
            finally:
                mp.close()

            if up_resp.status_code != 200:
                return _format_http_error(up_resp, "图片上传")
            up_payload = _parse_json_text(up_resp.text, up_resp.status_code)
            if isinstance(up_payload, str):
                return up_payload
            up_data = _extract_api_data(up_payload, "上传图片")
            if isinstance(up_data, str):
                return up_data
            raw_path = up_data["path"] if "path" in up_data else None
            if not isinstance(raw_path, str) or not raw_path.strip():
                return "whos.tv 未返回上传图片路径"

            search_resp = await session.post(
                WHOS_SEARCH_URL,
                json={"path": raw_path},
                headers=json_headers,
            )
            if search_resp.status_code != 200:
                return _format_http_error(search_resp, "发起搜图")
            search_payload = _parse_json_text(search_resp.text, search_resp.status_code)
            if isinstance(search_payload, str):
                return search_payload
            search_data = _extract_api_data(search_payload, "发起搜图")
            if isinstance(search_data, str):
                return search_data

            # 分支 A：同步返回结果页 URL
            raw_url = search_data["url"] if "url" in search_data else None
            if isinstance(raw_url, str) and raw_url.strip():
                result_url = urljoin(WHOS_BASE_URL, raw_url.strip())
                page_resp = await session.get(result_url)
                if page_resp.status_code != 200:
                    return _format_http_error(page_resp, "拉取搜图结果页")
                return parse_search_result_html(page_resp.text, result_url)

            # 分支 B：异步任务轮询 /search-info/{id}
            data = search_data
            for _ in range(_MAX_POLL_ATTEMPTS):
                status = data["status"] if "status" in data else None
                if status == 0:
                    task_id = data["id"] if "id" in data else None
                    if not isinstance(task_id, int) or task_id < 1:
                        return "whos.tv 异步搜索任务 ID 异常"
                    await asyncio.sleep(_POLL_INTERVAL_SEC)
                    poll_resp = await session.get(
                        f"{WHOS_SEARCH_INFO_URL}/{task_id}",
                        headers={"Accept": "application/json", "Referer": f"{WHOS_BASE_URL}/"},
                    )
                    if poll_resp.status_code != 200:
                        return _format_http_error(poll_resp, "轮询搜图状态")
                    poll_payload = _parse_json_text(poll_resp.text, poll_resp.status_code)
                    if isinstance(poll_payload, str):
                        return poll_payload
                    poll_data = _extract_api_data(poll_payload, "轮询搜图")
                    if isinstance(poll_data, str):
                        return poll_data
                    data = poll_data
                    continue

                if status == 2:
                    err_msg = data["msg"] if "msg" in data else "搜索失败，请重试"
                    return err_msg if isinstance(err_msg, str) and err_msg else "搜索失败，请重试"

                raw_html = data["html"] if "html" in data else None
                raw_share = data["share_url"] if "share_url" in data else ""
                if isinstance(raw_html, str):
                    share_url = raw_share if isinstance(raw_share, str) and raw_share else WHOS_BASE_URL
                    return parse_search_result_html(raw_html, share_url)
                return "whos.tv 返回了无法解析的搜图结果"

            return "whos.tv 搜图轮询超时，请稍后重试"
    except (RequestsError, CurlError) as exc:
        logger.warning(f"[JavUID] 请求 whos.tv 失败: {exc}")
        return "搜图请求失败，请稍后重试。"
