"""本地指纹库：SQLite 存已检测文章的文字/图片指纹。

它是「可访问的网络范围」之外的第二道防线——同一个号的历史稿、你查过的稿，
都会沉淀在这里，之后任何一篇文章都能和它们直接比对，命中率稳定且不依赖搜索引擎。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import textsim


def _to_signed(value: int) -> int:
    """SQLite 的 INTEGER 是有符号 64 位，64 位哈希要先折叠一下才能存。"""
    return value - (1 << 64) if value >= (1 << 63) else value


def _to_unsigned(value: int) -> int:
    return value + (1 << 64) if value is not None and value < 0 else (value or 0)


class Store:
    def __init__(self, db_path: Path):
        self.path = db_path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pages (
                    url_key     TEXT PRIMARY KEY,
                    url         TEXT NOT NULL,
                    title       TEXT,
                    account     TEXT,
                    simhash     INTEGER,
                    word_count  INTEGER,
                    text        TEXT,
                    checked_at  INTEGER
                );
                CREATE TABLE IF NOT EXISTS images (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    url_key     TEXT NOT NULL,
                    img_key     TEXT NOT NULL,
                    img_url     TEXT,
                    dhash       INTEGER,
                    ahash       INTEGER,
                    gray        BLOB,
                    width       INTEGER,
                    height      INTEGER,
                    page_url    TEXT,
                    page_title  TEXT,
                    first_seen  INTEGER,
                    UNIQUE(url_key, img_key)
                );
                CREATE INDEX IF NOT EXISTS idx_images_key ON images(url_key);
                """
            )

    # ------------------------------------------------------------ 统计
    def stats(self) -> dict:
        with self._lock:
            pages = self._conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
            images = self._conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        return {"pages": pages, "images": images}

    # ------------------------------------------------------------ 写入
    def upsert_page(self, url_key: str, url: str, title: str, account: str, text: str) -> None:
        sh = textsim.simhash(textsim.normalize_with_map(text)[0])
        word_count = len(textsim.normalize_with_map(text)[0])
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO pages(url_key,url,title,account,simhash,word_count,text,checked_at)
                   VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(url_key) DO UPDATE SET
                     title=excluded.title, account=excluded.account, simhash=excluded.simhash,
                     word_count=excluded.word_count, text=excluded.text, checked_at=excluded.checked_at""",
                (url_key, url, title, account, _to_signed(sh), word_count, text[:40000], int(time.time())),
            )

    def add_images(self, url_key: str, page_url: str, page_title: str, images: list[dict]) -> None:
        rows = []
        now = int(time.time())
        for img in images:
            fp = img.get("fp")
            if not fp:
                continue
            rows.append(
                (
                    url_key,
                    img["url"].split("?")[0],
                    img["url"],
                    _to_signed(fp.dhash),
                    _to_signed(fp.ahash),
                    fp.gray,
                    fp.width,
                    fp.height,
                    page_url,
                    page_title,
                    now,
                )
            )
        if not rows:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                """INSERT OR IGNORE INTO images
                   (url_key,img_key,img_url,dhash,ahash,gray,width,height,page_url,page_title,first_seen)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )

    # ------------------------------------------------------------ 读取
    def similar_pages(self, text: str, exclude_key: str, limit: int = 5) -> list[dict]:
        """按文章级 SimHash 取最像的几篇，交给 pipeline 做逐段比对。"""
        target = textsim.simhash(textsim.normalize_with_map(text)[0])
        with self._lock:
            rows = self._conn.execute(
                "SELECT url_key,url,title,account,simhash,text FROM pages WHERE url_key != ?",
                (exclude_key,),
            ).fetchall()
        scored = []
        for row in rows:
            if not row["simhash"] or not row["text"]:
                continue
            scored.append((textsim.hamming(target, _to_unsigned(row["simhash"])), row))
        scored.sort(key=lambda item: item[0])
        return [
            {
                "url": row["url"],
                "title": row["title"],
                "account": row["account"],
                "distance": distance,
                "text": row["text"] or "",
            }
            for distance, row in scored[:limit]
        ]

    def page_images(self, exclude_key: str = "", limit: int = 4000) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT img_url,dhash,ahash,gray,width,height,page_url,page_title
                   FROM images WHERE url_key != ? ORDER BY id DESC LIMIT ?""",
                (exclude_key, limit),
            ).fetchall()
        return [
            {
                "img_url": row["img_url"],
                "dhash": _to_unsigned(row["dhash"]),
                "ahash": _to_unsigned(row["ahash"]),
                "gray": row["gray"],
                "width": row["width"],
                "height": row["height"],
                "page_url": row["page_url"],
                "page_title": row["page_title"],
            }
            for row in rows
        ]
