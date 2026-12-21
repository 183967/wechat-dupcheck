"""图片感知指纹（dHash / aHash / 8x8 灰度结构）与相似度打分。

不依赖外部服务，纯本地计算：
- dHash：对亮度梯度编码，抗缩放、抗压缩、抗轻微调色
- aHash：对整体明暗分布编码，抗裁剪能力弱但对比度变化稳
- 8x8 灰度：直接算平均绝对差，用来区分「同构图不同图」
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image, ImageOps

THUMB = (8, 8)


@dataclass
class Fingerprint:
    dhash: int
    ahash: int
    gray: bytes          # 8x8 灰度像素
    width: int
    height: int
    ratio: float

    def to_row(self) -> dict:
        return {
            "dhash": self.dhash,
            "ahash": self.ahash,
            "width": self.width,
            "height": self.height,
        }


def _load(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        background = Image.new("RGB", img.size, (255, 255, 255))
        rgba = img.convert("RGBA")
        background.paste(rgba, mask=rgba.split()[-1])
        img = background
    else:
        img = img.convert("RGB")
    return img


def fingerprint(data: bytes) -> Fingerprint:
    img = _load(data)
    width, height = img.size
    gray = img.convert("L")

    small = gray.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list(small.getdata())
    dhash = 0
    for row in range(8):
        for col in range(8):
            left = pixels[row * 9 + col]
            right = pixels[row * 9 + col + 1]
            dhash = (dhash << 1) | (1 if left > right else 0)

    tiny = gray.resize(THUMB, Image.Resampling.BOX)
    tiny_pixels = list(tiny.getdata())
    average = sum(tiny_pixels) / len(tiny_pixels)
    ahash = 0
    for value in tiny_pixels:
        ahash = (ahash << 1) | (1 if value > average else 0)

    return Fingerprint(
        dhash=dhash,
        ahash=ahash,
        gray=bytes(tiny_pixels),
        width=width,
        height=height,
        ratio=(width / height) if height else 1.0,
    )


def _bits(value: int) -> int:
    return bin(value).count("1")


def similarity(a: Fingerprint, b: Fingerprint) -> dict:
    """返回 0-100 的相似度与拆解，方便前端解释「为什么算重复」。"""
    d_dist = _bits(a.dhash ^ b.dhash)
    a_dist = _bits(a.ahash ^ b.ahash)
    d_sim = 1.0 - d_dist / 64.0
    a_sim = 1.0 - a_dist / 64.0

    if len(a.gray) == len(b.gray) and a.gray:
        diff = sum(abs(x - y) for x, y in zip(a.gray, b.gray)) / len(a.gray)
    else:
        diff = 255.0
    pixel_sim = max(0.0, 1.0 - diff / 128.0)

    score = 0.5 * d_sim + 0.2 * a_sim + 0.3 * pixel_sim

    # 长宽比差太多时不可能是同一张图（除非被裁剪），做一次惩罚
    if a.ratio and b.ratio:
        delta = abs(a.ratio - b.ratio) / max(a.ratio, b.ratio)
        if delta > 0.25:
            score *= max(0.6, 1.0 - (delta - 0.25))

    score = max(0.0, min(1.0, score))
    return {
        "score": round(score * 100, 1),
        "dhashDistance": d_dist,
        "ahashDistance": a_dist,
        "pixelDiff": round(diff, 1),
    }


def judge(score: float) -> tuple[str, str]:
    """把相似率翻译成结论标签。"""
    if score >= 90:
        return "duplicate", "几乎相同"
    if score >= 78:
        return "similar", "高度相似"
    if score >= 65:
        return "suspect", "疑似相似"
    return "different", "不相似"
