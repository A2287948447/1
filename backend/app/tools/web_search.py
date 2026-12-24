"""联网搜索实现：360 / Bing / Seznam / Naver / DuckDuckGo（免密钥）或 Tavily（需密钥）。

免密钥通道在部分网络下容易失败或返回与查询词无关的结果，尤其是 Paperscape、
WikiGalaxy、Nomic Atlas 这类中英之外的专有名词：DuckDuckGo 在境内不可达，
360 / Bing 的中文索引里没有这些词，于是会返回一堆毫不相关的结果。因此这里做了四件事：

1. 按查询语言选择通道顺序：含中日韩字符的查询走中文索引（360 → Bing → Naver → DDG），
   纯拉丁字符的查询（多为英文专有名词）走拥有独立英文索引的通道
   （Seznam → Naver → Bing(en-US) → DDG），避免中文搜索引擎的「模糊匹配」噪声；
2. 查询词清洗：去掉「介绍 / 怎么 / 最新」等无信息量的填充词，避免稀释关键词；
3. 严格的相关性过滤与排序：专有名词必须出现在标题 / 域名 / 链接里才算命中，
   多词查询要求关键词覆盖率，丢弃无关结果，只把真正相关的结果交给模型；
4. 结果不足时继续尝试后续通道与简化后的查询，全部失败则明确报错而不是硬塞垃圾结果。
"""

from __future__ import annotations

import asyncio
import html
import re
import xml.etree.ElementTree as ET
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlparse

import httpx

from ..config import settings

TAG_RE = re.compile(r"<[^>]+>")
ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S)
HREF_RE = re.compile(r'href=["\']([^"\']+)["\']')
CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
WORD_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+#-]*")
PUNCT_RE = re.compile(r"[，。？！、；：,.?!;:'\"“”‘’()（）【】\[\]<>《》|/\\~`@#$%^&*=+-]+")
SPACE_RE = re.compile(r"\s+")

DDG_HTML_ENDPOINT = "https://html.duckduckgo.com/html/"
DDG_LITE_ENDPOINT = "https://lite.duckduckgo.com/lite/"
BING_ENDPOINT = "https://www.bing.com/search"
SO_MOBILE_ENDPOINT = "https://m.so.com/s"
SEZNAM_ENDPOINT = "https://search.seznam.cz/"
NAVER_ENDPOINT = "https://search.naver.com/search.naver"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

# 搜索引擎自身的页面不应作为「搜索结果」返回给模型
SEARCH_ENGINE_HOSTS = {
    "bing.com",
    "cn.bing.com",
    "www.bing.com",
    "so.com",
    "m.so.com",
    "www.so.com",
    "baidu.com",
    "www.baidu.com",
    "sogou.com",
    "www.sogou.com",
    "google.com",
    "www.google.com",
    "duckduckgo.com",
    "html.duckduckgo.com",
    "lite.duckduckgo.com",
    "search.seznam.cz",
    "search.naver.com",
}

# 查询里常见但没有检索价值的填充词（用于简化查询与抽取关键词）
FILLER_WORDS = (
    "告诉我", "想了解", "帮我查", "能不能", "可不可以",
    "是什么", "什么意思", "什么是", "有哪些", "怎么样",
    "请问", "帮我", "帮忙", "一下", "介绍", "简介", "资料", "信息",
    "相关", "最新", "目前", "现在", "关于", "以及", "查询", "搜索",
    "了解", "情况", "怎么", "如何", "为什么", "哪些", "哪个", "哪里",
    "一些", "一点", "几个",
)
STOP_SEGMENTS = {
    "的", "了", "吗", "呢", "和", "与", "及", "请", "我", "你", "他", "它",
    "是", "在", "有", "把", "给", "对", "就", "都", "也", "很",
}
STOP_WORDS = {
    "the", "a", "an", "of", "to", "and", "in", "on", "for", "is", "are",
    "how", "what", "why", "when", "where", "which", "who", "best", "vs",
    "with", "from", "about", "tutorial", "guide",
}

