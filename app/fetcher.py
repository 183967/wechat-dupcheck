"""公众号文章抓取与解析。

只做一件事：把一个 mp.weixin.qq.com 文章链接变成结构化的
(标题 / 公众号 / 作者 / 发布时间 / 段落列表 / 图片列表)。
所有失败都转成 FetchError，方便前端给出可读的提示。
"""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode

import httpx

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://mp.weixin.qq.com/",
    "Upgrade-Insecure-Requests": "1",
}

MAX_IMAGES = 20


class FetchError(Exception):
    """带用户可读文案的抓取异常。"""

    def __init__(self, code: str, title: str, message: str, hint: str = ""):
        super().__init__(message)
        self.code = code
        self.title = title
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict:
        return {"code": self.code, "title": self.title, "message": self.message, "hint": self.hint}


@dataclass
class Article:
    url: str
    title: str = ""
    account: str = ""
    author: str = ""
    publish_time: str = ""
    cover: str = ""
    digest: str = ""
    paragraphs: list[str] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.paragraphs)

    @property
    def word_count(self) -> int:
        return sum(len(re.sub(r"\s", "", p)) for p in self.paragraphs)

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "title": self.title,
            "account": self.account,
            "author": self.author,
            "publishTime": self.publish_time,
            "cover": self.cover,
            "digest": self.digest,
            "wordCount": self.word_count,
            "paragraphCount": len(self.paragraphs),
            "paragraphs": self.paragraphs[:200],
            "images": self.images,
        }


# ---------------------------------------------------------------- 链接校验
def validate_url(raw: str) -> str:
    raw = (raw or "").strip().strip("<>\"'")
    raw = raw.replace("\u200b", "").replace("\ufeff", "")
    if not raw:
        raise FetchError("EMPTY", "还没有填写链接", "请把公众号文章链接粘贴到输入框里。")

    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", raw):
        if raw.startswith("mp.weixin.qq.com"):
            raw = "https://" + raw
        else:
            raise FetchError(
                "BAD_URL",
                "这不是一个有效链接",
                "输入的内容看起来不是网址。",
                "请粘贴形如 https://mp.weixin.qq.com/s/xxxxxxxx 的完整链接。",
            )

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        raise FetchError("BAD_URL", "链接协议不支持", f"只支持 http/https 链接，当前是 {parsed.scheme}。")

    if host in ("weixin.qq.com", "www.weixin.qq.com", "channels.weixin.qq.com"):
        raise FetchError(
            "NOT_ARTICLE",
            "这是视频号 / 微信其它页面",
            "查重功能只能解析公众号图文文章。",
            "请在微信里打开公众号文章，点右上角「…」→ 复制链接，再粘贴到这里。",
        )

    if host != "mp.weixin.qq.com":
        raise FetchError(
            "BAD_HOST",
            "只支持公众号文章链接",
            f"当前域名是 {host or '未知'}，不是 mp.weixin.qq.com。",
            "请在文章中复制「复制链接」得到的地址，形如 https://mp.weixin.qq.com/s/xxxxxxxx。",
        )

    path = parsed.path or ""
    if not (path.startswith("/s") or path.startswith("/mp/")):
        raise FetchError(
            "BAD_PATH",
            "链接里没有文章编号",
            "这个地址不像是一篇文章的链接。",
            "文章链接通常以 /s/ 或 /s?__biz= 开头。",
        )

    # 去掉 #rd 之类的锚点，保留必要查询参数
    clean = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
    return clean


# ---------------------------------------------------------------- 抓取
BLOCK_PATTERNS = [
    ("DELETED", "文章已被删除", r"该内容已被发布者删除|此内容因违规无法查看|内容已被删除"),
    ("BLOCKED", "微信要求验证", r"环境异常|完成验证后即可继续访问|请输入验证码|去验证|访问过于频繁"),
    ("NEED_APP", "需要在微信中打开", r"请在微信客户端打开链接|请在微信中打开"),
    ("NOT_FOUND", "文章不存在", r"参数错误|该公众号已迁移|系统错误，请稍后再试"),
]


