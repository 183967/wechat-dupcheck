"""文本指纹与相似度：字符 n-gram、SimHash、最长公共子串定位。

设计取向：
- 微信公众号文章大量使用「洗稿」式改写，单纯精确匹配漏检率高，
  所以用 n-gram Jaccard 给出整体相似度，用最长公共子串给出可定位的重复片段。
- 所有计算都基于「规范化文本」（去掉标点空白），但保留到原文的下标映射，
  这样前端可以精确高亮重复部分。
"""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

_CJK = r"\u4e00-\u9fff\u3400-\u4dbf"
_KEEP_RE = re.compile(rf"[{_CJK}a-zA-Z0-9]")

# 判定为「重复段落」的最小匹配长度（字符）
MIN_MATCH = 18


def clean(text: str) -> str:
    text = (text or "").replace("\u200b", "").replace("\ufeff", "")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    return text.strip()


def normalize_with_map(text: str) -> tuple[str, list[int]]:
    """返回 (规范化文本, 每个字符在原文中的下标)。"""
    chars: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        if _KEEP_RE.match(ch):
            chars.append(ch.lower())
            index.append(i)
    return "".join(chars), index


def ngrams(text: str, k: int = 3) -> set[str]:
    if len(text) < k:
        return {text} if text else set()
    return {text[i:i + k] for i in range(len(text) - k + 1)}


def shingle_hashes(text: str, k: int = 3) -> set[int]:
    out = set()
    for gram in ngrams(text, k):
        digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
        out.add(int.from_bytes(digest, "big"))
    return out


def simhash(text: str, k: int = 3) -> int:
    weights = [0] * 64
    hashes = shingle_hashes(text, k)
    if not hashes:
        return 0
    for value in hashes:
        for bit in range(64):
            weights[bit] += 1 if (value >> bit) & 1 else -1
    result = 0
    for bit in range(64):
        if weights[bit] > 0:
            result |= 1 << bit
    return result


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


def simhash_similarity(a: int, b: int) -> float:
    return max(0.0, 1.0 - hamming(a, b) / 64.0)


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def containment(needle: set[str], haystack: set[str]) -> float:
    """needle 有多大比例出现在 haystack 里 —— 判断「整段被搬走」比 Jaccard 更准。"""
    if not needle or not haystack:
        return 0.0
    return len(needle & haystack) / len(needle)


def find_best_match(needle: str, haystack: str, max_anchors: int = 4) -> tuple[int, int, int]:
    """在 haystack 中找与 needle 最长的公共片段。

    返回 (匹配长度, needle 起始下标, haystack 起始下标)，全部基于规范化文本。
    用 needle 里较罕见的 8-gram 做锚点，只在锚点附近取窗口算 LCS，
    避免 SequenceMatcher 在大文档上退化。
    """
    n, h = len(needle), len(haystack)
    if n < 8 or h < 8:
        return 0, 0, 0

    anchor = 8
    step = max(8, n // max_anchors)
    anchors: list[str] = []
    for start in range(0, max(1, n - anchor), step):
        anchors.append(needle[start:start + anchor])

    best = (0, 0, 0)
    for probe in anchors[:max_anchors]:
        cursor = 0
        hits = 0
        while hits < 3:
            pos = haystack.find(probe, cursor)
            if pos < 0:
                break
            hits += 1
            cursor = pos + 1
            lo = max(0, pos - n)
            hi = min(h, pos + n + anchor)
            window = haystack[lo:hi]
            matcher = SequenceMatcher(None, needle, window, autojunk=False)
            block = matcher.find_longest_match(0, n, 0, len(window))
            if block.size > best[0]:
                best = (block.size, block.a, lo + block.b)
    return best


def locate_in_original(text: str, start: int, size: int) -> tuple[int, int]:
    """把规范化下标区间映射回原文下标区间。"""
    _, index = normalize_with_map(text)
    if not index or start >= len(index):
        return 0, 0
    end = min(start + size, len(index)) - 1
    return index[start], index[end] + 1


def paragraphs_for_check(paragraphs: list[str], min_len: int = 20) -> list[str]:
    """挑出值得做比对的最小单元：过短的标题、署名、引导语不单独比对。"""
    units: list[str] = []
    buffer = ""
    for para in paragraphs:
        compact = re.sub(r"\s", "", para)
        if len(compact) < min_len:
            buffer += para
            if len(re.sub(r"\s", "", buffer)) >= min_len:
                units.append(buffer)
                buffer = ""
            continue
        if buffer:
            units.append(buffer)
            buffer = ""
        # 超长段落按句号切成 300 字左右的块，提高定位精度
        if len(compact) > 400:
            pieces = re.split(r"(?<=[。！？；!?;])", para)
            chunk = ""
            for piece in pieces:
                if len(chunk) + len(piece) > 300 and chunk:
                    units.append(chunk)
                    chunk = piece
                else:
                    chunk += piece
            if chunk:
                units.append(chunk)
        else:
            units.append(para)
    if buffer:
        units.append(buffer)
    return [u for u in units if len(re.sub(r"\s", "", u)) >= min_len]
