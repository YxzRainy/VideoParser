"""按解析结果预览和导出。临时源文件与正式下载历史分离。"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import config, downloader, naming, parse, store, ytdlp_engine
from .downloader import Cancelled, DownloadFailed


def video_streams(payload, sound=False):
    if payload["type"] == "douyin":
        if sound:
            return []
        return [(url, parse.media_headers(payload)) for url in payload["aweme"].get("video_urls", [])[:4]]
    info = payload.get("prepared") or payload.get("info") or {}
    files = ytdlp_engine.progressive(info)
    if sound:
        files = [files[0]["sound"]] if files and files[0].get("sound") else []
    return [(f["url"], {k: v for k, v in (f.get("http_headers") or {}).items()
                        if k.lower() in ("user-agent", "referer", "origin")})
            for f in files]


def original(payload):
    info = payload.get("aweme") or payload.get("info") or {}
    key = parse.history_key(payload["code"], info.get("id"))
    saved = store.saved_file(key)
    if saved:
        path = Path(saved["path"])
        if path.is_file() and path.suffix.lower() in ytdlp_engine.VIDEO_EXTS:
            return path
    return None


def variant_key(key, options):
    if not options:
        return key
    digest = hashlib.sha256(json.dumps(options, sort_keys=True).encode()).hexdigest()[:16]
    return f"{key}:export-{digest}"


def selected_gallery(payload, indices):
    field = "aweme" if payload["type"] == "douyin" else "page"
    data = payload.get(field, {})
    images = data.get("images") or []
    if not indices or min(indices) < 0 or max(indices) >= len(images):
        raise DownloadFailed("图集已变化，请重新选择")
    subset = {**data, "images": [images[i] for i in indices],
              "numbers": [i + 1 for i in indices]}
    if field == "page" and len(indices) == 1:
        from .imagefetch import ext_for
        subset["ext"] = ext_for(subset["images"][0])
    return {**payload, field: subset}


def _source(payload, cfg, tmp, progress, cancel, audio_only):
    local = original(payload)
    if local:
        return local
    if payload["type"] == "douyin":
        for url, headers in video_streams(payload):
            try:
                return downloader.download_file(url, tmp / "source.mp4", headers,
                    lambda done, total: progress(int(80 * done / total) if total else 0, done, total), cancel)
            except DownloadFailed:
                continue
        raise DownloadFailed("视频地址不可用，请重新解析")
    result = ytdlp_engine.download(payload["url"], tmp, cfg,
        lambda pct, done, total: progress(int(pct * .8), done, total), cancel,
        prepared=payload.get("prepared"), audio=audio_only)
    return Path(result["path"])


def _convert(args, cancel, error):
    with subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-protocol_whitelist", "file,pipe", *args],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        try:
            while proc.poll() is None:
                if cancel.wait(.15):
                    raise Cancelled("已取消")
            if proc.returncode:
                raise DownloadFailed(error)
        finally:
            if proc.poll() is None:
                proc.kill()


def export(payload, cfg, options, progress, cancel):
    if not shutil.which("ffmpeg"):
        raise DownloadFailed("请先安装 FFmpeg")
    info = payload.get("aweme") or payload.get("info") or {}
    if payload["type"] not in ("douyin", "ytdlp") or info.get("images") or info.get("kind") == "audio" or info.get("is_live"):
        raise DownloadFailed("请选择普通视频")
    stem = downloader.build_stem(info, cfg)
    action = options["action"]
    with tempfile.TemporaryDirectory(prefix="export-", dir=config.DATA_DIR) as temp:
        tmp = Path(temp)
        source = _source(payload, cfg, tmp, progress, cancel, action == "audio")
        progress(82, 0, 0)
        root, ext, label = config.audio_root(cfg), ".m4a", "音频"
        args = ["-i", str(source), "-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", "192k"]
        error = "无法提取音频，请检查视频是否有音轨"
        if action == "clip":
            start, end = options["start"], options["end"]
            root, ext, label = config.video_root(cfg), ".mp4", "片段"
            stem += "_片段"
            args = ["-ss", str(start), "-i", str(source), "-t", str(round(end-start, 3)),
                    "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "18", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart"]
            error = "片段导出失败，请检查时间范围"
        with naming.reserve(root, stem, ext) as dest:
            # 目标盘可能是外接盘，在同一文件系统内原子移入。
            with tempfile.TemporaryDirectory(prefix=".export-", dir=root) as work:
                output = Path(work) / ("out" + ext)
                _convert([*args, str(output)], cancel, error)
                if action == "clip" and shutil.which("ffprobe"):
                    duration = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", str(output)], timeout=10)
                    if duration.strip() == b"N/A" or float(duration) < min(.08, end - start):
                        raise DownloadFailed(error)
                if not output.stat().st_size:
                    raise DownloadFailed(error)
                output.replace(dest)
            return {"path": str(dest), "size": dest.stat().st_size,
                    "title": (info.get("title") or stem) + " · " + label}, label


def subtitle_srt(data: bytes, ext: str) -> bytes:
    if ext == "srt":
        return data
    if ext == "json":
        def timestamp(seconds):
            seconds, ms = divmod(round(float(seconds) * 1000), 1000)
            minutes, sec = divmod(seconds, 60)
            hours, minute = divmod(minutes, 60)
            return f"{hours:02}:{minute:02}:{sec:02},{ms:03}"

        cues = json.loads(data)["body"]
        return "".join(f'{i}\n{timestamp(c["from"])} --> {timestamp(c["to"])}\n{c["content"]}\n\n'
                       for i, c in enumerate(cues, 1)).encode()
    if not shutil.which("ffmpeg"):
        raise DownloadFailed("转换字幕需要 FFmpeg")
    result = subprocess.run(["ffmpeg", "-v", "error", "-f", "webvtt", "-i", "pipe:0",
                             "-f", "srt", "pipe:1"], input=data, capture_output=True, timeout=20)
    if result.returncode or not result.stdout:
        raise DownloadFailed("字幕格式无法转换")
    return result.stdout
