# -*- coding: utf-8 -*-
"""下载历史（SQLite），用于去重与统计。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .config import DATA_DIR, ensure_dirs
from .sites import LABELS, AUDIO_EXTS

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        ensure_dirs()
        _conn = sqlite3.connect(DATA_DIR / "history.db", check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        # WAL：下载线程在写、页面在轮询统计，读不该被写堵住（老是有 5 秒卡死就是这个）
        try:
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.execute("PRAGMA busy_timeout=3000")
        except Exception:  # noqa: BLE001
            pass
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS history(
                aweme_id   TEXT PRIMARY KEY,
                kind       TEXT,
                title      TEXT,
                author     TEXT,
                path       TEXT,
                size       INTEGER,
                status     TEXT,
                created_at REAL
            )
            """
        )
        # 解析过的链接单独记一份：只留标题、平台、时间，方便回头再解一次
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS parsed(
                url        TEXT PRIMARY KEY,
                platform   TEXT,
                title      TEXT,
                author     TEXT,
                parsed_at  REAL
            )
            """
        )
        _conn.execute("CREATE TABLE IF NOT EXISTS pending_jobs(id TEXT PRIMARY KEY, data TEXT)")
        _conn.commit()
    return _conn


def mark(aweme_id: str, kind: str, title: str, author: str, path: str,
         size: int, status: str = "done") -> None:
    global _known_cache
    with _lock:
        _known_cache = None
        _db().execute(
            "INSERT INTO history(aweme_id,kind,title,author,path,size,status,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(aweme_id) DO UPDATE SET"
            " kind=excluded.kind,title=excluded.title,author=excluded.author,"
            " path=excluded.path,size=excluded.size,status=excluded.status,"
            " created_at=excluded.created_at",
            (aweme_id, kind, title, author, path, size, status, time.time()),
        )
        _db().commit()


_known_cache: tuple[float, set[str]] | None = None
_KNOWN_TTL = 20.0


def find_path(media_id: str) -> str:
    """这条作品之前保存在哪。命名从长改短时靠它判断「是不是同一条」。"""
    media_id = str(media_id or "")
    if not media_id:
        return ""
    with _lock:
        row = _db().execute(
            "SELECT path FROM history WHERE aweme_id=? AND status='done'",
            (media_id,),
        ).fetchone()
    return (row["path"] if row else "") or ""



def known_ids(verify: bool = True) -> set[str]:
    """下过哪些作品。verify=True 时会顺手确认文件还在。

    用户删掉下载好的文件后，历史记录还留着；如果只认 ID，再贴同一条会被
    「跳过已下载」挡掉，看起来像没反应。这里把文件已经不在的记录排除掉。
    """
    global _known_cache
    now = time.time()
    with _lock:
        if _known_cache and now - _known_cache[0] < _KNOWN_TTL:
            return set(_known_cache[1])
        rows = _db().execute("SELECT aweme_id, path FROM history WHERE status='done'").fetchall()

    found: set[str] = set()
    for row in rows:
        path = row["path"] or ""
        if verify and path and not os.path.exists(path):
            continue
        found.add(row["aweme_id"])
    if verify:
        with _lock:
            _known_cache = (now, set(found))
    return found


def is_known(known: set[str], media_id: str) -> bool:
    """这条下过没。历史里的 key 可能带站点前缀（bilibili:BV…、qishui:…），两边都试一次。"""
    mid = str(media_id or "")
    if not mid:
        return False
    return mid in known or any(key.endswith(":" + mid) for key in known)


def forget_missing() -> int:
    """把文件已经不在的历史清掉，返回清掉几条。"""
    global _known_cache
    with _lock:
        rows = _db().execute("SELECT aweme_id, path FROM history").fetchall()
        gone = [r["aweme_id"] for r in rows if r["path"] and not os.path.exists(r["path"])]
        for key in gone:
            _db().execute("DELETE FROM history WHERE aweme_id=?", (key,))
        if gone:
            _db().commit()
        _known_cache = None
        return len(gone)


def counts() -> dict:
    # 统计也只算「文件还在」的，不然删掉文件后数字对不上
    known = known_ids()
    with _lock:
        rows = _db().execute(
            "SELECT aweme_id, size FROM history WHERE status='done'"
        ).fetchall()
    total = sum(int(r["size"] or 0) for r in rows if r["aweme_id"] in known)
    return {"clips": len(known), "bytes": total}


def has_download_path(path: str) -> bool:
    with _lock:
        return _db().execute("SELECT 1 FROM history WHERE path=? AND status='done' LIMIT 1",
                             (path,)).fetchone() is not None


def recent(limit: int = 30) -> list[dict]:
    with _lock:
        rows = _db().execute(
            "SELECT * FROM history ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- 解析历史
def remember_parse(url: str, platform: str, title: str, author: str = "") -> None:
    """记下解析过的链接（同一条只更新时间）。用户要求「保存标题就行」。"""
    if not url:
        return
    with _lock:
        _db().execute(
            "INSERT INTO parsed(url,platform,title,author,parsed_at) VALUES(?,?,?,?,?)"
            " ON CONFLICT(url) DO UPDATE SET"
            " platform=excluded.platform,title=excluded.title,"
            " author=excluded.author,parsed_at=excluded.parsed_at",
            (url, platform or "", title or "", author or "", time.time()),
        )
        _db().commit()


def parse_history(limit: int = 60) -> list[dict]:
    with _lock:
        rows = _db().execute(
            "SELECT url,platform,title,author,parsed_at FROM parsed"
            " ORDER BY parsed_at DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
        return [dict(r) for r in rows]


def clear_parse_history() -> int:
    with _lock:
        count = _db().execute("DELETE FROM parsed").rowcount
        _db().commit()
        return count

def saved_file(key: str) -> dict | None:
    """跳过下载前按精确的作品键校验实际路径，不依赖统计缓存。"""
    if not key:
        return None
    with _lock:
        row = _db().execute(
            "SELECT path,size FROM history WHERE status='done' AND aweme_id=?", (key,)
        ).fetchone()
    if row and row["path"] and os.path.exists(row["path"]):
        return dict(row)
    return None


def library(limit: int, offset: int = 0, query: str = "", media_type: str = "all") -> dict:
    with _lock:
        rows = _db().execute(
            "SELECT * FROM history WHERE status='done' ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
    needle = query.strip().casefold()
    items = []
    for row in rows:
        if not row["path"]:
            continue
        path = Path(row["path"])
        code = row["aweme_id"].partition(":")[0] if ":" in row["aweme_id"] else "douyin"
        platform = LABELS.get(code, row["kind"] or "通用")
        if needle and needle not in " ".join([row["title"] or "", row["author"] or "",
                                              path.name, platform]).casefold():
            continue
        if not path.exists():
            continue
        ext = path.suffix.lower()
        kind = "video"
        if path.is_dir() or ext in {".jpg", ".png", ".jpeg", ".avif", ".bmp", ".gif", ".webp", ".apng", ".heic"}:
            kind = "image"
        elif ext in AUDIO_EXTS or row["kind"] == "音频":
            kind = "audio"
        if media_type != "all" and kind != media_type:
            continue
        if offset:
            offset -= 1
            continue
        if len(items) == limit:
            return {"items": items, "has_more": True}
        items.append({**dict(row), "filename": path.name, "media_type": kind, "platform": platform})
    return {"items": items, "has_more": False}



def checkpoint(job_id: str, data: dict | None) -> None:
    with _lock:
        db = _db()
        with db:
            if data is None:
                db.execute("DELETE FROM pending_jobs WHERE id=?", (job_id,))
            else:
                db.execute("INSERT OR REPLACE INTO pending_jobs VALUES(?,?)",
                           (job_id, json.dumps(data, ensure_ascii=False)))


def pending_jobs() -> list[dict]:
    with _lock:
        return [json.loads(row[0]) for row in _db().execute(
            "SELECT data FROM pending_jobs ORDER BY rowid")]
