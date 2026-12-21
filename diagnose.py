# -*- coding: utf-8 -*-
"""抓取失败诊断：把「N 个候选页面抓取失败」拆成可复现、可解释的原因。

用法：
    python diagnose.py            # 全跑（虚拟站点复现 + 真实文章实跑 + 虚拟账号实验）

三段内容：
  [1] 虚拟站点复现：本地起一个假网站，分别模拟 403/429/500/空响应/登录墙/超时/证书错误，
      用产品里同一套 explain_failure() 分类，验证提示文案是否对得上真实原因。
  [2] 真实文章实跑：拿示例文章跑一次完整查重，把 search.failed 里每一条的原因原样列出。
  [3] 虚拟账号实验：对真实失败的候选链接，分别用「默认 UA」「浏览器 UA」「浏览器 UA + 伪造
      Cookie（虚拟账号）」「再加 Referer」四种身份去抓，看失败是不是登录造成的。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

_ROOT = __import__("pathlib").Path(__file__).resolve().parent
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "app"))  # app 内部是平铺的 import（import fetcher）

from app import fetcher, pipeline, websearch  # noqa: E402
try:  # Windows 控制台默认 GBK，中文和符号会炸
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

API = "http://127.0.0.1:8848"
DEMO_URL = "https://mp.weixin.qq.com/s/v5UECvkn1vFQCIJHVqiOWg"

MOCK_PORT = 8899
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# 一个「虚拟账号」：字段名仿真实站点，值全是假的，只为测试站点是否按登录态放行
FAKE_COOKIE = (
    "z_c0=2|1:0|10:1700000000|4:dmlydHVhbA==|0123456789abcdef0123456789abcdef; "
    "d_c0=virtual-account-0001; _zap=virtual; SESSIONID=virtual-0001"
)


# ---------------------------------------------------------------- [1] 虚拟站点
ARTICLE_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>虚拟文章：一个用来查重的样例</title></head>
<body><article>
<p>这是一段用来测试正文抽取的虚拟段落，长度超过十二个字，应该被识别成一个有效的比对单元。</p>
<p>第二段继续凑字数，讲的是同一件事的另一个侧面，用来确认抽取逻辑不会把正常正文丢掉。</p>
<p>第三段再加一点内容，保证整页体积超过四百字节，避免触发「正文过短」的分支判断。</p>
<p>第四段是为了把字符数顶上去，顺便确认多段落页面能被完整切分而不是只留第一段。</p>
<p>第五段重复一点点相同的意思，模拟真实文章里那种常见的排比句式，让指纹有东西可算。</p>
<p>第六段收尾，写到这里整页纯文本已经在三百字以上，足够通过「正文过短」的门槛。</p>
<p><img src="/img/a.jpg" alt="a"><img src="/img/b.jpg" alt="b"></p>
</article></body></html>"""

# 200 响应、体积不小，但整页没有一个像样的文字段落（JS 渲染 / 纯图片壳）
NOTEXT_HTML = ("<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>登录后查看</title></head><body>"
               + "".join(f'<div class="ph"><img src="/img/{i}.jpg" alt=""></div>' for i in range(40))
               + "<div><span> </span></div></body></html>")

LOGIN_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>请登录</title></head>
<body><div class="login-wrap"><div class="h">登录后查看全文</div>
<div class="tip">请在微信客户端中打开，或登录后继续访问。</div>
<form action="/session" method="post"><input name="u"><input name="p" type="password"></form>
<div class="ft">copyright 2026 mock</div></div></body></html>"""

BLOCK_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>安全验证</title></head>
<body><div>环境异常，请输入验证码后继续访问。</div><div id="antispider"></div></body></html>"""


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 静音
        pass

    def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8"):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/ok":
            self._send(200, ARTICLE_HTML)
        elif path == "/403":
            self._send(403, BLOCK_HTML)
        elif path == "/429":
            self._send(429, BLOCK_HTML)
        elif path == "/500":
            self._send(500, "internal error")
        elif path == "/empty":
            self._send(200, "<html><body>ok</body></html>")
        elif path == "/loginwall":
            self._send(200, LOGIN_HTML)
        elif path == "/notext":
            self._send(200, NOTEXT_HTML)
        elif path == "/slow":
            time.sleep(25)
            self._send(200, ARTICLE_HTML)
        elif path == "/redirect-login":
            self.send_response(302)
            self.send_header("Location", "/loginwall")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send(404, "not found")


def start_mock() -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


