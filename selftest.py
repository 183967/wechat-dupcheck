"""离线自检：不联网，验证文字/图片相似度算法是否按预期工作。

运行：python selftest.py
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "app"))

import imagehash  # noqa: E402
import textsim  # noqa: E402
from PIL import Image  # noqa: E402

ORIGINAL = [
    "过去一年，Agent 的能力进化速度已经明显跑在了基础设施前面，这是所有人都在讨论的事实。",
    "企业真正要解决的问题不是模型选型，而是如何为数字员工提供工位、记忆、技能库、协作和管理系统。",
    "第一个变化是运行时环境，从容器走向更细粒度的沙箱，启动时间从分钟级压缩到百毫秒级。",
    "第二个变化是记忆，长期记忆不再用向量数据库硬扛，而是把上下文工程交给模型自己规划。",
    "第三个变化是权限，Agent 必须像新员工一样有明确的边界，任何越权操作都要可追溯、可回滚。",
    "在这些变化之上，可观测性成为新的基础设施，每一次工具调用都要留下完整的调用链。",
]

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(f"{name} {detail}".strip())
    print(("  ✓ " if ok else "  ✗ ") + name + (f"  ({detail})" if detail else ""))


def test_text() -> None:
    print("\n[文字查重]")
    units = textsim.paragraphs_for_check(ORIGINAL, min_len=10)
    norm_units = [textsim.normalize_with_map(u)[0] for u in units]
    total = len(textsim.normalize_with_map("\n".join(ORIGINAL))[0])

    # 场景 1：整段照搬（只在句首加了引导语）
    copied = "先说结论。" + "".join(ORIGINAL[1:4])
    doc_norm = textsim.normalize_with_map(copied)[0]
    hits = 0
    for norm in norm_units:
        size, _, _ = textsim.find_best_match(norm, doc_norm)
        if size >= 18 and size / len(norm) >= 0.45:
            hits += 1
    check("整段复制能被识别", hits == 3, f"命中 {hits}/3 段")

    # 场景 2：改写（同义替换 + 语序调整），应识别为部分相似而不是 100%
    rewritten = ORIGINAL[0].replace("进化速度", "迭代速度").replace("基础设施", "底座") + ORIGINAL[5]
    rw_norm = textsim.normalize_with_map(rewritten)[0]
    size, _, _ = textsim.find_best_match(norm_units[0], rw_norm)
    ratio = size / len(norm_units[0])
    check("洗稿式改写给出部分相似", 0.2 <= ratio <= 0.95, f"相似 {ratio:.0%}")

    # 场景 3：完全无关的内容不应命中
    unrelated = textsim.normalize_with_map("今天北京的天气不错，适合去颐和园散步，顺便吃一碗炸酱面。")[0]
    size, _, _ = textsim.find_best_match(norm_units[0], unrelated)
    check("无关内容不误报", size < 18, f"最长匹配 {size} 字")

    # 场景 4：整篇指纹相似度
    a = textsim.simhash(textsim.normalize_with_map("\n".join(ORIGINAL))[0])
    b = textsim.simhash(textsim.normalize_with_map("\n".join(ORIGINAL[:4]))[0])
    c = textsim.simhash(textsim.normalize_with_map("今天北京的天气不错，适合去颐和园散步。")[0])
    check("同源文章 SimHash 更接近", textsim.hamming(a, b) < textsim.hamming(a, c),
          f"{textsim.hamming(a, b)} vs {textsim.hamming(a, c)}")

    # 场景 5：覆盖率
    ratio = textsim.containment(textsim.ngrams(textsim.normalize_with_map(ORIGINAL[0])[0], 3),
                                textsim.ngrams(textsim.normalize_with_map("".join(ORIGINAL))[0], 3))
    check("单段被整篇覆盖", ratio > 0.98, f"containment {ratio:.0%}")
    assert total > 0


def test_image() -> None:
    print("\n[图片查重]")
    base = Image.new("RGB", (600, 400))
    for x in range(600):
        for y in range(400):
            base.putpixel((x, y), (x % 256, y % 256, (x * y) % 256))

    buf = io.BytesIO()
    base.save(buf, format="JPEG", quality=92)
    fp_a = imagehash.fingerprint(buf.getvalue())

    # 同图：压缩 + 缩小 50%，几乎应判为同一张
    small = io.BytesIO()
    base.resize((300, 200)).save(small, format="JPEG", quality=55)
    fp_b = imagehash.fingerprint(small.getvalue())
    same = imagehash.similarity(fp_a, fp_b)["score"]
    check("同图缩放压缩仍判重复", same >= 90, f"相似率 {same}%")

    # 相似但不同：加一条色带
    cropped = base.copy()
    for x in range(600):
        for y in range(30):
            cropped.putpixel((x, y), (250, 250, 250))
    buf2 = io.BytesIO()
    cropped.save(buf2, format="JPEG", quality=90)
    fp_c = imagehash.fingerprint(buf2.getvalue())
    similar = imagehash.similarity(fp_a, fp_c)["score"]
    check("局部改动给出高相似", 70 <= similar < 100, f"相似率 {similar}%")

    # 不同图：纯色块 vs 渐变
    flat = Image.new("RGB", (600, 400), (30, 30, 30))
    buf3 = io.BytesIO()
    flat.save(buf3, format="JPEG", quality=90)
    fp_d = imagehash.fingerprint(buf3.getvalue())
    diff = imagehash.similarity(fp_a, fp_d)["score"]
    check("无关图片不误判", diff < 65, f"相似率 {diff}%")


if __name__ == "__main__":
    test_text()
    test_image()
    print(f"\n通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        for item in FAILED:
            print("  失败：", item)
        sys.exit(1)
    print("全部自检通过 ✅")