async def fetch_article(client: httpx.AsyncClient, url: str) -> Article:
    try:
        resp = await client.get(url, headers=BASE_HEADERS, follow_redirects=True, timeout=25)
    except httpx.TimeoutException:
        raise FetchError("TIMEOUT", "抓取超时", "微信服务器响应太慢，本次没能取到文章内容。", "请稍后重试。")
    except httpx.HTTPError as exc:
        raise FetchError("NETWORK", "网络请求失败", f"连接微信服务器时出错：{type(exc).__name__}。", "请检查本机网络后重试。")

    if resp.status_code in (403, 404, 410):
        raise FetchError(
            "HTTP_" + str(resp.status_code),
            "文章无法访问",
            f"微信返回了 {resp.status_code}，文章可能已被删除或仅限特定范围查看。",
            "请在微信里确认链接能正常打开后再试。",
        )
    if resp.status_code >= 400:
        raise FetchError("HTTP_" + str(resp.status_code), "抓取被拒绝", f"微信返回状态码 {resp.status_code}。")

    page = resp.text or ""
    if len(page) < 600:
        raise FetchError("EMPTY_PAGE", "页面内容为空", "微信返回的页面几乎是空的，可能是链接失效。")

    # 注意：正常文章页的脚本里也带着「请在微信客户端打开链接」等文案，
    # 所以先看正文是否存在，正文不存在时再据此判断失败原因。
    has_content = 'id="js_content"' in page or 'class="rich_media_content' in page
    if not has_content:
        for code, title, pattern in BLOCK_PATTERNS:
            if re.search(pattern, page):
                raise FetchError(code, title, "这篇文章当前无法直接读取正文，查重无法继续。",
                                 "请在微信中重新打开文章、复制一次最新链接后重试；若文章已删除则无法查重。")
        raise FetchError("NO_CONTENT", "没有找到正文", "页面里没有公众号正文区域，可能不是图文文章。")

    article = Article(url=url)
    article.title = _pick_title(page)
    article.account = _pick_var(page, ["nickname", "nick_name", "user_name"]) or _pick_by_id(page, "js_name")
    article.author = _pick_var(page, ["author"]) or article.account
    article.publish_time = _pick_time(page)
    article.digest = _pick_meta(page, "og:description") or _pick_var(page, ["msg_desc"])
    article.cover = _pick_meta(page, "og:image")

    content = _extract_content_block(page)
    article.paragraphs = extract_paragraphs(content)
    article.images = extract_images(content, cover=article.cover)

    if not article.paragraphs and not article.images:
        raise FetchError("NO_CONTENT", "正文是空的", "这条链接没有解析出文字或图片内容。",
                         "可能是纯图片推文或被微信限制了访问。")
    return article


# ---------------------------------------------------------------- 解析工具
def _unescape(s: str) -> str:
    s = html.unescape(s or "")
    s = s.replace("\\x26", "&").replace("\\x3d", "=").replace("\\/", "/")
    s = s.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
    return s.strip()


def _pick_meta(page: str, prop: str) -> str:
    m = re.search(rf'<meta[^>]+property=["\']{re.escape(prop)}["\'][^>]+content=["\'](.*?)["\']', page, re.S)
    if not m:
        m = re.search(rf'<meta[^>]+content=["\'](.*?)["\'][^>]+property=["\']{re.escape(prop)}["\']', page, re.S)
    return _unescape(m.group(1)) if m else ""


def _pick_var(page: str, names: list[str]) -> str:
    for name in names:
        m = re.search(rf'var\s+{name}\s*=\s*(["\'])(.*?)\1\s*[;\n]', page, re.S)
        if m and _unescape(m.group(2)):
            return _unescape(m.group(2))
        m = re.search(rf'{name}\s*[:=]\s*["\']([^"\']{{1,80}})["\']', page)
        if m and _unescape(m.group(1)):
            return _unescape(m.group(1))
    return ""


def _pick_by_id(page: str, dom_id: str) -> str:
    m = re.search(rf'id=["\']{dom_id}["\'][^>]*>(.*?)</', page, re.S)
    if not m:
        return ""
    return _unescape(re.sub(r"<[^>]+>", "", m.group(1)))


def _pick_title(page: str) -> str:
    for value in (
        _pick_meta(page, "og:title"),
        _pick_var(page, ["msg_title"]),
        _pick_by_id(page, "activity-name"),
    ):
        if value:
            return value.strip()
    m = re.search(r"<title>(.*?)</title>", page, re.S)
    return _unescape(m.group(1)) if m else "未命名文章"