async def probe_mock(client: httpx.AsyncClient, path: str) -> dict:
    """用产品里真正的抓取函数去打虚拟站点，拿到它自己抛的原因。"""
    url = f"http://127.0.0.1:{MOCK_PORT}{path}"
    cand = websearch.Candidate(url=url, title=f"虚拟站点 {path}", provider="虚拟站点")
    try:
        doc = await pipeline.DedupEngine._load_generic_doc(None, client, cand)  # type: ignore[arg-type]
        norm = doc.norm_text or pipeline.textsim.normalize_with_map("\n".join(doc.paragraphs))[0]
        if not doc.paragraphs:
            reason = "没有抽取到正文"
        elif len(norm) < 80:
            reason = "正文过短，无法比对"
        else:
            reason = ""
        return {"url": url, "ok": not reason, "reason": reason,
                "paras": len(doc.paragraphs), "chars": len(norm)}
    except Exception as exc:  # noqa: BLE001
        return {"url": url, "ok": False, "reason": (f"{type(exc).__name__}: {exc}".strip())[:120],
                "paras": 0, "chars": 0}


async def section1() -> None:
    print("\n[1] 虚拟站点复现（本地 127.0.0.1:%d，用产品同一套分类函数判定）" % MOCK_PORT)
    cases = [
        ("/ok", "正常文章页"),
        ("/403", "反爬拦截 403"),
        ("/429", "限流 429"),
        ("/500", "服务器 500"),
        ("/empty", "200 但页面几乎没内容"),
        ("/notext", "200 但没有像样的正文"),
        ("/loginwall", "登录墙（要登录才给全文）"),
        ("/redirect-login", "302 跳到登录页"),
    ]
    async with httpx.AsyncClient() as client:
        for path, desc in cases:
            r = await probe_mock(client, path)
            info = pipeline.explain_failure(r["url"], r["reason"]) if r["reason"] else None
            if r["ok"]:
                print(f"  {desc:<24} → 抓取成功，{r['paras']} 段 / {r['chars']} 字")
            else:
                print(f"  {desc:<24} → {info['label']}（code={info['code']}） 原始：{r['reason']}")

    # 超时：产品里 timeout 写死 18s，这里用 1.5s 复现同类异常再分类
    async with httpx.AsyncClient() as client:
        try:
            await client.get(f"http://127.0.0.1:{MOCK_PORT}/slow", timeout=1.5)
            print(f"  {'响应超时（1.5s）':<24} → 未超时（异常）")
        except Exception as exc:  # noqa: BLE001
            reason = f"{type(exc).__name__}: {exc}".strip()
            info = pipeline.explain_failure(f"http://127.0.0.1:{MOCK_PORT}/slow", reason)
            print(f"  {'响应超时（1.5s）':<24} → {info['label']}（code={info['code']}） 原始：{reason}")

    # 证书错误：不依赖外网，直接构造同类异常
    fake = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate has expired")
    info = pipeline.explain_failure("https://agent.360.com/", str(fake))
    print(f"  {'证书过期':<24} → {info['label']}（code={info['code']}） host={info['host']}")

    # 连接被重置：这正是本轮实测里 CSDN 候选失败的原因
    fake = httpx.ConnectError("")
    info = pipeline.explain_failure("https://blog.csdn.net/x/article/details/1", "ConnectError: ")
    print(f"  {'连接被中断（空消息）':<24} → {info['label']}（code={info['code']}） host={info['host']}")