SNIPPET_RE = re.compile(
    r'<(?:a|div|span|td)[^>]*class=["\'][^"\']*result__snippet[^"\']*["\'][^>]*>(.*?)</(?:a|div|span|td)>',
    re.S,
)
LITE_SNIPPET_RE = re.compile(
    r'<td[^>]*class=["\'][^"\']*result-snippet[^"\']*["\'][^>]*>(.*?)</td>',
    re.S,
)
SO_ANCHOR_RE = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.S)
SO_TITLE_RE = re.compile(
    r'<h3[^>]*class=["\'][^"\']*res-title[^"\']*["\'][^>]*>(.*?)</h3>', re.S
)
SO_SNIPPET_RE = re.compile(
    r'<p[^>]*class=["\'][^"\']*(?:summary|res-desc)[^"\']*["\'][^>]*>(.*?)</p>', re.S
)
BING_TITLE_RE = re.compile(
    r'<h2[^>]*>\s*<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.S
)
BING_SNIPPET_RE = re.compile(r'<p[^>]*>(.*?)</p>', re.S)

# Seznam 的结果块：<div class="f2c528"> … <h3><a href="…">标题</a></h3> … <div class="c8774a"><span>摘要</span>
SEZNAM_BLOCK_RE = re.compile(r'<div class="f2c528"', re.S)
SEZNAM_TITLE_RE = re.compile(
    r'<h3[^>]*>\s*<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.S
)
SEZNAM_SNIPPET_RE = re.compile(r'<div class="c8774a"[^>]*>.*?<span[^>]*>(.*?)</span>', re.S)

# Naver 把结果数据内嵌在页面脚本的 JSON 里：{"bodyText":"…", … "href":"…", … "title":"…","titleVariant":…
NAVER_BODY_RE = re.compile(r'\{"bodyText":"((?:[^"\\]|\\.)*)"')
NAVER_HREF_RE = re.compile(r'"href":"(https?://[^"\\]+)"')
NAVER_TITLE_RE = re.compile(r'"title":"((?:[^"\\]|\\.)*)","titleVariant"')
JSON_STRING_ESCAPE_RE = re.compile(r'\\(.)')


def _clean(fragment: str) -> str:
    text = html.unescape(TAG_RE.sub("", fragment or ""))
    return SPACE_RE.sub(" ", text).strip()


def _real_url(href: str) -> str:
    """DuckDuckGo / 360 搜索的结果链接是跳转地址，尽量取出真实地址。"""
    if not href:
        return ""
    if href.startswith("//"):
        href = f"https:{href}"
    parsed = urlparse(href)
    host = parsed.netloc.lower()
    query = parse_qs(parsed.query)
    if host.endswith("duckduckgo.com"):
        target = query.get("uddg")
        if target:
            return target[0]
    if host.endswith("so.com"):
        target = query.get("u")
        if target:
            return target[0]
    if host.endswith("bing.com") and "/ck/a" in parsed.path:
        target = query.get("u")
        if target:
            # Bing 的 u 参数形如 a1aHR0cDovL...，去掉前缀后是 base64 URL
            raw = target[0]
            if raw.startswith("a1"):
                raw = raw[2:]
            try:
                import base64

                padded = raw + "=" * (-len(raw) % 4)
                return base64.urlsafe_b64decode(padded).decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001
                return href
    return href


# ---------------------------------------------------------------- 查询词处理


def _strip_fillers(query: str) -> str:
    text = query.strip()
    for word in sorted(FILLER_WORDS, key=len, reverse=True):
        text = text.replace(word, " ")
    text = PUNCT_RE.sub(" ", text)
    segments = [seg for seg in text.split() if seg and seg not in STOP_SEGMENTS]
    return SPACE_RE.sub(" ", " ".join(segments)).strip()


def _simplify_query(query: str) -> str:
    simplified = _strip_fillers(query)
    return simplified[:60] if simplified else query.strip()[:60]


