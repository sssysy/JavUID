from __future__ import annotations

import re
from dataclasses import field, dataclass
from urllib.parse import quote, urljoin

import httpx
from bs4 import Tag, BeautifulSoup

from gsuid_core.logger import logger

from ..jav_login.javdb_auth import (
    DEFAULT_JAVDB_LOCALE,
    normalize_base_url,
    parse_cookie_string,
    format_cookie_header,
)
from ..jav_login.login_cache import TimedLoginCache

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_BASE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_DETAIL_PATH_RE = re.compile(r"^(?:https?://[^/\s]+)?(/v/[A-Za-z0-9]+)(?:[?#].*)?$")
_COMPACT_CODE_RE = re.compile(r"[\s_-]+")
_SCORE_RE = re.compile(r"\d+(?:\.\d+)?分[^\n]*")

_DETAIL_CACHE: TimedLoginCache[JavDBMovieDetail] = TimedLoginCache(timeout=600.0, maxsize=128)


@dataclass(frozen=True)
class JavDBMagnetItem:
    """单条磁力或 ED2K 资源项（保留 JavDB 默认顺序）。"""

    name: str
    link: str
    meta: str = ""
    tags: list[str] = field(default_factory=list)
    date: str = ""


@dataclass(frozen=True)
class JavDBSearchCandidate:
    """搜索页单条候选影片。"""

    code: str
    title: str
    detail_path: str
    detail_url: str
    release_date: str = ""
    score: str = ""
    tags: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class JavDBMovieDetail:
    """影片详情与磁力列表。"""

    code: str
    title: str
    detail_url: str
    cover_url: str = ""
    release_date: str = ""
    runtime: str = ""
    studio: str = ""
    series: str = ""
    actors: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    score: str = ""
    magnets: list[JavDBMagnetItem] = field(default_factory=list)


@dataclass(frozen=True)
class JavDBQueryOutcome:
    """一次 JavDB 查询的统一结果载体。"""

    detail: JavDBMovieDetail | None = None
    candidates: list[JavDBSearchCandidate] = field(default_factory=list)
    error: str = ""
    need_login: bool = False
    rate_limited: bool = False
    refreshed_cookie: str = ""


def _str_attr(tag: Tag, name: str) -> str:
    if name not in tag.attrs:
        return ""
    val = tag.attrs[name]
    return val if isinstance(val, str) else ""


def _compact_code(raw: str) -> str:
    return _COMPACT_CODE_RE.sub("", raw.strip().upper())


def _merge_response_cookies(target: dict[str, str], resp: httpx.Response) -> None:
    for past in resp.history:
        for cookie in past.cookies.jar:
            if cookie.name and cookie.value is not None:
                target[cookie.name] = cookie.value
    for cookie in resp.cookies.jar:
        if cookie.name and cookie.value is not None:
            target[cookie.name] = cookie.value


def _build_headers(referer: str, cookies: dict[str, str]) -> dict[str, str]:
    headers = dict(_BASE_HEADERS)
    if referer:
        headers["Referer"] = referer
    if cookies:
        cookie_str = format_cookie_header(cookies)
        if cookie_str:
            headers["Cookie"] = cookie_str
    return headers


def _check_page_block(text: str, final_url: str) -> tuple[str, bool]:
    """检测地区/Cloudflare 拦截或登录墙；返回 (错误文案, 是否需要登录)。"""
    if "Just a moment" in text or "cf-turnstile" in text or "Cloudflare" in text:
        logger.warning("[JavUID·搜索] 访问 JavDB 被 Cloudflare 拦截，请检查代理节点")
        return "访问 JavDB 被 Cloudflare 拦截，请稍后重试。", False
    if "Due to copyright restrictions" in text:
        logger.warning("[JavUID·搜索] 访问 JavDB 触发版权地区限制，请更换非日本代理节点")
        return "当前访问地区受版权限制，请稍后重试或联系管理员。", False
    if (
        "此內容需要登入才能查看" in text
        or "此内容需要登录才能查看" in text
        or "openAuthModal('signin')" in text[:300]
        or "/login" in final_url
    ):
        return "该页面需要登录 JavDB 才能查看", True
    return "", False


