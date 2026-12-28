# -*- coding: utf-8 -*-
"""下载引擎：流式下载 + 断点续传 + 图集支持。"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path

import requests

from . import naming, store, remote

CHUNK = 256 * 1024
BAD_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')


class Cancelled(RuntimeError):
    pass


class DownloadFailed(RuntimeError):
    """下载失败。fatal=True 表示重试同一个地址没有意义（403/404/返回网页等）。"""

    def __init__(self, message: str, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


def safe_name(text: str, maxlen: int = 70) -> str:
    text = BAD_CHARS.sub(" ", text or "")
    text = re.sub(r"\s+", " ", text).strip().strip(".")
    if not text:
        return "未命名"
    return text[:maxlen].strip()


def build_stem(aweme: dict, cfg: dict) -> str:
    # 默认就是「日期_标题前五字」，用户嫌原来的 日期_整标题_19位ID 太长太乱
    template = cfg.get("filename_template") or "{date}_{short}"
    values = {
        "date": aweme.get("date", ""),
        "title": safe_name(aweme.get("title", ""), 70),
        "short": naming.short_title(aweme.get("title", "")),
        "id": aweme.get("id", ""),
        "author": safe_name(aweme.get("author", ""), 30),
    }
    stem = template
    for key, value in values.items():
        stem = stem.replace("{" + key + "}", str(value))
    return safe_name(stem, 110)


def stopped(cancel):
    if cancel is None:
        return False
    if hasattr(cancel, "ready"):
        cancel.ready.wait()
    return cancel.is_set()


def download_file(url: str, dest: Path, headers: dict,
                  on_progress=None, cancel: threading.Event | None = None) -> Path:
    """单文件下载，支持 .part 断点续传；失败抛 DownloadFailed。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 同一目标的其他来源不得拼接旧数据。保留未带标识的旧残片，不做盲目续传。
    fingerprint = hashlib.sha256(url.encode()).hexdigest()[:14]
    part = dest.with_name(f".{dest.name}.{fingerprint}.part")

    for attempt in range(2):
        if part.is_symlink():
            raise DownloadFailed("临时文件路径异常")
        existing = part.stat().st_size if part.exists() else 0
        req_headers = {"Accept-Encoding": "identity", **headers}
        if existing:
            req_headers["Range"] = f"bytes={existing}-"
        try:
            with remote.get(url, headers=req_headers, timeout=(10, 60)) as resp:
                if resp.status_code == 416:
                    if existing and attempt == 0:
                        part.unlink(missing_ok=True)
                        continue
                    raise DownloadFailed("续传范围无效，请重试")
                if resp.status_code not in (200, 206):
                    if resp.status_code in (401, 403):
                        raise DownloadFailed("HTTP 403（地址已过期或被拒绝，重新抓取即可）",
                                             fatal=True)
                    if resp.status_code == 404:
                        raise DownloadFailed("HTTP 404（文件不存在或已删除）", fatal=True)
                    raise DownloadFailed(f"HTTP {resp.status_code}")
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
                    raise DownloadFailed("收到的内容不是媒体文件，链接可能已过期", fatal=True)
                length = int(resp.headers.get("Content-Length") or 0)
                partial = resp.status_code == 206
                total = length
                if partial:
                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("Content-Range", ""))
                    if not match or int(match[1]) != existing or int(match[2]) + 1 != int(match[3]):
                        if existing and not attempt:
                            part.unlink(missing_ok=True)
                            continue
                        raise DownloadFailed("续传数据不完整")
                    total = int(match[3])
                mode = "ab" if partial and existing else "wb"
                written = existing if mode == "ab" else 0
                last = 0.0
                with open(part, mode) as fh:
                    for chunk in resp.iter_content(CHUNK):
                        if stopped(cancel):
                            raise Cancelled("已取消")
                        if not chunk:
                            continue
                        fh.write(chunk)
                        written += len(chunk)
                        now = time.time()
                        if on_progress and now - last > 0.25:
                            last = now
                            on_progress(written, total)
                if total and written != total:
                    raise DownloadFailed("文件大小与来源不符")
                if written == 0:
                    raise DownloadFailed("下载内容为空")
            part.replace(dest)
            if on_progress:
                on_progress(dest.stat().st_size, dest.stat().st_size)
            return dest
        except Cancelled:
            raise
        except (requests.RequestException, DownloadFailed) as exc:
            # 只在「有 .part 可以续传」且「错误不是确定性的」时才重试一次，
            # 免得 403/404 还白白多打一次请求。
            if attempt == 0 and part.exists() and not getattr(exc, "fatal", False):
                continue
            raise DownloadFailed(str(exc), fatal=getattr(exc, "fatal", False)) from exc
    raise DownloadFailed("下载失败")


