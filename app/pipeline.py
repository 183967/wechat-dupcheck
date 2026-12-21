"""查重任务编排：抓取 → 指纹 → 全网候选 → 文字比对 → 图片比对 → 报告。"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote, urljoin, urlparse

import httpx

import fetcher
import imagehash
import textsim
import websearch
from fetcher import Article, FetchError
from store import Store

STAGE_DEFS = [
    ("validate", "校验链接"),
    ("fetch", "抓取正文"),
    ("extract", "提取文字与图片"),
    ("discover", "检索全网候选"),
    ("text", "文字查重"),
    ("image", "图片查重"),
    ("report", "汇总报告"),
]

TEXT_DUP_THRESHOLD = 45.0     # 段落相似度达到多少算「重复段落」
MIN_MATCH_CHARS = 18
IMAGE_HASH_LIMIT = 18          # 单篇最多算几张图的指纹
CANDIDATE_LIMIT = 9            # 最多抓几篇候选页面
CANDIDATE_IMAGE_LIMIT = 4       # 每篇候选取前几张图算指纹
CANDIDATE_IMAGE_DOCS = 3       # 只对最相关的前几篇候选算图片指纹

IMG_HEADERS = {
    "User-Agent": fetcher.UA,
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
}

# 这些站点普遍会拦非浏览器访问，403 属于正常现象，单独给出更准确的说法
ANTIBOT_HOSTS = (
    "zhihu.com", "xiaohongshu.com", "weibo.com", "weibo.cn",
    "douban.com", "bilibili.com", "toutiao.com", "kuaishou.com",
)

FAIL_LABELS = {
    "blocked": "站点拒绝访问",
    "ssl": "证书校验失败",
    "timeout": "响应超时",
    "network": "连接被中断",
    "empty": "页面内容过少",
    "http": "返回错误状态",
    "notext": "没有抽到正文",
    "short": "正文过短",
    "other": "其它异常",
}


def _is_ssl_error(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}".lower()
    return "certificate" in text or "ssl" in text


NETWORK_HINTS = ("connect", "reset", "disconnect", "eof", "broken pipe", "remoteprotocol", "getaddrinfo")


def explain_failure(url: str, reason: str) -> dict:
    """把抓取异常翻成人能读懂的原因，前端按这个分组展示。"""
    raw = reason or ""
    text = raw.lower()
    host = urlparse(url).netloc.lower()
    if "certificate" in text or "ssl" in text:
        code = "ssl"
    elif "timeout" in text or "timed out" in text:
        code = "timeout"
    elif "403" in text or "401" in text or "429" in text:
        code = "blocked"
    elif "内容过少" in raw:
        code = "empty"
    elif any(h in text for h in NETWORK_HINTS):
        code = "network"
    elif "http" in text:
        code = "http"
    elif "没有抽取到正文" in raw:
        code = "notext"
    elif "正文过短" in raw:
        code = "short"
    else:
        code = "other"
    label = FAIL_LABELS[code]
    if code == "blocked" and any(h in host for h in ANTIBOT_HOSTS):
        label = "站点反爬拦截"
    return {"code": code, "label": label, "host": host}


class Task:
    def __init__(self, url: str):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.status = "running"          # running | done | error
        self.progress = 0
        self.stage = "validate"
        self.stages = [{"key": k, "label": label, "state": "idle"} for k, label in STAGE_DEFS]
        self.logs: list[dict] = []
        self.result: dict | None = None
        self.error: dict | None = None
        self.started_at = time.time()
        self.finished_at: float | None = None

    # ---------------------------------------------------------- 状态更新
    def _mark(self, key: str, state: str) -> None:
        for stage in self.stages:
            if stage["key"] == key:
                stage["state"] = state
                break

    def enter(self, key: str, progress: int) -> None:
        order = [k for k, _ in STAGE_DEFS]
        idx = order.index(key)
        for k in order[:idx]:
            self._mark(k, "done")
        self._mark(key, "active")
        self.stage = key
        self.progress = max(self.progress, progress)

    def log(self, message: str, level: str = "info") -> None:
        self.logs.append({"t": round(time.time() - self.started_at, 1), "msg": message, "level": level})

    def to_dict(self) -> dict:
        payload = {
            "taskId": self.id,
            "status": self.status,
            "progress": self.progress,
            "stage": self.stage,
            "stages": self.stages,
            "logs": self.logs[-40:],
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1),
        }
        if self.result:
            payload["result"] = self.result
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass
class Doc:
    url: str
    title: str = ""
    account: str = ""
    provider: str = ""
    kind: str = "web"            # web | corpus
    paragraphs: list[str] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)
    norm_text: str = ""
    shingles: set = field(default_factory=set)
    distance: int = 0
    relevance: float = 0.0


class DedupEngine:
    def __init__(self, store: Store):
        self.store = store
        self.tasks: dict[str, Task] = {}

    # ---------------------------------------------------------- 任务管理
    def create_task(self, url: str) -> Task:
        task = Task(url)
        self.tasks[task.id] = task
        self._gc()
        return task

    def _gc(self) -> None:
        if len(self.tasks) <= 60:
            return
        stale = sorted(self.tasks.values(), key=lambda t: t.started_at)[:20]
        for task in stale:
            if task.status != "running":
                self.tasks.pop(task.id, None)

    # ---------------------------------------------------------- 主流程
    async def run(self, task: Task) -> None:
        try:
            async with httpx.AsyncClient(http2=False, timeout=25) as client:
                await self._pipeline(task, client)
        except FetchError as exc:
            task.status = "error"
            task.error = exc.to_dict()
            task.log(exc.message, "error")
        except Exception as exc:  # noqa: BLE001 - 兜底，避免任务卡在 running
            task.status = "error"
            task.error = {
                "code": "INTERNAL",
                "title": "查重过程出错了",
                "message": f"{type(exc).__name__}: {exc}",
                "hint": "可以重试一次；若持续报错，请把这个提示发给我。",
            }
            task.log(f"内部错误：{type(exc).__name__}", "error")
        finally:
            task.finished_at = task.finished_at or time.time()
            if task.status == "running":
                task.status = "done"
            for stage in task.stages:
                if stage["state"] == "active":
                    stage["state"] = "done" if task.status == "done" else "error"

    async def _pipeline(self, task: Task, client: httpx.AsyncClient) -> None:
        started = time.time()

        task.enter("validate", 4)
        url = fetcher.validate_url(task.url)
        task.log("链接格式校验通过")

        task.enter("fetch", 12)
        task.log("正在请求微信服务器…")
        article = await fetcher.fetch_article(client, url)
        task.log(f"已取到文章《{article.title}》")

        task.enter("extract", 26)
        body_images = [img for img in article.images if img.get("role") == "body"]
        task.log(f"正文解析完成：{len(article.paragraphs)} 段、{len(body_images)} 张配图")
        if not body_images:
            task.log("这篇文章没有正文配图，图片查重将跳过", "warn")

        units = textsim.paragraphs_for_check(article.paragraphs)
        norm_units = [textsim.normalize_with_map(u)[0] for u in units]
        total_norm = max(1, len(textsim.normalize_with_map(article.text)[0]))
        task.log(f"切成 {len(units)} 个比对单元（共 {total_norm} 字）")

        task.enter("discover", 38)
        candidates, provider_status = await websearch.find_candidates(
            client, article.title, article.paragraphs, url, max_candidates=CANDIDATE_LIMIT
        )
        usable = [p for p in provider_status if p.get("ok")]
        task.log(
            f"检索词 {len(websearch.build_queries(article.title, article.paragraphs))} 组，"
            f"候选 {len(candidates)} 篇；可用搜索引擎 {len(usable)}/{len(provider_status)}"
        )

        corpus_pages = self.store.similar_pages(article.text, websearch.url_key(url))
        if corpus_pages:
            task.log(f"本地指纹库命中候选 {len(corpus_pages)} 篇")

        task.enter("discover", 46)
        docs, failed = await self._load_docs(task, client, candidates, corpus_pages)

        task.enter("text", 58)
        text_matches, doc_scores, text_score = self._compare_text(units, norm_units, total_norm, docs)
        dup_paragraphs = len(text_matches)
        task.log(f"文字比对完成：{dup_paragraphs} 段重复，文字相似度 {text_score:.1f}%")

        task.enter("image", 74)
        image_entries, image_score, dup_images, image_fps = await self._compare_images(
            task, client, article, docs
        )
        task.log(f"图片比对完成：{dup_images}/{len(image_entries)} 张命中，最高相似率 {image_score:.1f}%")

        task.enter("report", 92)
        result = self._build_result(
            task, article, url, text_matches, doc_scores, text_score,
            image_entries, image_score, dup_images, docs, failed, provider_status,
            len(units), total_norm, started, candidate_total=len(candidates),
        )

        # 入库：本次文章 + 指纹，供下次查重比对
        try:
            self._persist(article, url, image_fps)
            task.log("本次文章已写入本地指纹库")
        except Exception as exc:  # noqa: BLE001
            task.log(f"写入指纹库失败：{type(exc).__name__}", "warn")

        task.progress = 100
        for stage in task.stages:
            stage["state"] = "done"
        task.result = result
        task.status = "done"

    # ---------------------------------------------------------- 候选加载
    async def _load_docs(self, task: Task, client, candidates, corpus_pages) -> tuple[list[Doc], list[dict]]:
        docs: list[Doc] = []
        failed: list[dict] = []

        for page in corpus_pages:
            docs.append(
                Doc(
                    url=page["url"],
                    title=page["title"] or "库内文章",
                    account=page.get("account") or "",
                    provider="本地指纹库",
                    kind="corpus",
                    paragraphs=page["text"].split("\n"),
                    distance=page.get("distance", 0),
                    relevance=1.0 - page.get("distance", 0) / 64.0,
                )
            )

        semaphore = asyncio.Semaphore(5)

        async def worker(cand: websearch.Candidate) -> Doc | None:
            async with semaphore:
                try:
                    return await self._fetch_candidate(client, cand)
                except Exception as exc:  # noqa: BLE001
                    failed.append({
                        "url": cand.url,
                        "title": cand.title,
                        "provider": cand.provider,
                        "reason": (f"{type(exc).__name__}: {exc}".strip())[:120],
                    })
                    return None

        loaded = await asyncio.gather(*(worker(c) for c in candidates)) if candidates else []
        for doc in loaded:
            if not doc:
                continue
            if len(doc.paragraphs) == 0:
                failed.append({"url": doc.url, "title": doc.title, "reason": "没有抽取到正文"})
                continue
            docs.append(doc)

        # 统一补算规范化正文（库内候选是直接构造的，也必须算）
        kept: list[Doc] = []
        for doc in docs:
            if not doc.norm_text:
                doc.norm_text = textsim.normalize_with_map("\n".join(doc.paragraphs))[0]
            if len(doc.norm_text) < 80:
                if doc.kind == "web":
                    failed.append({"url": doc.url, "title": doc.title, "reason": "正文过短，无法比对"})
                continue
            doc.shingles = textsim.ngrams(doc.norm_text, 3)
            kept.append(doc)
        docs = kept

        for item in failed:
            item.update(explain_failure(item.get("url", ""), item.get("reason", "")))
            task.log(f"跳过候选：{item.get('label')}（{item.get('host') or '未知站点'}）", "warn")

        if candidates:
            task.log(f"候选页面抓取：成功 {len([d for d in docs if d.kind == 'web'])} 篇，失败 {len(failed)} 篇")
        return docs, failed

    async def _fetch_candidate_once(self, client: httpx.AsyncClient, cand: websearch.Candidate) -> Doc:
        if "mp.weixin.qq.com" in cand.url:
            art = await fetcher.fetch_article(client, cand.url)
            return Doc(
                url=art.url,
                title=art.title or cand.title,
                account=art.account,
                provider=cand.provider,
                kind="web",
                paragraphs=art.paragraphs,
                images=[img for img in art.images if img.get("role") == "body"][:CANDIDATE_IMAGE_LIMIT],
                relevance=cand.relevance,
            )
        return await self._load_generic_doc(client, cand)

    async def _fetch_candidate(self, client: httpx.AsyncClient, cand: websearch.Candidate) -> Doc:
        """并发抓 9 篇时候选站点常把连接直接掐断（ConnectError/RemoteProtocolError），
        这类瞬时故障重试一次基本都能成，不重试就等于白丢一篇候选。"""
        attempts = 2
        last: Exception | None = None
        for i in range(attempts):
            try:
                return await self._fetch_candidate_once(client, cand)
            except httpx.TransportError as exc:  # 连接被重置 / 读超时 / 协议中断
                last = exc
                if i + 1 < attempts:
                    await asyncio.sleep(0.7)
        raise last  # type: ignore[misc]

    async def _load_generic_doc(self, client: httpx.AsyncClient, cand: websearch.Candidate) -> Doc:
        """非公众号页面：退化成通用正文抽取，够做指纹比对即可。"""
        headers = {**websearch.SEARCH_HEADERS, "Referer": "https://www.so.com/"}
        try:
            resp = await client.get(cand.url, headers=headers, timeout=18, follow_redirects=True)
        except httpx.HTTPError as exc:
            # 证书过期的站点很常见；这里只做公开只读抓取，单独放行一次重试
            if not _is_ssl_error(exc):
                raise
            async with httpx.AsyncClient(verify=False, timeout=18, follow_redirects=True) as insecure:
                resp = await insecure.get(cand.url, headers=headers)
        page = resp.text or ""
        if resp.status_code >= 400:
            raise RuntimeError(f"HTTP {resp.status_code}")
        if len(page) < 400:
            raise RuntimeError("页面内容过少（可能是登录墙或空响应）")

        title = cand.title
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S)
        if m:
            title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip() or title

        body = page
        body = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", body, flags=re.S | re.I)
        article_match = re.search(r"<article[^>]*>(.*?)</article>", body, re.S | re.I)
        if article_match:
            body = article_match.group(1)

        paragraphs = fetcher.extract_paragraphs(body)
        paragraphs = [p for p in paragraphs if len(re.sub(r"\s", "", p)) >= 12][:80]

        images: list[dict] = []
        for tag in re.findall(r"<img\b[^>]*>", body, re.I)[:CANDIDATE_IMAGE_LIMIT]:
            sm = re.search(r'(?:data-src|data-original|src)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
            if not sm:
                continue
            raw = sm.group(1)
            if raw.startswith("//"):
                raw = "https:" + raw
            img_url = fetcher.normalize_img_url(urljoin(cand.url, raw))
            if not img_url or img_url.startswith("data:"):
                continue
            images.append({"url": img_url, "width": 0, "height": 0, "role": "body"})

        return Doc(
            url=str(resp.url),
            title=title[:120],
            provider=cand.provider,
            kind="web",
            paragraphs=paragraphs,
            images=images[:CANDIDATE_IMAGE_LIMIT],
            relevance=cand.relevance,
        )

    # ---------------------------------------------------------- 文字比对
    def _compare_text(self, units, norm_units, total_norm, docs) -> tuple[list[dict], list[dict], float]:
        best_per_unit: list[dict] = []
        doc_hits: dict[str, dict] = {}

        for idx, (unit, norm) in enumerate(zip(units, norm_units)):
            best: dict | None = None
            for doc in docs:
                if not doc.norm_text:
                    continue
                size, unit_start, doc_start = textsim.find_best_match(norm, doc.norm_text)
                if size < MIN_MATCH_CHARS:
                    continue
                score = min(100.0, size / max(1, len(norm)) * 100)
                if best is None or score > best["score"]:
                    span_len = min(size, max(0, len(norm) - unit_start))
                    best = {
                        "index": idx,
                        "text": unit,
                        "score": round(score, 1),
                        "matchedChars": size,
                        "matchSpan": textsim.locate_in_original(unit, unit_start, span_len),
                        "sourceSnippet": doc.norm_text[max(0, doc_start - 8): doc_start + size + 8],
                        "source": {
                            "title": doc.title,
                            "url": doc.url,
                            "provider": doc.provider,
                            "kind": doc.kind,
                            "account": doc.account,
                        },
                        "_docKey": doc.url,
                    }
            if best and best["score"] >= TEXT_DUP_THRESHOLD:
                entry = doc_hits.setdefault(best["_docKey"], {"doc": None, "chars": 0, "paragraphs": 0})
                entry["chars"] += best["matchedChars"]
                entry["paragraphs"] += 1
                best_per_unit.append(best)

        matched_chars = sum(item["matchedChars"] for item in best_per_unit)
        text_score = min(100.0, matched_chars / total_norm * 100) if total_norm else 0.0

        doc_scores: list[dict] = []
        for doc in docs:
            hit = doc_hits.get(doc.url)
            similarity = (hit["chars"] / total_norm * 100) if hit else 0.0
            doc_scores.append(
                {
                    "title": doc.title,
                    "url": doc.url,
                    "provider": doc.provider,
                    "kind": doc.kind,
                    "account": doc.account,
                    "paragraphs": hit["paragraphs"] if hit else 0,
                    "matchedChars": hit["chars"] if hit else 0,
                    "similarity": round(similarity, 1),
                    "relevance": round(doc.relevance, 2),
                }
            )
        doc_scores.sort(key=lambda item: -item["similarity"])

        for item in best_per_unit:
            item.pop("_docKey", None)
        best_per_unit.sort(key=lambda item: (-item["score"], item["index"]))
        return best_per_unit, doc_scores, round(text_score, 1)

    # ---------------------------------------------------------- 图片比对
    async def _compare_images(self, task: Task, client, article: Article, docs: list[Doc]):
        body_images = [img for img in article.images if img.get("role") == "body"][:IMAGE_HASH_LIMIT]
        if not body_images:
            return [], 0.0, 0, []

        fingerprints = await asyncio.gather(
            *(self._hash_url(client, img["url"], article.url) for img in body_images)
        )

        # 候选页面图片指纹（只对最相关的几篇做，控制耗时）
        priority_docs = sorted(
            [d for d in docs if d.images], key=lambda d: (0 if d.kind == "corpus" else 1, -d.relevance)
        )[:CANDIDATE_IMAGE_DOCS]
        pending = []
        for doc in priority_docs:
            for img in doc.images[:CANDIDATE_IMAGE_LIMIT]:
                pending.append((doc, img, self._hash_url(client, img["url"], doc.url)))
        hashed = await asyncio.gather(*(p[2] for p in pending)) if pending else []
        for (doc, img, _), fp in zip(pending, hashed):
            img["fp"] = fp

        corpus_images = self.store.page_images(exclude_key=websearch.url_key(article.url))
        corpus_fps = [
            (
                row,
                imagehash.Fingerprint(
                    dhash=row["dhash"],
                    ahash=row["ahash"],
                    gray=row["gray"] or b"",
                    width=row["width"],
                    height=row["height"],
                    ratio=(row["width"] / row["height"]) if row["height"] else 1.0,
                ),
            )
            for row in corpus_images
            if row["dhash"] is not None
        ]

        entries: list[dict] = []
        fps: list = []
        best_scores: list[float] = []
        dup_count = 0

        for idx, (img, fp) in enumerate(zip(body_images, fingerprints)):
            entry = {
                "index": idx,
                "url": img["url"],
                "proxy": "/api/img?u=" + quote(img["url"], safe="") + "&r=" + quote(article.url, safe=""),
                "width": img.get("width") or 0,
                "height": img.get("height") or 0,
                "hashed": bool(fp),
                "best": None,
            }
            fps.append((img["url"], fp))
            if not fp:
                entry["note"] = "图片下载失败，未能计算指纹"
                entries.append(entry)
                continue

            candidates: list[dict] = []

            # 1) 同一篇里的重复图
            for prev in entries:
                prev_fp = prev.get("_fp")
                if not prev_fp:
                    continue
                result = imagehash.similarity(fp, prev_fp)
                if result["score"] >= 78:
                    candidates.append(
                        {
                            "score": result["score"],
                            "scope": "reuse-in-article",
                            "sourceTitle": "本篇内重复",
                            "sourceUrl": article.url,
                            "sourceThumb": prev["url"],
                            "sourceProxy": prev["proxy"],
                            "distance": result["dhashDistance"],
                        }
                    )

            # 2) 候选页面图
            for doc in priority_docs:
                for other in doc.images:
                    other_fp = other.get("fp")
                    if not other_fp:
                        continue
                    result = imagehash.similarity(fp, other_fp)
                    if result["score"] >= 65:
                        candidates.append(
                            {
                                "score": result["score"],
                                "scope": "web" if doc.kind == "web" else "corpus",
                                "sourceTitle": doc.title,
                                "sourceUrl": doc.url,
                                "sourceThumb": other["url"],
                                "sourceProxy": "/api/img?u=" + quote(other["url"], safe="") + "&r=" + quote(doc.url, safe=""),
                                "distance": result["dhashDistance"],
                            }
                        )

            # 3) 本地指纹库
            for row, other_fp in corpus_fps:
                if abs((fp.ratio or 1) - (other_fp.ratio or 1)) > 0.5:
                    continue
                result = imagehash.similarity(fp, other_fp)
                if result["score"] >= 70:
                    candidates.append(
                        {
                            "score": result["score"],
                            "scope": "corpus",
                            "sourceTitle": row["page_title"] or "库内文章",
                            "sourceUrl": row["page_url"],
                            "sourceThumb": row["img_url"],
                            "sourceProxy": "/api/img?u=" + quote(row["img_url"], safe="") + "&r=" + quote(row["page_url"] or "", safe=""),
                            "distance": result["dhashDistance"],
                        }
                    )

            if candidates:
                candidates.sort(key=lambda c: -c["score"])
                best = candidates[0]
                code, label = imagehash.judge(best["score"])
                best["label"] = label
                best["code"] = code
                best["candidateCount"] = len(candidates)
                entry["best"] = best
                if best["scope"] != "reuse-in-article":
                    best_scores.append(best["score"])
                    if best["score"] >= 78:
                        dup_count += 1
                else:
                    best_scores.append(0.0)
            entry["_fp"] = fp
            entries.append(entry)

        for entry in entries:
            entry.pop("_fp", None)

        image_score = max(best_scores) if best_scores else 0.0
        return entries, round(image_score, 1), dup_count, fps

    async def _hash_url(self, client: httpx.AsyncClient, url: str, page_url: str):
        try:
            referer = "https://mp.weixin.qq.com/" if "qpic.cn" in url else (page_url or url)
            resp = await client.get(
                url,
                headers={**IMG_HEADERS, "Referer": referer},
                timeout=20,
                follow_redirects=True,
            )
            if resp.status_code >= 400 or len(resp.content) < 1024:
                return None
            return await asyncio.to_thread(imagehash.fingerprint, resp.content)
        except Exception:  # noqa: BLE001
            return None

    # ---------------------------------------------------------- 入库
    def _persist(self, article: Article, url: str, image_fps: list) -> None:
        key = websearch.url_key(url)
        self.store.upsert_page(key, url, article.title, article.account, article.text)
        payload = [{"url": img_url, "fp": fp} for img_url, fp in image_fps if fp is not None]
        if payload:
            self.store.add_images(key, url, article.title, payload)

    # ---------------------------------------------------------- 报告
    def _build_result(
        self, task, article, url, text_matches, doc_scores, text_score,
        image_entries, image_score, dup_images, docs, failed, provider_status,
        unit_count, total_norm, started, candidate_total: int = 0,
    ) -> dict:
        has_images = bool(image_entries)
        # 只把「达到重复/高度相似」的图片计入总分；65%~78% 的疑似相似仅作提示，
        # 避免公众号普遍共用的模板装饰图、编辑器分割线把总分拉高。
        effective_image = max(
            [
                entry["best"]["score"]
                for entry in image_entries
                if entry.get("best") and entry["best"]["scope"] != "reuse-in-article"
                and entry["best"]["score"] >= 78
            ]
            or [0.0]
        )
        if has_images:
            overall = round(text_score * 0.65 + effective_image * 0.35, 1)
            formula = (
                "总体相似度 = 文字相似度 × 0.65 + 有效图片相似率 × 0.35"
                "（图片相似率低于 78% 只作提示，不计入总分）"
            )
        else:
            overall = round(text_score, 1)
            formula = "本篇无配图，总体相似度 = 文字相似度"

        if overall >= 80:
            level, verdict = "critical", "高度重复"
        elif overall >= 55:
            level, verdict = "high", "中度重复"
        elif overall >= 30:
            level, verdict = "medium", "轻度相似"
        else:
            level, verdict = "low", "疑似原创"

        web_docs = [d for d in docs if d.kind == "web"]
        corpus_docs = [d for d in docs if d.kind == "corpus"]
        sources = [s for s in doc_scores if s["similarity"] >= 10 or s["paragraphs"] > 0]

        noticed = []
        if not web_docs:
            noticed.append("本次没有抓到可比对的公网候选页面，文字查重主要依赖本地指纹库。")
        if failed:
            buckets: dict[str, list[str]] = {}
            for item in failed:
                buckets.setdefault(item.get("label", "其它异常"), []).append(item.get("host", ""))
            parts = []
            for label, hosts in sorted(buckets.items(), key=lambda kv: -len(kv[1])):
                uniq = [h for h in dict.fromkeys(hosts) if h]
                detail = "（" + "、".join(uniq) + "）" if 0 < len(uniq) <= 3 else ""
                parts.append(f"{label} {len(hosts)} 篇{detail}")
            noticed.append(
                f"{len(failed)} 篇候选页面没能参与比对：" + "；".join(parts)
                + "。这几篇的实际内容未计入统计，结果只会偏保守、不会多报重复。"
            )
        limited = [p["provider"] for p in provider_status if not p.get("ok")]
        if limited:
            noticed.append("以下搜索引擎本次不可用：" + "、".join(limited) + "，结果可能不完整。")

        task.log("报告生成完成")
        return {
            "article": article.to_dict(),
            "summary": {
                "overall": overall,
                "level": level,
                "verdict": verdict,
                "textScore": text_score,
                "imageScore": image_score,
                "imageEffective": round(effective_image, 1),
                "imageCovered": has_images,
                "formula": formula,
                "dupParagraphs": len(text_matches),
                "unitCount": unit_count,
                "matchedChars": sum(m["matchedChars"] for m in text_matches),
                "totalChars": total_norm,
                "dupImages": dup_images,
                "imageCount": len(image_entries),
                "webSources": len([s for s in sources if s["kind"] == "web" and s["paragraphs"] > 0]),
                "corpusSources": len([s for s in sources if s["kind"] == "corpus" and s["paragraphs"] > 0]),
                "corpusSize": self.store.stats(),
                "notes": noticed,
            },
            "textMatches": text_matches,
            "imageMatches": image_entries,
            "sources": sources[:20],
            "search": {
                "providers": provider_status,
                "queries": websearch.build_queries(article.title, article.paragraphs),
                "candidateCount": candidate_total or len(docs),
                "candidateTotal": candidate_total,
                "docsLoaded": len(docs),
                "webCount": len(web_docs),
                "corpusCount": len(corpus_docs),
                "failed": failed[:12],
                "failedCount": len(failed),
            },
            "timings": {"total": round(time.time() - started, 1)},
        }