def parse_search_candidates_html(html: str, base_url: str) -> list[JavDBSearchCandidate]:
    """解析 JavDB /search 页面中的影片候选卡片。"""
    root = normalize_base_url(base_url)
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[JavDBSearchCandidate] = []
    seen_paths: set[str] = set()

    for box in soup.select("a.box"):
        href = _str_attr(box, "href").strip()
        if not href.startswith("/v/") or href in seen_paths:
            continue
        seen_paths.add(href)

        title_el = box.select_one(".video-title")
        strong_el = title_el.select_one("strong") if title_el is not None else None
        code = strong_el.get_text(strip=True) if strong_el is not None else ""
        full_title = " ".join(title_el.get_text(" ", strip=True).split()) if title_el is not None else ""
        title = full_title.removeprefix(code).strip() if code and full_title.startswith(code) else full_title

        meta_el = box.select_one(".meta")
        release_date = " ".join(meta_el.get_text(" ", strip=True).split()) if meta_el is not None else ""

        score_el = box.select_one(".score .value")
        score = " ".join(score_el.get_text(" ", strip=True).split()) if score_el is not None else ""

        tags = [t.get_text(strip=True) for t in box.select(".tags .tag") if t.get_text(strip=True)]
        detail_url = f"{urljoin(root, href)}?locale={DEFAULT_JAVDB_LOCALE}"
        candidates.append(
            JavDBSearchCandidate(
                code=code or href.removeprefix("/v/"),
                title=title,
                detail_path=href,
                detail_url=detail_url,
                release_date=release_date,
                score=score,
                tags=tags,
            )
        )
    return candidates


def find_exact_candidate(
    candidates: list[JavDBSearchCandidate],
    query: str,
) -> JavDBSearchCandidate | None:
    """仅当候选番号与输入精确一致（忽略大小写及连字符差异）时返回命中项。"""
    q_upper = query.strip().upper()
    q_compact = _compact_code(query)
    if not q_compact:
        return None
    for cand in candidates:
        if cand.code.strip().upper() == q_upper:
            return cand
    for cand in candidates:
        if _compact_code(cand.code) == q_compact:
            return cand
    return None


def _extract_actors_from_panel(val_el: Tag) -> list[str]:
    female_links = val_el.select("a.actor-female")
    if female_links:
        return [a.get_text(strip=True) for a in female_links if a.get_text(strip=True)]
    all_links = val_el.select("a")
    return [a.get_text(strip=True) for a in all_links if a.get_text(strip=True)]


def _parse_magnets(soup: BeautifulSoup) -> list[JavDBMagnetItem]:
    """按 JavDB 默认顺序提取 #magnets-content 中的 magnet 与 ED2K 资源。"""
    container = soup.select_one("#magnets-content")
    if container is None:
        return []
    magnets: list[JavDBMagnetItem] = []
    seen_links: set[str] = set()
    for item in container.select(".item"):
        link_el = item.select_one(".magnet-name a[href]")
        href = _str_attr(link_el, "href").strip() if link_el is not None else ""
        if not href:
            copy_btn = item.select_one("button.copy-to-clipboard[data-clipboard-text]")
            href = _str_attr(copy_btn, "data-clipboard-text").strip() if copy_btn is not None else ""
        if not href or not href.lower().startswith(("magnet:", "ed2k://")):
            continue
        if href in seen_links:
            continue
        seen_links.add(href)

        name_el = item.select_one(".magnet-name .name")
        meta_el = item.select_one(".magnet-name .meta")
        date_el = item.select_one(".date .time") or item.select_one(".time")
        tags = [t.get_text(strip=True) for t in item.select(".tags .tag") if t.get_text(strip=True)]

        name = " ".join(name_el.get_text(" ", strip=True).split()) if name_el is not None else "未命名资源"
        meta = " ".join(meta_el.get_text(" ", strip=True).split()) if meta_el is not None else ""
        date = " ".join(date_el.get_text(" ", strip=True).split()) if date_el is not None else ""

        magnets.append(
            JavDBMagnetItem(
                name=name,
                link=href,
                meta=meta,
                tags=tags,
                date=date,
            )
        )
    return magnets


