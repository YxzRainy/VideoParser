# -*- coding: utf-8 -*-
"""通用站点下载引擎（基于 yt-dlp）。

覆盖 YouTube / B站 / 小红书 / X / 微博 等 yt-dlp 支持的上千个站点，
抖音走 core/douyin.py 的浏览器链路，这里只作为兜底。
"""
from __future__ import annotations

from . import remote, sites

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from glob import escape as glob_escape

from . import naming, store
from .config import DATA_DIR, ensure_dirs
from .downloader import stopped, Cancelled, DownloadFailed, build_stem
from .sites import AUDIO_EXTS

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".ts", ".3gp"}
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS

# 浏览器 Cookie 的状态。macOS 上 Chrome 的 Cookie 走钥匙串解密，钥匙串锁着、
# 或者 ACL 弹窗没人点时，yt-dlp 会**一直卡住**（不是报错）。所以这里改成：
# 在子进程里导出 Cookie 并给硬超时，超时就当作不可用；导出结果缓存半小时。
_cookie_lock = threading.Lock()
_cookie_blocked = False
_cookie_reason = ""
_cookie_path: Path | None = None
_cookie_at = 0.0
COOKIE_TTL = 1800          # 30 分钟内复用同一份 Cookie 导出
COOKIE_TIMEOUT = 6.0       # 子进程导出 Cookie 最多等这么久（正常机器 <1 秒）

_EXPORT = (
    "import sys\n"
    "import yt_dlp.cookies as c\n"
    "jar = c.extract_cookies_from_browser('chrome')\n"
    "jar.save(sys.argv[1], ignore_discard=True, ignore_expires=True)\n"
)


def cookies_usable() -> bool:
    with _cookie_lock:
        return not _cookie_blocked


def cookie_note() -> str:
    with _cookie_lock:
        return _cookie_reason


def reset_cookies() -> None:
    """设置里重新打开「使用浏览器 Cookie」时调用，给用户一次重试机会。"""
    global _cookie_blocked, _cookie_reason, _cookie_path, _cookie_at
    with _cookie_lock:
        _cookie_blocked = False
        _cookie_reason = ""
        _cookie_at = 0.0
        path, _cookie_path = _cookie_path, None
    if path is not None:
        try:
            path.unlink()
        except Exception:
            pass


def _block_cookies(exc: Exception, reason: str = "") -> None:
    global _cookie_blocked, _cookie_reason, _cookie_path
    if not reason:
        text = _clean_error(exc)
        if "keychain" in text.lower() or "cookie" in text.lower():
            reason = "浏览器 Cookie 读取被拒绝，已自动改用无 Cookie 模式"
        else:
            reason = "浏览器 Cookie 不可用，已自动改用无 Cookie 模式"
    with _cookie_lock:
        _cookie_blocked = True
        _cookie_reason = reason
        path, _cookie_path = _cookie_path, None
    if path is not None:
        try:
            path.unlink()
        except Exception:
            pass


def _kill_tree(proc: "subprocess.Popen") -> None:
    """把整个进程组杀掉：读钥匙串的命令常常是「子进程里再起一个子进程」。"""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _run_bounded(cmd: list[str], timeout: float) -> "subprocess.CompletedProcess":
    """跑一条外部命令，超时就把整组进程杀掉，绝不让调用线程卡死。

    普通 `subprocess.run(timeout=)` 超时后只杀主进程，随后还会无限期
    `communicate()` 等管道 EOF —— 只要那个读钥匙串的子进程还握着管道，
    这个线程就再也回不来了。线上真见过一次：整个服务的状态接口跟着一起卡住。
    """
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=2)
        except Exception:  # noqa: BLE001
            out, err = "", ""
        raise subprocess.TimeoutExpired(cmd, timeout) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _cookie_file() -> Path | None:
    """把 Chrome Cookie 导出成 Netscape 文件（带超时），失败返回 None。"""
    global _cookie_path, _cookie_at
    with _cookie_lock:
        if _cookie_blocked:
            return None
        now = time.time()
        if _cookie_path and _cookie_path.exists() and now - _cookie_at < COOKIE_TTL:
            return _cookie_path

    ensure_dirs()
    target = DATA_DIR / "browser_cookies.txt"
    try:
        result = _run_bounded([sys.executable, "-c", _EXPORT, str(target)],
                              COOKIE_TIMEOUT)
    except subprocess.TimeoutExpired:
        _block_cookies(RuntimeError("timeout"),
                       "读取浏览器 Cookie 超时（钥匙串没有响应），已改用无 Cookie 模式")
        return None
    except Exception as exc:  # noqa: BLE001
        _block_cookies(exc)
        return None

    if result.returncode != 0 or not target.exists() or target.stat().st_size == 0:
        detail = (result.stderr or "").strip() or "cookie 导出失败"
        try:
            target.unlink()
        except Exception:
            pass
        _block_cookies(RuntimeError(detail))
        return None

    try:
        target.chmod(0o600)  # 里面是登录态，别让同机其它用户读到
    except Exception:
        pass
    with _cookie_lock:
        _cookie_path = target
        _cookie_at = time.time()
    return target


