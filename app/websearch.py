"""在可访问的公开网络范围内找「可能同源」的候选页面。

思路不做全站爬取：把标题 + 两句最有辨识度的正文丢给公开搜索，拿到候选池，
再按标题相关度排序，交给 pipeline 逐篇下载、抽正文、算指纹。
检测范围因此等于「公开搜索索引能覆盖到的网页 + 本站指纹库」，
前端会把每个搜索引擎的可用状态如实显示出来（有的站点会要求验证码）。
"""
from __future__ import annotations

import asyncio
import html
import re
import urllib.parse
from dataclasses import dataclass

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SEARCH_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

BLOCK_HINTS = ("请输入验证码", "环境异常", "访问过于频繁", "安全验证", "antispider", "滑动验证")


@dataclass
class Candidate:
    url: str
    title: str = ""
    snippet: str = ""
    provider: str = ""
    relevance: float = 0.0


def _clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(text).replace("\u200b", "").strip()


def _blocked(page: str) -> bool:
    if len(page) > 120_000:
        return False
    return any(hint in page for hint in BLOCK_HINTS)


# ------------------------------------------------------------------ 360 搜索
async def search_so(client: httpx.AsyncClient, query: str, limit: int = 10) -> list[Candidate]:
    resp = await client.get(
        "https://www.so.com/s",
        params={"q": query},
        headers={**SEARCH_HEADERS, "Referer": "https://www.so.com/"},
        timeout=18,
        follow_redirects=True,
    )
    page = resp.text
    if resp.status_code >= 400 or _blocked(page):
        raise RuntimeError("360 搜索要求人机校验")

    results: list[Candidate] = []
    for block in re.split(r'<li class="res-list', page)[1:]:
        block = block[:8000]
        target = re.search(r'data-mdurl="([^"]+)"', block)
        title_match = re.search(r'<h3[^>]*class="res-title[^"]*"[^>]*>(.*?)</h3>', block, re.S)
        if not target:
            continue
        url = html.unescape(target.group(1))
        if not url.startswith("http") or "so.com" in urllib.parse.urlparse(url).netloc:
            continue
        snippet = ""
        for pattern in (r'class="res-desc"[^>]*>(.*?)</p>', r'class="res-comm-con[^"]*"[^>]*>(.*?)</div>', r"<p[^>]*>(.*?)</p>"):
            m = re.search(pattern, block, re.S)
            if m:
                snippet = _clean(m.group(1))[:160]
                if snippet:
                    break
        results.append(
            Candidate(
                url=url,
                title=_clean(title_match.group(1))[:120] if title_match else "",
                snippet=snippet,
                provider="360搜索",
            )
        )
        if len(results) >= limit:
            break
    return results


# ------------------------------------------------------------------ Bing
async def search_bing(client: httpx.AsyncClient, query: str, limit: int = 10) -> list[Candidate]:
    resp = await client.get(
        "https://cn.bing.com/search",
        params={"q": query, "count": limit, "setlang": "zh-hans"},
        headers=SEARCH_HEADERS,
        timeout=18,
        follow_redirects=True,
    )
    page = resp.text
    if resp.status_code >= 400:
        raise RuntimeError(f"Bing 返回 {resp.status_code}")
    if "b_algo" not in page:
        raise RuntimeError("Bing 未返回结果页（可能被限流）")

    results: list[Candidate] = []
    for block in re.findall(r'<li class="b_algo".*?</li>', page, re.S):
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = html.unescape(m.group(1))
        if not url.startswith("http") or "bing.com" in url:
            continue
        snippet = ""
        sm = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        if sm:
            snippet = _clean(sm.group(1))[:160]
        results.append(Candidate(url=url, title=_clean(m.group(2))[:120], snippet=snippet, provider="Bing"))
        if len(results) >= limit:
            break
    return results