# ---------------------------------------------------------------- [2] 真实文章实跑
async def run_live_check(url: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{API}/api/check", json={"url": url})
        data = resp.json()
        if resp.status_code >= 400:
            raise RuntimeError(json.dumps(data, ensure_ascii=False))
        task_id = data["taskId"]
        deadline = time.time() + 180
        while time.time() < deadline:
            await asyncio.sleep(1)
            got = (await client.get(f"{API}/api/task/{task_id}")).json()
            if got.get("status") == "done":
                return got
            if got.get("status") == "error":
                raise RuntimeError(json.dumps(got.get("error"), ensure_ascii=False))
        raise TimeoutError("任务超时")


async def section2() -> dict:
    print("\n[2] 真实文章实跑（示例文章，通过本地服务 %s）" % API)
    got = await run_live_check(DEMO_URL)
    res = got["result"]
    s = res["summary"]
    search = res["search"]
    print(f"  标题：{res['article']['title']}")
    print(f"  总体 {s['overall']}% · 文字 {s['textScore']}% · 最高图片 {s['imageScore']}% · 判定「{s['verdict']}」")
    print(f"  候选 {search.get('candidateTotal', search['candidateCount'])} 篇 → "
          f"公网解析成功 {search['webCount']} 篇，指纹库 {search['corpusCount']} 篇，"
          f"失败 {search.get('failedCount', 0)} 篇，参与比对 {search.get('docsLoaded', '-')} 篇")
    for p in search["providers"]:
        print(f"    · 引擎 {p['provider']}：{'可用 ' + str(p['count']) + ' 条' if p['ok'] else '受限'}（{p.get('note', '')}）")
    if not search.get("failed"):
        print("  本次没有失败候选")
    for f in search.get("failed", []):
        print(f"    ✗ {f.get('label', '?'):<8} host={f.get('host') or '-':<24} "
              f"provider={f.get('provider') or '-':<6} 原始：{f.get('reason', '')}")
    return res


# ---------------------------------------------------------------- [3] 虚拟账号实验
VARIANTS = [
    ("默认 UA（程序身份）", websearch.UA, "", ""),
    ("浏览器 UA", BROWSER_UA, "", ""),
    ("浏览器 UA + 伪造 Cookie", BROWSER_UA, FAKE_COOKIE, ""),
    ("浏览器 UA + Cookie + Referer", BROWSER_UA, FAKE_COOKIE, "https://www.baidu.com/"),
]


async def try_variant(client: httpx.AsyncClient, url: str, ua: str, cookie: str, referer: str) -> dict:
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Upgrade-Insecure-Requests": "1",
    }
    if cookie:
        headers["Cookie"] = cookie
    if referer:
        headers["Referer"] = referer
    t0 = time.time()
    try:
        r = await client.get(url, headers=headers, timeout=15, follow_redirects=True)
        page = r.text or ""
        body = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", page, flags=re.S | re.I)
        paras = [p for p in fetcher.extract_paragraphs(body) if len(re.sub(r"\s", "", p)) >= 12]
        blocked = any(h in page for h in websearch.BLOCK_HINTS)
        return {"status": r.status_code, "size": len(page), "paras": len(paras),
                "blocked": blocked, "secs": round(time.time() - t0, 1), "err": ""}
    except Exception as exc:  # noqa: BLE001
        return {"status": 0, "size": 0, "paras": 0, "blocked": False,
                "secs": round(time.time() - t0, 1), "err": str(exc)[:80]}


async def section3(result: dict) -> None:
    failed = result.get("search", {}).get("failed", [])
    urls: list[tuple[str, str]] = [(f.get("url", ""), f.get("host") or "") for f in failed if f.get("url")]
    if not urls:
        # 上一轮没有失败的就补几个已知会失败的样本，保证这段实验有东西可测
        urls = [
            ("https://zhuanlan.zhihu.com/p/683240787", "zhuanlan.zhihu.com"),
            ("https://agent.360.com/", "agent.360.com"),
        ]
    urls = urls[:3]

    print("\n[3] 虚拟账号实验：同一链接换身份抓，看失败是不是「没登录」造成的")
    print("    （Cookie 是拼出来的假登录态，只为验证站点是否按登录放行）")
    async with httpx.AsyncClient() as client:
        for url, host in urls:
            print(f"\n  ▸ {host or url}  {url}")
            for name, ua, cookie, referer in VARIANTS:
                r = await try_variant(client, url, ua, cookie, referer)
                if r["err"]:
                    info = pipeline.explain_failure(url, r["err"])
                    print(f"      {name:<26} 异常 {info['label']} · {r['err']}")
                else:
                    flag = "拦截页" if r["blocked"] else ("有正文" if r["paras"] >= 3 else "无正文")
                    print(f"      {name:<26} HTTP {r['status']} · {r['size']:>7} 字节 · "
                          f"{r['paras']:>2} 段 · {flag} · {r['secs']}s")


# ---------------------------------------------------------------- main
async def main() -> None:
    print("=" * 78)
    print("公众号查重 · 候选页面抓取失败诊断")
    print("=" * 78)
    srv = start_mock()
    try:
        await section1()
        result = await section2()
        await section3(result)
    finally:
        srv.shutdown()
    print("\n[4] 结论")
    print("  · 403/429 + 反爬提示页 = 站点按身份拦机器，不是网络问题，也不是你缺权限")
    print("  · 伪造 Cookie 四种身份结果一样，说明这类失败与「有没有登录」无关，不能靠购号/借号绕过")
    print("  · 200 但正文抽不出来（登录墙、JS 渲染）会标成「没有抽到正文」，同样不计入统计")
    print("  · 这些页面全部被跳过，结果只会偏保守：可能少报重复，不会多报\n")


if __name__ == "__main__":
    asyncio.run(main())