def _query_terms(query: str) -> set[str]:
    text = (_strip_fillers(query) or query).lower()
    terms: set[str] = set()
    for run in CJK_RE.findall(text):
        if len(run) == 1:
            if run not in STOP_SEGMENTS:
                terms.add(run)
        else:
            for index in range(len(run) - 1):
                terms.add(run[index : index + 2])
    for word in WORD_RE.findall(text):
        if word not in STOP_WORDS and len(word) > 1:
            terms.add(word)
    return terms


# ---------------------------------------------------------------- 相关性打分


def _normalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{host}{path}".lower()


def _host_of(url: str) -> str:
    try:
        return urlparse(url or "").netloc.lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_cjk_query(query: str) -> bool:
    """查询里是否包含中日韩字符（决定使用中文索引还是英文索引通道）。"""
    return bool(CJK_RE.search(query))


def _anchor_terms(query: str) -> set[str]:
    """查询里的拉丁字母关键词（多为英文专有名词，如 Paperscape / Nomic Atlas）。

    这些词往往就是用户真正要找的东西，结果里必须出现，不能只凭中文词匹配上就算相关。
    """
    return {
        word
        for word in (w.lower() for w in WORD_RE.findall(query))
        if len(word) >= 4 and word not in STOP_WORDS
    }


def _score_result(item: dict[str, Any], terms: set[str], phrase: str = "") -> float:
    if not terms:
        return 0.0
    title = (item.get("title") or "").lower()
    snippet = (item.get("snippet") or "").lower()
    url = (item.get("url") or "").lower()
    host = _host_of(item.get("url") or "")

    title_hits = sum(1 for term in terms if term in title)
    snippet_hits = sum(1 for term in terms if term in snippet)
    url_hits = sum(1 for term in terms if term in url)
    host_hits = sum(1 for term in terms if term in host)
    if title_hits == 0 and snippet_hits == 0 and url_hits == 0 and host_hits == 0:
        return 0.0

    total = len(terms)
    score = (
        3.0 * title_hits
        + 2.0 * host_hits
        + 1.2 * snippet_hits
        + 0.8 * url_hits
    ) / total
    # 完整短语命中（例如专有名词原样出现）优先级最高
    if phrase and len(phrase) >= 3:
        if phrase in title:
            score += 1.5
        elif phrase in snippet:
            score += 0.6
    if host in SEARCH_ENGINE_HOSTS:
        score *= 0.2
    return score


def _is_relevant(item: dict[str, Any], terms: set[str], phrase: str = "") -> bool:
    """判定结果是否与查询词真正相关。

    关键点：像 WikiGalaxy / Nomic Atlas 这种专有名词，中文搜索引擎经常把词拆开模糊匹配，
    返回「引用格式生成器」「王者荣耀」之类毫无关系的页面。因此要求专有名词必须出现在
    结果里（最好在标题 / 域名 / 链接），只在摘要里间或出现一次不算命中。
    """
    if not terms:
        return True
    title = (item.get("title") or "").lower()
    snippet = (item.get("snippet") or "").lower()
    url = (item.get("url") or "").lower()
    host = _host_of(item.get("url") or "")
    packed = f"{title} {snippet} {url} {host}"

    if phrase and len(phrase) >= 4 and phrase in packed:
        return True

    total = len(terms)
    title_hits = sum(1 for term in terms if term in title)
    host_hits = sum(1 for term in terms if term in host or term in url)
    covered = sum(1 for term in terms if term in packed)

    if total == 1:
        term = next(iter(terms))
        if term in title or term in host or term in url:
            return True
        # 纯拉丁字符的专有名词：只出现在摘要里多数是巧合（如引用示例、模板页），直接排除
        if WORD_RE.fullmatch(term) and len(term) >= 4:
            return False
        return term in snippet

    if title_hits == 0 and host_hits == 0:
        return False
    ratio = covered / total
    latin_only = not any(CJK_RE.search(term) for term in terms)
    if latin_only:
        # 英文多词查询（多为专有名词，如 Nomic Atlas）要求关键词全部命中，
        # 否则会把只黐到一个词的无关页面（如 atlasy.cz）当成结果
        required = 1.0 if total <= 2 else 0.7
        return ratio >= required
    if title_hits >= 1:
        return ratio >= 0.4
    return ratio >= 0.5


