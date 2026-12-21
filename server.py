"""公众号文章查重站 —— 后端服务（FastAPI）。

启动：python server.py  →  http://127.0.0.1:8848（同一局域网可用 http://<本机IP>:8848）
"""
from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))

import fetcher  # noqa: E402
from pipeline import DedupEngine  # noqa: E402
from store import Store  # noqa: E402

WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
PORT = 8848

app = FastAPI(title="公众号文章查重", docs_url="/api/docs", openapi_url="/api/openapi.json")
store = Store(DATA_DIR / "dedup.db")
engine = DedupEngine(store)

IMG_CACHE: dict[str, tuple[bytes, str]] = {}
IMG_CACHE_ORDER: list[str] = []


class CheckRequest(BaseModel):
    url: str


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True, "corpus": store.stats(), "version": "1.0.0"}


@app.post("/api/check")
async def check(payload: CheckRequest) -> JSONResponse:
    raw = (payload.url or "").strip()
    if not raw:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "EMPTY", "title": "还没有填写链接",
                               "message": "请先粘贴一条公众号文章链接。", "hint": ""}},
        )
    task = engine.create_task(raw)
    asyncio.create_task(engine.run(task))
    return JSONResponse({"taskId": task.id, "status": task.status, "progress": task.progress,
                         "stages": task.stages, "logs": []})


@app.get("/api/task/{task_id}")
async def task_state(task_id: str) -> JSONResponse:
    task = engine.tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return JSONResponse(task.to_dict())


@app.get("/api/img")
async def image_proxy(u: str = Query(...), r: str = Query("")) -> Response:
    """把公众号图片代理出来：mmbiz 的图带 referer 才能稳定访问。"""
    cached = IMG_CACHE.get(u)
    if cached:
        return Response(content=cached[0], media_type=cached[1], headers={"Cache-Control": "public, max-age=86400"})

    referer = "https://mp.weixin.qq.com/" if "qpic.cn" in u else (r or u)
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            resp = await client.get(
                u,
                headers={"User-Agent": fetcher.UA, "Referer": referer, "Accept": "image/*,*/*;q=0.8"},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"图片拉取失败：{type(exc).__name__}") from exc

    if resp.status_code >= 400 or not resp.content:
        raise HTTPException(status_code=resp.status_code, detail="图片不可访问")

    media_type = resp.headers.get("content-type", "image/jpeg").split(";")[0]
    if not media_type.startswith("image/"):
        media_type = "image/jpeg"

    IMG_CACHE[u] = (resp.content, media_type)
    IMG_CACHE_ORDER.append(u)
    while len(IMG_CACHE_ORDER) > 400:
        IMG_CACHE.pop(IMG_CACHE_ORDER.pop(0), None)
    return Response(content=resp.content, media_type=media_type, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/preview")
async def preview(url: str = Query(...)) -> JSONResponse:
    """只做链接校验 + 元信息预览，不跑完整查重（前端输入框的即时提示用）。"""
    try:
        clean = fetcher.validate_url(url)
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            article = await fetcher.fetch_article(client, clean)
        return JSONResponse({"ok": True, "title": article.title, "account": article.account,
                             "wordCount": article.word_count, "images": len(article.images)})
    except fetcher.FetchError as exc:
        return JSONResponse({"ok": False, "error": exc.to_dict()})


@app.get("/api/corpus")
async def corpus() -> dict:
    return {"ok": True, **store.stats()}


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


def _is_private_lan(ip: str) -> bool:
    parts = ip.split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return False
    a, b = int(parts[0]), int(parts[1])
    return a == 10 or (a == 172 and 16 <= b <= 31) or (a == 192 and b == 168)


def lan_addresses() -> list[str]:
    """列出本机可被同一局域网访问的 IPv4 地址。

    只优先报 192.168 / 10. / 172.16-31 这类内网地址，虚拟网卡（如 VPN 的 26.x）不占版面；
    若一个内网地址都没有，则退回全部非回环地址，避免漏掉非常规网段。
    """
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found:
                found.append(ip)
    except OSError:
        pass
    # 兜底：直接问路由表选出来的本机出口地址
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("223.5.5.5", 53))
        ip = probe.getsockname()[0]
        probe.close()
        if ip not in found:
            found.append(ip)
    except OSError:
        pass
    real = [ip for ip in found if not ip.startswith(("127.", "169.254."))]
    private_lan = [ip for ip in real if _is_private_lan(ip)]
    return private_lan or real or ["127.0.0.1"]


def main() -> None:
    port = PORT
    print("=" * 52)
    print("稿查查 · 公众号文章查重站 已启动")
    print(f"  本机访问     http://127.0.0.1:{port}")
    for ip in lan_addresses():
        print(f"  同一网络访问  http://{ip}:{port}")
    print("  （手机 / 其它电脑连同一个 Wi-Fi 或路由器，用上面的地址）")
    print("  Ctrl+C 停止服务")
    print("=" * 52)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")


if __name__ == "__main__":
    main()
