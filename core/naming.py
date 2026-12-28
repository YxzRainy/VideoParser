# -*- coding: utf-8 -*-
"""落盘命名：日期 + 标题前五个字。

用户的要求是「文件名越短越好认」：
    2026-10-26_匡威你就穿.jpg
    2026-10-26_匡威你就穿/01.jpeg
多余的 ID、完整标题一律不要。重名时在后面加 _2、_3，保证不互相覆盖。
"""
from __future__ import annotations

import os
import re
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

TITLE_CHARS = 5
BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t\x00-\x1f]')
# 结尾不能留这些，否则会切在 emoji 的组合序列中间，显示成方块
DANGLING = ("\u200d", "\ufe0f", "\u20e3")
# 切完五个字常常留下一个孤零零的标点（「前摇好长#」），去掉更干净
HEAD_TRIM = "#＃《【「『（( \u3000"
TAIL_TRIM = "#＃,，.。、:：;；!！?？~～-—_…·・)）」』》】 \u3000"


def _decor(ch: str) -> bool:
    """开头的装饰符号（emoji、˚₊‧꒰ 这类）不算「字」，跳过它们再数五个字。"""
    if ch.isspace():
        return True
    return unicodedata.category(ch)[0] in ("P", "S", "M", "C")


def _word(ch: str) -> bool:
    """算得上「一个字」的字符：中日韩文字、拉丁字母、数字。"""
    o = ord(ch)
    if ch.isdigit() or ("a" <= ch.lower() <= "z"):
        return True
    return (
        0x4E00 <= o <= 0x9FFF        # 中日韩统一表意文字
        or 0x3400 <= o <= 0x4DBF     # 扩展 A
        or 0xF900 <= o <= 0xFAFF     # 兼容表意文字
        or 0x3040 <= o <= 0x30FF     # 平假名 / 片假名
        or 0xAC00 <= o <= 0xD7AF     # 韩文
    )


def short_title(title: str, limit: int = TITLE_CHARS) -> str:
    """取标题前五个字：跳过开头的 #话题 和装饰符号，再从第一个「字」数五个。"""
    text = BAD_CHARS.sub(" ", str(title or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "未命名"
    full = text
    # 抖音标题后面常挂 #话题：在第一个 # 处断开，别切出「嗯哼。#射」这种
    head = text.split("#")[0].strip()
    if len(head) >= 2:
        text = head
    # 「˚₊‧꒰𓆩 ˚₊‧」「🧚‍♀️:🧚‍♀️」这种前缀整段跳过，从第一个真字开始数
    start = next((i for i, ch in enumerate(text) if _word(ch)), None)
    if start is not None:
        text = text[start:]
    else:
        # 断在 # 之前的那一段全是 emoji：回到完整标题里再找一次第一个真字
        whole = full
        again = next((i for i, ch in enumerate(whole) if _word(ch)), None)
        if again is not None:
            text = whole[again:]
            tail = text.split("#")[0].strip()
            if len(tail) >= 2:
                text = tail
    text = text.strip()
    if not text:
        return "未命名"
    cut = text[:limit].strip()
    while cut and cut[-1] in DANGLING:
        cut = cut[:-1]
    cut = cut.strip().strip(TAIL_TRIM).strip()
    return cut or "未命名"


def stem_for(date: str, title: str) -> str:
    """2026-10-26 + 标题 → '2026-10-26_标题前五字'。"""
    day = (date or "").strip()
    short = short_title(title)
    return f"{day}_{short}" if day else short


# 只在取名时持锁，下载期间其他线程也不能占用同一个路径。
_name_lock = Lock()
_claimed: set[str] = set()


@contextmanager
def reserve(base: Path, stem: str, suffix: str = "", keep: str | None = None):
    if not stem or stem in (".", "..") or any(c in stem + suffix for c in ("/", "\\", "\0")):
        raise ValueError("文件名不合法")
    base.mkdir(parents=True, exist_ok=True)
    with _name_lock:
        index = 1
        while True:
            label = stem if index == 1 else f"{stem}_{index}"
            path = base / (label + suffix)
            key = unicodedata.normalize("NFC", os.path.abspath(path)).casefold()
            if key not in _claimed and not path.is_symlink() and (not path.exists() or (keep and Path(keep) == path)):
                _claimed.add(key)
                break
            index += 1
    try:
        yield path
    finally:
        with _name_lock:
            _claimed.discard(key)