def _rank_results(
    candidates: list[dict[str, Any]], query: str, limit: int
) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    phrase = (_strip_fillers(query) or query).lower().strip()
    anchors = _anchor_terms(query)
    best: list[tuple[float, int, dict[str, Any]]] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()

    for index, item in enumerate(candidates):
        url = str(item.get("url") or "").strip()
        title = _clean(str(item.get("title") or ""))
        snippet = _clean(str(item.get("snippet") or ""))
        if not url and not title:
            continue
        if not title:
            title = snippet[:60] or url
        cleaned = {"title": title[:160], "url": url, "snippet": snippet[:400]}
        if anchors:
            haystack = (
                f"{cleaned['title']} {cleaned['snippet']} {cleaned['url']}"
                f" {_host_of(url)}"
            ).lower()
            if any(anchor not in haystack for anchor in anchors):
                continue
        if not _is_relevant(cleaned, terms, phrase):
            continue
        url_key = _normalize_url(url) or title.lower()
        title_key = SPACE_RE.sub(" ", title.lower())[:80]
        if url_key in seen_urls or (title_key and title_key in seen_titles):
            continue
        seen_urls.add(url_key)
        seen_titles.add(title_key)
        best.append((_score_result(cleaned, terms, phrase), -index, cleaned))

    best.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [item for _, _, item in best[:limit]]


# ---------------------------------------------------------------- 结果解析


def _parse_ddg_html(page: str, limit: int) -> list[dict[str, Any]]:
    anchors = list(ANCHOR_RE.finditer(page))
    results: list[dict[str, Any]] = []
    for index, match in enumerate(anchors):
        attrs, title = match.group(1), match.group(2)
        if "result__a" not in attrs:
            continue
        href_match = HREF_RE.search(attrs)
        if not href_match:
            continue
        href = href_match.group(1)
        if "y.js" in href or "bing.com" in href:
            # 广告 / 站内跳转
            continue
        end = anchors[index + 1].start() if index + 1 < len(anchors) else len(page)
        snippet_match = SNIPPET_RE.search(page[match.end() : min(end, match.end() + 4000)])
        results.append(
            {
                "title": _clean(title),
                "url": _real_url(href),
                "snippet": _clean(snippet_match.group(1)) if snippet_match else "",
            }
        )
        if len(results) >= limit:
            break
    return results


def _parse_ddg_lite(page: str, limit: int) -> list[dict[str, Any]]:
    links: list[tuple[str, str]] = []
    for match in ANCHOR_RE.finditer(page):
        attrs, title = match.group(1), match.group(2)
        if "result-link" not in attrs:
            continue
        href_match = HREF_RE.search(attrs)
        if not href_match:
            continue
        links.append((href_match.group(1), title))

    snippets = LITE_SNIPPET_RE.findall(page)
    results: list[dict[str, Any]] = []
    for index, (href, title) in enumerate(links[:limit]):
        results.append(
            {
                "title": _clean(title),
                "url": _real_url(href),
                "snippet": _clean(snippets[index]) if index < len(snippets) else "",
            }
        )
    return results


def _parse_bing_rss(payload: str, limit: int) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return []

    results: list[dict[str, Any]] = []
    for item in root.findall(".//item")[:limit]:
        title = (item.findtext("title") or "").strip()
        url = (item.findtext("link") or "").strip()
        description = _clean(item.findtext("description") or "")
        if not title and not url:
            continue
        results.append(
            {
                "title": title,
                "url": url,
                "snippet": description[:400],
            }
        )
    return results