# ------------------------------------------------------------------ 搜狗微信
async def search_sogou_weixin(client: httpx.AsyncClient, query: str, limit: int = 10) -> list[Candidate]:
    resp = await client.get(
        "https://weixin.sogou.com/weixin",
        params={"type": 2, "query": query, "ie": "utf8"},
        headers={**SEARCH_HEADERS, "Referer": "https://weixin.sogou.com/"},
        timeout=18,
        follow_redirects=True,
    )
    page = resp.text
    if not page.strip():
        raise RuntimeError("搜狗微信返回空响应（已限制直连）")
    if _blocked(page):
        raise RuntimeError("搜狗微信要求验证码")

    results: list[Candidate] = []
    for block in re.split(r'<li[^>]*id="sogou_vr_\d+_\d+"', page)[1:]:
        m = re.search(r'<h3>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = html.unescape(m.group(1))
        if url.startswith("/"):
            url = "https://weixin.sogou.com" + url
        results.append(
            Candidate(url=url, title=_clean(m.group(2))[:120], provider="搜狗微信")
        )
        if len(results) >= limit:
            break
    return results


PROVIDERS = [
    ("360搜索", search_so),
    ("Bing", search_bing),
    ("搜狗微信", search_sogou_weixin),
]


def build_queries(title: str, paragraphs: list[str]) -> list[str]:
    queries: list[str] = []
    title = re.sub(r"\s", "", title or "")
    if 6 <= len(title) <= 60:
        queries.append(title)

    # 取信息密度最高的几句：长度 18-45、含中文、去重
    scored: list[tuple[int, str]] = []
    for para in paragraphs:
        for sentence in re.split(r"(?<=[。！？!?])", para):
            sentence = re.sub(r"\s", "", sentence).strip("。！？!?，,；;")
            if 18 <= len(sentence) <= 45 and re.search(r"[\u4e00-\u9fff]", sentence):
                scored.append((len(set(sentence)), sentence))
    scored.sort(key=lambda item: -item[0])

    seen: set[str] = set()
    for _, sentence in scored:
        if len(queries) >= 3:
            break
        if sentence in seen:
            continue
        seen.add(sentence)
        queries.append(sentence)
    return queries[:3]


def title_relevance(title: str, candidate_title: str, snippet: str = "") -> float:
    """标题 2-gram 重合度，用来把真正可能是同稿的候选排在前面。"""
    def grams(text: str) -> set[str]:
        text = re.sub(r"[^\u4e00-\u9fffa-zA-Z0-9]", "", text or "")
        return {text[i:i + 2] for i in range(len(text) - 1)}

    a, b = grams(title), grams(candidate_title)
    if not a or not b:
        return 0.0
    inter = len(a & b) / len(a)
    bonus = 0.15 if snippet and snippet[:30] in (snippet or "") else 0.0
    return round(min(1.0, inter + bonus), 3)


async def find_candidates(
    client: httpx.AsyncClient,
    title: str,
    paragraphs: list[str],
    exclude_url: str,
    max_candidates: int = 10,
) -> tuple[list[Candidate], list[dict]]:
    queries = build_queries(title, paragraphs)
    if not queries:
        return [], [{"provider": "—", "ok": False, "count": 0, "note": "文章太短，无法构造检索词"}]

    jobs = [(name, func, query) for name, func in PROVIDERS for query in queries[:2]]
    results = await asyncio.gather(
        *(func(client, query) for _, func, query in jobs), return_exceptions=True
    )

    status: dict[str, dict] = {}
    pool: dict[str, Candidate] = {}
    exclude_key = url_key(exclude_url)

    for (name, _func, _query), result in zip(jobs, results):
        entry = status.setdefault(name, {"provider": name, "ok": True, "count": 0, "note": ""})
        if isinstance(result, Exception):
            entry["ok"] = False
            entry["note"] = str(result)[:80] or type(result).__name__
            continue
        for cand in result:
            key = url_key(cand.url)
            if not key or key == exclude_key or key in pool:
                continue
            pool[key] = cand
            entry["count"] += 1

    ordered = list(pool.values())
    for cand in ordered:
        cand.relevance = title_relevance(title, cand.title, cand.snippet)
    ordered.sort(key=lambda c: (-c.relevance, 0 if "mp.weixin.qq.com" in c.url else 1))

    return ordered[:max_candidates], list(status.values())


def url_key(url: str) -> str:
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if "mp.weixin.qq.com" in parsed.netloc:
        params = dict(urllib.parse.parse_qsl(parsed.query))
        if params.get("mid"):
            return f"wx:{params.get('__biz', '')}:{params.get('mid')}:{params.get('idx', '')}"
        return "wx:" + parsed.path
    return f"{parsed.netloc}{parsed.path}".rstrip("/")