def save_aweme(aweme: dict, cfg: dict, headers: dict, kind: str,
               on_progress=None, cancel: threading.Event | None = None) -> dict:
    """把一条作品落盘，返回 {path, size, skipped}。

    on_progress(percent, downloaded_bytes, total_bytes)
    """
    from .config import image_root, video_root

    aweme_id = aweme.get("id") or ""
    if not aweme_id:
        raise DownloadFailed("作品 ID 缺失")

    stem = build_stem(aweme, cfg)
    # 这条作品之前落在哪：同一条重复下载就复用原名，别变成 xxx_2
    prev = store.find_path(cfg.get("_history_key") or aweme_id)

    images = aweme.get("images") or []
    is_gallery = bool(images) and cfg.get("download_images", True)

    if is_gallery:
        base = image_root(cfg)
        first = images[0]
        url = (first.get("url") or "") if isinstance(first, dict) else first
        ext = Path(url.split("?")[0]).suffix.lower() or ".jpg"
        suffix = "" if len(images) > 1 else (ext if len(ext) <= 5 else ".jpg")
    else:
        base, suffix = video_root(cfg), ".mp4"
    with naming.reserve(base, stem, suffix, keep=prev) as dest:
        return _write_aweme(aweme, cfg, headers, kind, on_progress, cancel, dest, is_gallery)


def _write_aweme(aweme, cfg, headers, kind, on_progress, cancel, dest, is_gallery):
    aweme_id = aweme["id"]
    images = aweme.get("images") or []
    if is_gallery:
        multi = len(images) > 1
        target_dir = dest if multi else dest.parent
        target_dir.mkdir(parents=True, exist_ok=True)
        name_base = dest.stem
        total = len(images)
        written: list[Path] = []
        for index, item in enumerate(images, start=1):
            if stopped(cancel):
                raise Cancelled("已取消")
            if isinstance(item, str):     # 兼容旧的纯 URL 结构
                item = {"url": item, "video": ""}
            clip = item.get("video") or ""
            url = item.get("url") or ""
            number = aweme["numbers"][index-1] if "numbers" in aweme else index
            name = f"{number:02d}" if multi else name_base
            jobs: list[tuple[Path, str]] = []
            if url:
                suffix = Path(url.split("?")[0]).suffix.lower() or ".jpg"
                if len(suffix) > 5:
                    suffix = ".jpg"
                jobs.append((target_dir / f"{name}{suffix}", url))
            if clip:
                # 动图（live photo）= 静图 + 一小段视频。两个都存：静图能直接看，
                # mp4 留得住「动」的部分，少哪个都不完整。
                jobs.append((target_dir / f"{name}_live.mp4", clip))
            if not jobs:
                continue
            for image_path, source in jobs:
                if image_path.exists() and image_path.stat().st_size > 0:
                    written.append(image_path)
                    continue
                download_file(source, image_path, headers, cancel=cancel)
                written.append(image_path)
            if on_progress:
                on_progress(int(index * 100 / total), index, total)
        if not written:
            raise DownloadFailed("图集没有可保存的内容")
        size = sum(p.stat().st_size for p in written if p.exists())
        final_path = target_dir if multi else (written[0] if written else target_dir)
    else:
        urls = aweme.get("video_urls") or []
        if not urls:
            if aweme.get("images") and not cfg.get("download_images", True):
                raise DownloadFailed("这是图文作品，但「下载图集作品」在设置里被关掉了")
            raise DownloadFailed("没有可用的视频地址（可能是图文作品，或需要登录）")
        final_path = dest
        if final_path.exists() and final_path.stat().st_size > 1024:
            size = final_path.stat().st_size
        else:
            last_error: Exception | None = None
            for url in urls[:4]:
                try:
                    def _cb(done, total):
                        if on_progress and total:
                            on_progress(int(done * 100 / total), done, total)
                    download_file(url, final_path, headers, _cb, cancel)
                    last_error = None
                    break
                except Cancelled:
                    raise
                except Exception as exc:  # 换下一个 CDN 地址再试
                    last_error = exc
            if last_error is not None:
                raise DownloadFailed(str(last_error))
            size = final_path.stat().st_size

    if cfg.get("save_metadata", False):
        meta_path = (final_path / "meta.json") if final_path.is_dir() else final_path.with_suffix(".json")
        payload = {k: v for k, v in aweme.items() if k != "raw"}
        payload["downloaded_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        try:
            meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    store.mark(cfg.get("_history_key") or aweme_id, kind, aweme.get("title", ""), aweme.get("author", ""),
               str(final_path), size, "done")
    return {"path": str(final_path), "size": size, "skipped": False}


def save_audio(track: dict, cfg: dict, on_progress=None,
               cancel: threading.Event | None = None) -> dict:
    """存一首歌（汽水音乐）。音源是 AAC 装 MP4，落盘用 .m4a。

    文件名同样是「日期_标题前五字」，重名加 _2；同一条重复下会复用原名。
    """
    from .config import audio_root

    media_id = str(track.get("id") or "")
    url = track.get("audio_url") or ""
    if not url:
        raise DownloadFailed("这首歌没有可下载的音源")

    stem = build_stem(track, cfg)
    with naming.reserve(audio_root(cfg), stem, ".m4a", keep=store.find_path("qishui:" + media_id)) as dest:

        if dest.exists() and dest.stat().st_size > 1024:
            size = dest.stat().st_size
        else:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Referer": "https://music.douyin.com/",
                "Accept": "*/*",
            }

            def _cb(done, total):
                if on_progress and total:
                    on_progress(min(99, int(done * 100 / total)), done, total)

            download_file(url, dest, headers, _cb, cancel)
            size = dest.stat().st_size

        store.mark(f"qishui:{media_id or stem}", "music", track.get("title", ""),
                   track.get("author", ""), str(dest), size, "done")
        return {"path": str(dest), "size": size, "skipped": False,
                "title": track.get("title") or stem, "author": track.get("author") or "",
                "id": media_id, "count": 1}