def parse_movie_detail_html(
    html: str,
    detail_url: str,
    *,
    fallback_code: str = "",
) -> JavDBMovieDetail | str:
    """解析 JavDB 影片详情页 HTML（元数据 + 封面 + 默认顺序磁力/ED2K 列表）。"""
    soup = BeautifulSoup(html, "html.parser")

    copy_code_el = soup.select_one("a.button.is-white.copy-to-clipboard[data-clipboard-text]")
    code = _str_attr(copy_code_el, "data-clipboard-text").strip() if copy_code_el is not None else ""

    cur_title = soup.select_one("h2.title.is-4 strong.current-title")
    origin_title = soup.select_one("h2.title.is-4 span.origin-title")
    title = ""
    if cur_title is not None:
        title = " ".join(cur_title.get_text(" ", strip=True).split())
    elif origin_title is not None:
        title = " ".join(origin_title.get_text(" ", strip=True).split())
    else:
        h2 = soup.select_one("h2.title.is-4")
        if h2 is not None:
            title = " ".join(h2.get_text(" ", strip=True).split())

    cover_el = soup.select_one("img.video-cover")
    cover_url = _str_attr(cover_el, "src").strip() if cover_el is not None else ""

    release_date = ""
    runtime = ""
    studio = ""
    series = ""
    score = ""
    actors: list[str] = []
    tags: list[str] = []

    for block in soup.select("nav.panel.movie-panel-info .panel-block"):
        label_el = block.select_one("strong")
        val_el = block.select_one("span.value")
        if label_el is None or val_el is None:
            continue
        label = label_el.get_text(strip=True)
        val_text = " ".join(val_el.get_text(" ", strip=True).split())
        if not code and ("番號" in label or "番号" in label or "ID:" in label):
            code = val_text.replace(" ", "")
        elif "日期" in label or "Released Date" in label:
            release_date = val_text
        elif "時長" in label or "时长" in label or "Duration" in label:
            runtime = val_text
        elif "片商" in label or "Maker" in label:
            studio = val_text
        elif "系列" in label or "Series" in label:
            series = val_text
        elif "評分" in label or "评分" in label or "Rating" in label:
            matched = _SCORE_RE.search(val_text)
            score = matched.group(0) if matched is not None else val_text
        elif "類別" in label or "类别" in label or "Tags" in label:
            tags = [a.get_text(strip=True) for a in val_el.select("a") if a.get_text(strip=True)]
        elif "演員" in label or "演员" in label or "Actor" in label:
            actors = _extract_actors_from_panel(val_el)

    final_code = code or fallback_code.strip().upper()
    if not title and not final_code:
        return "未能从 JavDB 详情页解析出影片信息"

    if final_code and title.startswith(final_code):
        title = title.removeprefix(final_code).strip()

    magnets = _parse_magnets(soup)
    return JavDBMovieDetail(
        code=final_code or "未知番号",
        title=title or final_code,
        detail_url=detail_url,
        cover_url=cover_url,
        release_date=release_date,
        runtime=runtime,
        studio=studio,
        series=series,
        actors=actors,
        tags=tags,
        score=score,
        magnets=magnets,
    )


async def _fetch_detail_with_client(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    detail_path: str,
    cookies: dict[str, str],
    fallback_code: str,
) -> tuple[JavDBMovieDetail | None, str, bool]:
    """拉取并解析 JavDB 详情页；返回 (detail, error_msg, need_login)。"""
    detail_url = f"{urljoin(base_url, detail_path)}?locale={DEFAULT_JAVDB_LOCALE}"
    resp = await client.get(detail_url, headers=_build_headers(f"{base_url}/", cookies))
    _merge_response_cookies(cookies, resp)
    if resp.status_code == 404:
        return None, "未找到对应的 JavDB 影片页面（404）", False
    if resp.status_code != 200:
        return None, f"访问 JavDB 详情页失败（HTTP {resp.status_code}）", False

    block_msg, need_login = _check_page_block(resp.text, str(resp.url))
    if block_msg:
        return None, block_msg, need_login

    parsed = parse_movie_detail_html(resp.text, detail_url, fallback_code=fallback_code)
    if isinstance(parsed, str):
        return None, parsed, False
    return parsed, "", False