def available() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except Exception:
        return False


def version() -> str:
    try:
        import yt_dlp
        return getattr(yt_dlp.version, "__version__", "unknown")
    except Exception:
        return ""


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _clean_error(exc: Exception) -> str:
    text = str(exc)
    # yt-dlp 的报错常带 ANSI 色码，必须先去掉色码，否则 "ERROR:" 前后夹着转义序列，替换不掉
    if "\x1b" in text:
        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    text = text.strip()
    for prefix in ("ERROR: ", "[download] "):
        while text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip()[:300] or exc.__class__.__name__


def _fmt_date(raw: str) -> str:
    raw = (raw or "").strip()
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"
    return raw


def subtitle_tracks(info):
    tracks = {}
    for lang, choices in (info.get("subtitles") or {}).items():
        if lang == "live_chat" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", lang):
            continue
        for ext in ("srt", "vtt", "json"):
            track = next((f for f in choices if f.get("ext") == ext and
                          (f.get("data") or str(f.get("url", "")).startswith(("https://", "http://")))), None)
            if track:
                tracks[lang] = {"url": track.get("url"), "data": track.get("data"), "ext": ext}
                break
    return tracks


def progressive(info: dict) -> list[dict]:
    """优先使用浏览器可直接播放的单文件，播放地址只留在服务端。"""
    if info.get("is_live"):
        return []
    if "streams" in info:
        return info["streams"]
    files = [f for f in (info.get("formats") or [info])
             if str(f.get("url")).startswith(("http://", "https://"))
             and f.get("protocol", "https") in ("http", "https") and not f.get("has_drm")]
    videos = [f for f in files if f.get("vcodec") != "none" and f.get("ext") in ("mp4", "webm", "mov")]
    videos.sort(key=lambda f: (f.get("acodec") != "none", str(f.get("vcodec")).startswith("avc"),
                              f.get("ext") == "mp4", (f.get("height") or 0) <= 1080,
                              f.get("height") or 0), reverse=True)
    audio = max((f for f in files if f.get("vcodec") == "none" and f.get("ext") in ("m4a","webm","mp4")),
                key=lambda f: (f.get("ext") == "m4a", f.get("abr") or 0), default=None)

    def stream(f):
        return {"url": f["url"], "http_headers": f.get("http_headers") or info.get("http_headers")}

    if videos and videos[0].get("acodec") == "none" and audio:
        return [{**stream(f), "sound": stream(audio)} for f in videos[:3]]
    return [stream(f) for f in videos[:3] if not audio or f.get("acodec") != "none"]


def probe(url: str, cfg: dict, *, expand=0) -> dict:
    """只解析不下载：拿到标题/作者/封面/时长，给页面做预览用。"""
    remote.resolve(url)
    try:
        import yt_dlp
    except Exception as exc:  # pragma: no cover
        raise DownloadFailed("未安装 yt-dlp，无法解析该站点") from exc

    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": not expand,
        "playlistend": expand or 1,
        "extract_flat": "in_playlist" if expand else False,
        "writesubtitles": True,
        "skip_download": True,
        "socket_timeout": 20,
        "retries": 1,
        "http_headers": {"User-Agent": UA},
    }
    if cfg.get("use_browser_cookies", False) and sites.detect(url)[0] != "generic":
        jar = _cookie_file()
        if jar is not None:
            opts["cookiefile"] = str(jar)

    def run(options: dict) -> dict:
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = run(opts)
    except Exception as exc:  # noqa: BLE001
        if "cookiefile" in opts:
            retry = {k: v for k, v in opts.items() if k != "cookiefile"}
            try:
                info = run(retry)
            except Exception:
                raise DownloadFailed(_clean_error(exc)) from exc
            _block_cookies(exc)
        else:
            raise DownloadFailed(_clean_error(exc)) from exc

    if not isinstance(info, dict):
        raise DownloadFailed("没有拿到可下载的媒体信息")
    if expand and info.get("_type") == "playlist":
        return {"entries": [entry for entry in info.get("entries") or [] if entry]}
    if info.get("_type") in ("playlist", "multi_video"):
        info = next(iter(info.get("entries") or []), None)
        if not info:
            raise DownloadFailed("未找到公开作品，请粘贴单条作品链接")

    ext = (info.get("ext") or "").lower()
    audio = info.get("vcodec") == "none" or "." + ext in AUDIO_EXTS
    media_id = str(info.get("id") or "")
    if info.get("extractor_key") == "Generic" and info.get("direct"):
        # 通用引擎默认用文件名作 ID，不同站点的 audio.mp3 会互相覆盖。
        media_id = "file-" + hashlib.sha256(url.encode()).hexdigest()[:20]
    preview = info.get("url") or ""
    if not audio or info.get("protocol") not in ("http", "https") or info.get("is_live"):
        preview = ""

    return {
        "id": media_id,
        "kind": "audio" if audio else "video",
        "ext": ext, "audio": preview,
        "streams": [] if audio else progressive(info),
        "tracks": subtitle_tracks(info),
        "width": info.get("width"), "height": info.get("height"),
        "title": info.get("title") or "",
        "author": (info.get("uploader") or info.get("channel")
                   or info.get("creator") or ""),
        "cover": info.get("thumbnail") or "",
        "duration": int(info.get("duration") or 0),
        "date": _fmt_date(info.get("upload_date") or ""),
        "extractor": info.get("extractor_key") or "",
        "webpage_url": info.get("webpage_url") or url,
        "is_live": bool(info.get("is_live")),
    }


