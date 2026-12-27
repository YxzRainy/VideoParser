"""只接受分享页中与笔记 ID 匹配的公开媒体，避免把错误页、推荐流或视频封面当作图集。"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import urlsplit

from .downloader import DownloadFailed


def _media(raw: str | None) -> str:
    if not isinstance(raw, str):
        return ""
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not (parts.hostname or "").endswith(".xhscdn.com"):
        return ""
    return parts._replace(scheme="https").geturl()


def _video_formats(note: dict) -> list[dict]:
    streams = ((note.get("video") or {}).get("media") or {}).get("stream") or {}
    formats = []
    for codec, options in streams.items():
        for item in options or []:
            for src in [item.get("masterUrl"), *(item.get("backupUrls") or [])]:
                url = _media(src)
                if not url:
                    continue
                formats.append({
                    "url": url, "ext": "mp4", "format_id": f"{codec}-{len(formats)}",
                    "vcodec": "avc1" if codec == "h264" else codec,
                    "width": item.get("width"), "height": item.get("height"),
                    "filesize": item.get("size"), "duration": (item.get("duration") or 0) / 1000,
                    "http_headers": {"Referer": "https://www.xiaohongshu.com/"},
                })
                break
    return formats


def extract_note(url: str, final_url: str, html: str) -> dict:
    from yt_dlp.utils import js_to_json

    dest = urlsplit(final_url)
    if dest.path.startswith("/login"):
        raise DownloadFailed("小红书要求登录，请在 Chrome 中登录后重试")
    match = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[^/]+)/([0-9a-f]{24})/?", dest.path)
    if dest.hostname not in ("www.xiaohongshu.com", "xiaohongshu.com") or not match:
        raise DownloadFailed("小红书未打开对应笔记，请从 App 重新复制分享链接")
    note_id = match[1]
    state = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.S)
    try:
        data = json.loads(js_to_json(state[1])) if state else {}
        note = data["note"]["noteDetailMap"][note_id]["note"]
        if not isinstance(note, dict) or note.get("noteId", note_id) != note_id:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise DownloadFailed("未读到这篇小红书笔记，请检查链接或登录状态") from exc

    title = str(note.get("title") or note.get("desc") or "小红书笔记").strip()[:100]
    author = (note.get("user") or {}).get("nickname") or ""
    stamp = note.get("time")
    date = time.strftime("%Y-%m-%d", time.localtime(stamp / 1000)) if isinstance(stamp, (int, float)) else ""
    images = note.get("imageList") or []
    urls = [_media(img.get("urlDefault")) or _media(img.get("urlPre")) for img in images]
    previews = [_media(img.get("urlPre")) or full for img, full in zip(images, urls)]
    page = {"id": note_id, "url": url, "title": title, "author": author, "date": date}
    if note.get("type") == "video" or note.get("video"):
        formats = _video_formats(note)
        if not formats:
            raise DownloadFailed("未读到小红书视频流，请检查链接或登录状态")
        page["video"] = {
            "id": note_id, "webpage_url": url, "title": title, "uploader": author,
            "thumbnail": previews[0] if previews else "", "extractor_key": "XiaoHongShu",
            "extractor": "XiaoHongShu", "formats": formats,
            "duration": max(f["duration"] for f in formats), "upload_date": date.replace("-", "") or None,
        }
    else:
        if not urls or not all(urls):
            raise DownloadFailed("小红书笔记图片不完整，请重新分享后再试")
        page.update(images=urls, previews=previews, ext=".jpg")
    return page