def _pick_time(page: str) -> str:
    m = re.search(r'var\s+ct\s*=\s*["\'](\d{10})["\']', page)
    if not m:
        m = re.search(r'var\s+create_time\s*=\s*["\'](\d{10})["\']', page)
    if m:
        ts = int(m.group(1))
        if 1_000_000_000 < ts < 4_000_000_000:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    m = re.search(r'id="publish_time"[^>]*>(.*?)<', page, re.S)
    if m:
        return _unescape(m.group(1))
    return ""


def _extract_content_block(page: str) -> str:
    """取 #js_content 这个 div 的完整 HTML（按标签层级配平）。"""
    match = re.search(r'id=["\']js_content["\']', page)
    if not match:
        match = re.search(r'class=["\'][^"\']*rich_media_content', page)
    if not match:
        return page

    start = page.rfind("<div", 0, match.start())
    if start < 0:
        start = match.start()

    depth = 0
    i = start
    open_re = re.compile(r"<div\b", re.I)
    close_re = re.compile(r"</div\s*>", re.I)
    while i < len(page):
        o = open_re.search(page, i)
        c = close_re.search(page, i)
        if c is None:
            break
        if o is not None and o.start() < c.start():
            depth += 1
            i = o.end()
        else:
            depth -= 1
            i = c.end()
            if depth == 0:
                return page[start:i]
    return page[start:start + 400_000]


_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_SPLIT = re.compile(r"</(?:p|section|div|blockquote|li|h[1-6]|td|tr)>|<br\s*/?>", re.I)


def extract_paragraphs(content_html: str) -> list[str]:
    """把正文 HTML 拆成段落文本，保留顺序，过滤纯装饰行。"""
    raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", content_html, flags=re.S | re.I)
    raw = re.sub(r"<img[^>]*>", " ", raw, flags=re.I)
    chunks = _BLOCK_SPLIT.split(raw)
    out: list[str] = []
    for chunk in chunks:
        text = _unescape(_TAG_RE.sub("", chunk))
        text = re.sub(r"[ \t\u3000]+", " ", text).strip()
        if not text:
            continue
        # 去掉「点击上方蓝字关注」之类的固定引导语
        if re.fullmatch(r"[·\-—_=*\s]{1,10}", text):
            continue
        out.append(text)

    # 合并过短的碎片，避免段落列表被拆得太碎
    merged: list[str] = []
    buffer = ""
    for text in out:
        if len(re.sub(r"\s", "", text)) < 12 and len(merged) > 0 and not re.search(r"[。！？!?：:]$", text):
            buffer += text
            if len(re.sub(r"\s", "", buffer)) >= 40:
                merged.append(buffer.strip())
                buffer = ""
            continue
        if buffer:
            merged.append(buffer.strip())
            buffer = ""
        merged.append(text)
    if buffer:
        merged.append(buffer.strip())
    return merged


def normalize_img_url(url: str) -> str:
    url = _unescape(url)
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("http"):
        return ""
    parsed = urlparse(url)
    if "qpic.cn" in parsed.netloc:
        keep = [(k, v) for k, v in parse_qsl(parsed.query) if k in ("wx_fmt",)]
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode(keep), ""))
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))


def extract_images(content_html: str, cover: str = "") -> list[dict]:
    images: list[dict] = []
    seen: set[str] = set()

    for tag in re.findall(r"<img\b[^>]*>", content_html, re.I):
        def attr(name: str) -> str:
            m = re.search(rf'{name}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
            return m.group(1) if m else ""

        src = attr("data-src") or attr("data-original") or attr("src")
        url = normalize_img_url(src)
        if not url or url.startswith("data:"):
            continue
        try:
            width = int(float(attr("data-w") or 0))
        except ValueError:
            width = 0
        ratio = 0.0
        try:
            ratio = float(attr("data-ratio") or 0)
        except ValueError:
            ratio = 0.0
        height = int(width * ratio) if width and 0 < ratio < 5 else 0
        if width and width < 120:  # 表情、点赞图标之类
            continue
        key = url.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        images.append({"url": url, "width": width, "height": height, "role": "body"})
        if len(images) >= MAX_IMAGES:
            break

    cover_url = normalize_img_url(cover) if cover else ""
    if cover_url and cover_url.split("?")[0] not in seen:
        images.insert(0, {"url": cover_url, "width": 0, "height": 0, "role": "cover"})
    return images