def download(url: str, root: Path, cfg: dict, on_progress=None,
             cancel=None, on_meta=None, *, prepared: dict | None = None, audio=False) -> dict:
    """下载单条链接，返回 {path,size,title,author,id}。

    on_progress(percent, downloaded, total)
    on_meta({title,author,id})  在拿到元数据后回调一次
    """
    remote.resolve(url)
    try:
        import yt_dlp
    except Exception as exc:  # pragma: no cover
        raise DownloadFailed("未安装 yt-dlp，无法下载该站点") from exc

    ffmpeg = _has_ffmpeg()
    # 优先 mp4 视频 + m4a 音频（h264/aac），QuickTime、剪辑软件都能直接打开；
    # 拿不到再退回「最佳视频 + 最佳音频」，最后才退单文件。
    if audio:
        fmt = "ba/b"
    elif ffmpeg:
        # 优先 avc1(h264) + m4a(aac)：QuickTime、剪映、微信都能直接打开。
        # 4K 等只有 VP9/AV1 的清晰度会落到后两级。
        fmt = ("bv*[vcodec^=avc1]+ba[ext=m4a]/"
               "bv*[ext=mp4]+ba[ext=m4a]/"
               "bv*+ba/b")
    else:
        fmt = "b[ext=mp4]/b[ext=webm]/b"
    # 直接落在下载目录里，不再套一层作者文件夹：用户要的是「下完就能看到」。
    # {id} 保证不同作品不会撞名，同一条重复下载则复用同一个文件。
    source_tag = hashlib.sha256(url.encode()).hexdigest()[:12]
    outtmpl = str(root / f"{source_tag}_%(upload_date>%Y-%m-%d)s_%(title).70s_%(id)s.%(ext)s")

    state = {"pct": 0}

    def hook(data: dict) -> None:
        nonlocal on_meta
        if stopped(cancel):
            raise Cancelled("已取消")
        info = data.get("info_dict") or {}
        if info and on_meta:
            on_meta({
                "title": info.get("title") or "",
                "author": info.get("uploader") or info.get("channel")
                          or info.get("creator") or "",
                "id": str(info.get("id") or ""),
            })
            on_meta = None  # 只回调一次
        if not on_progress:
            return
        if data.get("status") != "downloading":
            return
        total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
        done = data.get("downloaded_bytes") or 0
        pct = int(done * 100 / total) if total else 0
        # 音视频分两条流下载，第二条会从 0 开始；取历史最大值，避免进度条回跳。
        # 这里最高只到 99，100 由任务层在落盘成功后统一置位。
        pct = min(99, max(state["pct"], pct))
        if pct <= state["pct"]:
            return
        state["pct"] = pct
        on_progress(pct, done, total)

    opts: dict = {
        "format": fmt,
        "outtmpl": outtmpl,
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "fragment_retries": 5,
        "socket_timeout": 25,
        "trim_file_name": 150,
        "progress_hooks": [hook],
        "http_headers": {"User-Agent": UA},
        "concurrent_fragment_downloads": 1 if cfg.get("safe_mode", True) else 4,
        "overwrites": False,
        "continuedl": True,
    }
    if ffmpeg:
        opts["merge_output_format"] = "mp4"
    if prepared:
        for fmt_info in prepared.get("formats", []):
            remote.resolve(fmt_info.get("url", ""))
    if not prepared and cfg.get("use_browser_cookies", False) and sites.detect(url)[0] != "generic":
        # 统一走「子进程导出 + 缓存」的 Cookie 文件：避免 yt-dlp 自己去读钥匙串时卡死
        jar = _cookie_file()
        if jar is not None:
            opts["cookiefile"] = str(jar)

    def run(options: dict) -> dict:
        with yt_dlp.YoutubeDL(options) as ydl:
            if prepared:
                # 分享短链再次跳转时可能变成登录页，复用刚预览过的公开流。
                return ydl.process_ie_result(prepared, download=True)
            return ydl.extract_info(url, download=True)

    info: dict | None = None
    try:
        info = run(opts)
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        # yt-dlp 有时会把钩子里抛的异常包一层，按取消标记兜底判断
        if stopped(cancel):
            raise Cancelled("已取消") from exc
        if "cookiefile" in opts:
            # Cookie 过期 / 被判风控 → 退回无 Cookie 再试一次。
            # 如果无 Cookie 能成，说明问题就出在 Cookie 上，记下来别再反复折腾。
            retry = {k: v for k, v in opts.items() if k != "cookiefile"}
            try:
                info = run(retry)
            except Cancelled:
                raise
            except Exception:
                if stopped(cancel):
                    raise Cancelled("已取消") from exc
                raise DownloadFailed(_clean_error(exc)) from exc
            _block_cookies(exc)
        else:
            raise DownloadFailed(_clean_error(exc)) from exc

    if not isinstance(info, dict):
        raise DownloadFailed("没有拿到可下载的媒体信息")
    if info.get("_type") in ("playlist", "multi_video"):
        info = next(iter(info.get("entries") or []), None)
        if not info:
            raise DownloadFailed("没有拿到可下载的媒体信息")

    path = _locate(info, root, source_tag)
    if path is None:
        raise DownloadFailed("下载似乎完成了，但找不到落盘文件")
    # 落盘时用带 ID 的名字（并发下不会互相踩），出来立刻改成「日期_标题前五字」
    path = _shorten(path, root, info, cfg)

    return {
        "path": str(path),
        "size": path.stat().st_size,
        "title": info.get("title") or "",
        "author": info.get("uploader") or info.get("channel") or info.get("creator") or "",
        "id": str(info.get("id") or ""),
    }