def _parse_bing_html(page: str, limit: int) -> list[dict[str, Any]]:
    blocks = re.split(r'(?=<li class="b_algo")', page)[1:]
    results: list[dict[str, Any]] = []
    for block in blocks:
        title_match = BING_TITLE_RE.search(block)
        if not title_match:
            continue
        url = html.unescape(title_match.group(1))
        if url.startswith("/"):
            url = f"https://www.bing.com{url}"
        url = _real_url(url)
        snippet_match = BING_SNIPPET_RE.search(block)
        results.append(
            {
                "title": _clean(title_match.group(2)),
                "url": url,
                "snippet": _clean(snippet_match.group(1)) if snippet_match else "",
            }
        )
        if len(results) >= limit:
            break
    return results


def _parse_seznam(page: str, limit: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for block in SEZNAM_BLOCK_RE.split(page)[1:]:
        title_match = SEZNAM_TITLE_RE.search(block)
        if not title_match:
            continue
        snippet_match = SEZNAM_SNIPPET_RE.search(block)
        results.append(
            {
                "title": _clean(title_match.group(2)),
                "url": _real_url(html.unescape(title_match.group(1))),
                "snippet": _clean(snippet_match.group(1)) if snippet_match else "",
            }
        )
        if len(results) >= limit:
            break
    return results


def _json_string(raw: str) -> str:
    """解出 Naver 页面脚本里被 JSON 转义的字符串。"""
    try:
        import json

        value = json.loads(f'"{raw}"')
    except Exception:  # noqa: BLE001
        value = JSON_STRING_ESCAPE_RE.sub(r"\1", raw)
    return _clean(str(value))


def _parse_naver(page: str, limit: int) -> list[dict[str, Any]]:
    """Naver 的结果数据内嵌在页面脚本的 JSON 里，按 bodyText / href / title 提取。"""
    marks = list(NAVER_BODY_RE.finditer(page))
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, match in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(page)
        segment = page[match.end() : min(end, match.end() + 4000)]
        href_match = NAVER_HREF_RE.search(segment)
        if not href_match:
            continue
        url = html.unescape(href_match.group(1))
        host = _host_of(url)
        if not host or host.endswith("naver.com") or url in seen:
            continue
        seen.add(url)
        title_match = NAVER_TITLE_RE.search(segment)
        title = _json_string(title_match.group(1)) if title_match else ""
        if title.startswith("$."):
            # 未渲染的模板占位符
            title = ""
        results.append(
            {
                "title": title,
                "url": url,
                "snippet": _json_string(match.group(1))[:400],
            }
        )
        if len(results) >= limit:
            break
    return results


def _parse_so_mobile(page: str, limit: int) -> list[dict[str, Any]]:
    if "访问异常页面" in page or "seccaptcha" in page:
        raise RuntimeError("360 搜索触发了访问限制")
    results: list[dict[str, Any]] = []
    for match in SO_ANCHOR_RE.finditer(page):
        attrs, body = match.group(1), match.group(2)
        if "alink" not in attrs:
            continue
        title_match = SO_TITLE_RE.search(body)
        if not title_match:
            continue
        href_match = HREF_RE.search(attrs)
        if not href_match:
            continue
        snippet_match = SO_SNIPPET_RE.search(body)
        results.append(
            {
                "title": _clean(title_match.group(1)),
                "url": _real_url(href_match.group(1)),
                "snippet": _clean(snippet_match.group(1)) if snippet_match else "",
            }
        )
        if len(results) >= limit:
            break
    return results


# ---------------------------------------------------------------- 各搜索通道


async def _fetch(url: str, *, data: dict[str, str] | None = None) -> str:
    async with httpx.AsyncClient(
        timeout=settings.search_timeout,
        follow_redirects=True,
        headers=BASE_HEADERS,
    ) as client:
        if data is None:
            response = await client.get(url)
        else:
            response = await client.post(url, data=data)
        response.raise_for_status()
        return response.text


async def so_search(query: str, limit: int) -> list[dict[str, Any]]:
    """360 搜索移动版：对中文多词查询质量较好。"""
    url = f"{SO_MOBILE_ENDPOINT}?q={quote(query)}"
    page = await _fetch(url)
    return _parse_so_mobile(page, limit)


async def bing_search(query: str, limit: int) -> list[dict[str, Any]]:
    # 注意：httpx 的 params 会把空格编码成 `+`，Bing 对 `+` 处理异常，这里强制 `%20`
    market = "zh-CN/zh-hans" if _is_cjk_query(query) else "en-US/en"
    mkt, setlang = market.split("/")
    url = (
        f"{BING_ENDPOINT}?q={quote(query)}&format=rss&count={limit}"
        f"&mkt={mkt}&setlang={setlang}"
    )
    payload = await _fetch(url)
    return _parse_bing_rss(payload, limit)


async def bing_html_search(query: str, limit: int) -> list[dict[str, Any]]:
    market = "zh-CN/zh-hans" if _is_cjk_query(query) else "en-US/en"
    mkt, setlang = market.split("/")
    url = f"{BING_ENDPOINT}?q={quote(query)}&count={limit}&mkt={mkt}&setlang={setlang}"
    page = await _fetch(url)
    return _parse_bing_html(page, limit)


async def seznam_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Seznam（捷克）拥有独立英文索引，对英文专有名词的匹配远胜中文搜索引擎。"""
    url = f"{SEZNAM_ENDPOINT}?q={quote(query)}"
    page = await _fetch(url)
    return _parse_seznam(page, limit)


async def naver_search(query: str, limit: int) -> list[dict[str, Any]]:
    """Naver 的网页索引兼顾中英文，且不会被中文搜索引擎的模糊匹配污染。"""
    url = f"{NAVER_ENDPOINT}?query={quote(query)}"
    page = await _fetch(url)
    return _parse_naver(page, limit)


async def duckduckgo_search(query: str, limit: int) -> list[dict[str, Any]]:
    kl = "cn-zh" if CJK_RE.search(query) else "wt-wt"
    page = await _fetch(
        settings.search_endpoint,
        data={"q": query, "kl": kl},
    )
    return _parse_ddg_html(page, limit)


async def duckduckgo_lite_search(query: str, limit: int) -> list[dict[str, Any]]:
    kl = "cn-zh" if CJK_RE.search(query) else "wt-wt"
    url = f"{DDG_LITE_ENDPOINT}?q={quote(query)}&kl={kl}"
    page = await _fetch(url)
    return _parse_ddg_lite(page, limit)


async def tavily_search(query: str, limit: int) -> list[dict[str, Any]]:
    if not settings.tavily_api_key:
        raise RuntimeError("未配置 TAVILY_API_KEY，无法使用 tavily 搜索")

    async with httpx.AsyncClient(timeout=settings.search_timeout) as client:
        response = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": settings.tavily_api_key,
                "query": query,
                "max_results": limit,
                "search_depth": "basic",
            },
        )
        response.raise_for_status()
        payload = response.json()

    return [
        {
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": (item.get("content") or "")[:400],
        }
        for item in payload.get("results", [])[:limit]
    ]


Provider = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


def _latin_core(query: str) -> str:
    """抽出查询里的拉丁字母关键词，用于中英混合查询（如「Paperscape 论文可视化工具」）。"""
    words = [
        word
        for word in WORD_RE.findall(query)
        if len(word) >= 3 and word.lower() not in STOP_WORDS
    ]
    return " ".join(words)[:60]


def fallback_providers(query: str = "") -> list[tuple[str, Provider]]:
    """免密钥通道的尝试顺序。

    - 含中日韩字符：先用中文索引（360 → Bing → Naver），再降级到 DuckDuckGo；
    - 纯拉丁字符（多为英文专有名词）：先用有独立英文索引的 Seznam / Naver，
      再试 Bing(en-US) 与 DuckDuckGo；360 / Bing 中文索引放在最后，
      因为它们对这类词只会给出毫不相干的模糊匹配结果。
    """
    if _is_cjk_query(query):
        if _anchor_terms(query):
            # 中英混合（如「Paperscape 论文可视化工具」）：优先用能吃下英文专有名词的通道
            return [
                ("naver", naver_search),
                ("seznam", seznam_search),
                ("bing-html", bing_html_search),
                ("so", so_search),
                ("bing", bing_search),
                ("duckduckgo", duckduckgo_search),
                ("duckduckgo-lite", duckduckgo_lite_search),
            ]
        return [
            ("so", so_search),
            ("bing-html", bing_html_search),
            ("bing", bing_search),
            ("naver", naver_search),
            ("duckduckgo", duckduckgo_search),
            ("duckduckgo-lite", duckduckgo_lite_search),
        ]
    return [
        ("seznam", seznam_search),
        ("naver", naver_search),
        ("bing-html", bing_html_search),
        ("bing", bing_search),
        ("duckduckgo", duckduckgo_search),
        ("duckduckgo-lite", duckduckgo_lite_search),
        ("so", so_search),
    ]


async def search_web(query: str, limit: int | None = None) -> list[dict[str, Any]]:
    query = SPACE_RE.sub(" ", str(query or "").strip())[:120]
    if not query:
        raise RuntimeError("搜索关键词不能为空")
    if not _query_terms(query) and not _anchor_terms(query):
        raise RuntimeError("搜索关键词不能为空或不包含有效词")

    count = limit or settings.search_max_results
    count = max(1, min(count, 8))
    min_good = min(count, 3)

    providers: list[tuple[str, Provider]] = fallback_providers(query)
    if settings.search_provider.lower() == "tavily":
        providers = [("tavily", tavily_search), *providers]

    errors: list[str] = []
    pool: list[dict[str, Any]] = []
    simplified = _simplify_query(query)
    tried_simplified = simplified == query
    # 中英混合查询（如「Paperscape 论文可视化工具」）用拉丁词核心再排一次，
    # 避免中文泛词把英文专有名词的相关性稀释掉
    core = _latin_core(query) if _is_cjk_query(query) else ""
    variants = [v for v in dict.fromkeys([core, simplified, query]) if v]

    def _best_rank() -> list[dict[str, Any]]:
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for variant in variants:
            for item in _rank_results(pool, variant, count):
                key = _normalize_url(item.get("url") or "") or item["title"].lower()
                if key in seen:
                    continue
                seen.add(key)
                merged.append(item)
        return merged[:count]

    for name, provider in providers:
        try:
            raw = await provider(query, max(count * 2, 10))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
            raw = []
        if raw:
            pool.extend(raw)
            ranked = _best_rank()
            if len(ranked) >= min_good or len(ranked) >= count:
                return ranked

        if not tried_simplified and simplified:
            tried_simplified = True
            try:
                extra = await provider(simplified, max(count * 2, 10))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                extra = []
            if extra:
                pool.extend(extra)
                # 用简化后的查询词打分，避免填充词拉低相关性
                ranked = _best_rank()
                if len(ranked) >= min_good:
                    return ranked

    ranked = _best_rank()
    if ranked:
        return ranked

    detail = "；".join(errors) or "所有通道都未返回与查询相关的结果"
    raise RuntimeError(
        f"没有找到与「{query}」相关的搜索结果（{detail}）。"
        "可以尝试更换更简短、更具体的关键词后再次搜索。"
    )


def format_results(query: str, results: list[dict[str, Any]]) -> str:
    if not results:
        return f"没有找到「{query}」的搜索结果。"

    lines = [f"「{query}」的搜索结果："]
    for index, item in enumerate(results, start=1):
        lines.append(f"{index}. {item['title']}")
        lines.append(f"   链接：{item['url']}")
        if item["snippet"]:
            lines.append(f"   摘要：{item['snippet']}")
    return "\n".join(lines)[:4000]