async def query_javdb(
    query: str,
    *,
    base_url: str,
    cookie: str = "",
    proxy: str = "",
    timeout: float = 30.0,
) -> JavDBQueryOutcome:
    """在 JavDB 上按番号/关键词/详情链接查询影片详情与磁力列表。"""
    cleaned = query.strip()
    if not cleaned:
        return JavDBQueryOutcome(error="请输入要搜索的番号或关键词")

    root = normalize_base_url(base_url)
    direct_match = _DETAIL_PATH_RE.match(cleaned)
    cache_key = f"{root}::{direct_match.group(1) if direct_match is not None else _compact_code(cleaned)}"
    cached = _DETAIL_CACHE.get(cache_key)
    if cached is not None:
        return JavDBQueryOutcome(detail=cached)

    cookies = parse_cookie_string(cookie) if cookie.strip() else {}
    initial_session = cookies["_jdb_session"] if "_jdb_session" in cookies else ""
    cleaned_proxy = proxy.strip()

    try:
        async with httpx.AsyncClient(
            http2=True,
            headers=_BASE_HEADERS,
            proxy=cleaned_proxy if cleaned_proxy else None,
            follow_redirects=True,
            timeout=timeout,
        ) as client:
            if direct_match is not None:
                detail, err, need_login = await _fetch_detail_with_client(
                    client,
                    base_url=root,
                    detail_path=direct_match.group(1),
                    cookies=cookies,
                    fallback_code="",
                )
                refreshed = _compute_refreshed_cookie(initial_session, cookies)
                if detail is not None:
                    _DETAIL_CACHE.set(cache_key, detail)
                    _DETAIL_CACHE.set(f"{root}::{_compact_code(detail.code)}", detail)
                    return JavDBQueryOutcome(detail=detail, refreshed_cookie=refreshed)
                return JavDBQueryOutcome(error=err, need_login=need_login, refreshed_cookie=refreshed)

            search_url = f"{root}/search?q={quote(cleaned)}&f=all&locale={DEFAULT_JAVDB_LOCALE}"
            search_resp = await client.get(search_url, headers=_build_headers(f"{root}/", cookies))
            _merge_response_cookies(cookies, search_resp)
            refreshed = _compute_refreshed_cookie(initial_session, cookies)

            if search_resp.status_code == 403:
                return JavDBQueryOutcome(
                    error="JavDB 搜索接口触发访问频控（HTTP 403）",
                    rate_limited=True,
                    refreshed_cookie=refreshed,
                )
            if search_resp.status_code != 200:
                return JavDBQueryOutcome(
                    error=f"JavDB 搜索请求失败（HTTP {search_resp.status_code}）",
                    refreshed_cookie=refreshed,
                )

            block_msg, need_login = _check_page_block(search_resp.text, str(search_resp.url))
            if block_msg:
                return JavDBQueryOutcome(error=block_msg, need_login=need_login, refreshed_cookie=refreshed)

            candidates = parse_search_candidates_html(search_resp.text, root)
            if not candidates:
                return JavDBQueryOutcome(error=f"未在 JavDB 找到与「{cleaned}」相关的影片", refreshed_cookie=refreshed)

            exact = find_exact_candidate(candidates, cleaned)
            if exact is None:
                return JavDBQueryOutcome(candidates=candidates, refreshed_cookie=refreshed)

            detail, err, need_login = await _fetch_detail_with_client(
                client,
                base_url=root,
                detail_path=exact.detail_path,
                cookies=cookies,
                fallback_code=exact.code,
            )
            refreshed = _compute_refreshed_cookie(initial_session, cookies)
            if detail is not None:
                _DETAIL_CACHE.set(cache_key, detail)
                _DETAIL_CACHE.set(f"{root}::{_compact_code(detail.code)}", detail)
                return JavDBQueryOutcome(detail=detail, refreshed_cookie=refreshed)
            return JavDBQueryOutcome(error=err, need_login=need_login, refreshed_cookie=refreshed)
    except httpx.HTTPError as exc:
        logger.warning(f"[JavUID·搜索] 请求 JavDB 失败: {exc}")
        return JavDBQueryOutcome(error="请求 JavDB 失败，请稍后重试。")


def _compute_refreshed_cookie(initial_session: str, cookies: dict[str, str]) -> str:
    """仅当已登录会话的 _jdb_session 发生变化时返回更新后的 Cookie 串用于回写。"""
    if not initial_session or "_jdb_session" not in cookies:
        return ""
    if cookies["_jdb_session"] != initial_session:
        return format_cookie_header(cookies)
    return ""