def _title_for_name(info: dict) -> str:
    """取标题里真正有信息的那一段来当文件名。

    X 给的标题是「作者 - 正文 …#1」，直接用会切成作者的英文名（`2026-11-02_SuSu.mp4`），
    所以先把作者前缀和结尾的「#1」去掉，让前五个字落在正文上。
    """
    title = str(info.get("title") or "")
    uploader = str(info.get("uploader") or info.get("channel")
                   or info.get("creator") or "").strip()
    if uploader:
        for sep in (" - ", " – ", " — ", " | ", "｜"):
            if title.startswith(uploader + sep):
                title = title[len(uploader) + len(sep):]
                break
    title = re.sub(r"\s*#\d+\s*$", "", title)
    return title.strip() or str(info.get("title") or "")


def _shorten(path: Path, root: Path, info: dict, cfg: dict | None = None) -> Path:
    """把带 ID 的长文件名改成「日期_标题前五字.ext」。

    下载过程还是用带 ID 的模板，先保证不会两条同时下同一个名字；
    落盘后在同一个目录里 rename，几乎无成本。
    """
    raw_date = str(info.get("upload_date") or "")
    if len(raw_date) == 8 and raw_date.isdigit():
        day = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:]}"
    else:
        day = time.strftime("%Y-%m-%d")
    stem = build_stem({"date": day, "title": _title_for_name(info) or path.stem,
                       "author": info.get("uploader") or info.get("channel") or "",
                       "id": info.get("id") or ""}, cfg or {})
    keep = store.find_path((cfg or {}).get("_history_key") or str(info.get("id") or "")) or None
    with naming.reserve(root, stem, path.suffix, keep=keep) as target:
        if target == path:
            return path
        try:
            if target.exists():
                # 同一条又下了一遍：直接覆盖，别留两份
                path.replace(target)
                return target
            path.rename(target)
            return target
        except OSError:
            return path


def _locate(info: dict, root: Path, source_tag: str) -> Path | None:
    for item in info.get("requested_downloads") or []:
        raw = item.get("filepath") or item.get("_filename")
        if not raw:
            continue
        path = Path(raw)
        if path.is_file() and path.stat().st_size and path.suffix.lower() in MEDIA_EXTS:
            return path
        for ext in (".mp4", ".mkv", ".webm", ".flv"):
            candidate = path.with_suffix(ext)
            if candidate.exists() and candidate.stat().st_size > 0:
                return candidate
    media_id = str(info.get("id") or "")
    if media_id:
        pattern = f"{source_tag}_*{glob_escape(media_id)}*"
        found = [p for p in root.glob(pattern)
                 if p.is_file() and p.stat().st_size and p.suffix.lower() in MEDIA_EXTS]
        if found:
            return max(found, key=lambda p: p.stat().st_mtime)
    return None
