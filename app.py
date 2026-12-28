# -*- coding: utf-8 -*-
"""本地服务：FastAPI + 单页界面。

启动： python app.py    （或 ./run.sh）
默认地址： http://127.0.0.1:8800
"""
from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import threading
import time
import traceback
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, urlparse

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from core import remote as outbound, security
from pydantic import BaseModel, Field

from core import browser as browser_mod
from core import config as cfgmod
from core import parse as parsermod
from core import downloader, imagefetch, launcher, media, naming, pipeline, sites, store, system, ytdlp_engine
from core.douyin import DouyinClient, login_state
from core.jobs import manager

ROOT = Path(__file__).resolve().parent
WEB = ROOT / "web"
MAX_LINKS_PER_JOB = 150


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _startup()
    try:
        yield
    finally:
        manager.shutdown()


app = FastAPI(title="视频下载器", openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(security.LocalOnly)
app.mount("/static", StaticFiles(directory=str(WEB)), name="static")

LOG_PATH = cfgmod.DATA_DIR / "app.log"
LOG_MAX = 512 * 1024


@app.exception_handler(Exception)
async def _log_unhandled(request: Request, exc: Exception):
    """接口炸了别只回一句 Internal Server Error —— 把栈写进 data/app.log，
    下次再出问题能直接看出是哪一行，不用靠猜。"""
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX:
            LOG_PATH.replace(LOG_PATH.with_suffix(".log.1"))
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] "
                     f"{request.method} {request.url.path}\n")
            fh.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:  # noqa: BLE001
        pass
    return JSONResponse({"detail": "服务器内部出错了，详情记在 data/app.log"}, status_code=500)


@app.exception_handler(RequestValidationError)
async def invalid_parameters(request, exc):
    # 不把失败请求里包含的 Cookie 等配置值回显给客户端。
    return JSONResponse({"detail": "请求参数格式有误"}, status_code=422)


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", media_type="text/plain")


@app.post("/api/session")
def session(request: Request):
    response = Response(status_code=204)
    response.set_cookie(f"vp_media_{request.scope['server'][1]}", security.MEDIA_KEY,
                        path="/api/", httponly=True, samesite="strict")
    return response


# ----------------------------------------------------------------- 模型
class LinkBody(BaseModel):
    text: str = Field("", max_length=1024 * 1024)


class CoverBody(BaseModel):
    url: str
    title: str = ""
    author: str = ""


class CollectBody(BaseModel):
    kind: str = "like"
    limit: int = 50


class ConfigBody(BaseModel):
    download_dir: str | None = None
    concurrency: int | None = None
    headless: bool | None = None
    download_images: bool | None = None
    save_metadata: bool | None = None
    skip_downloaded: bool | None = None
    filename_template: str | None = None
    cookie: str | None = None
    use_browser_cookies: bool | None = None
    safe_mode: bool | None = None
    cooldown_seconds: int | None = None


class ExportBody(BaseModel):
    action: str
    indices: list[int] = []
    start: float = 0
    end: float = 0


class DownloadBody(BaseModel):
    export: ExportBody | None = None
    tokens: list[str] = Field(default_factory=list, max_length=MAX_LINKS_PER_JOB)
    sources: dict[str, str] = Field(default_factory=dict, max_length=MAX_LINKS_PER_JOB)


class RetryBody(BaseModel):
    index: int | None = None


def public_config(config: dict) -> dict:
    result = dict(config)
    result["cookie_set"] = bool(result.pop("cookie", ""))
    return result


@app.get("/api/health")
def health() -> dict:
    return {"app": "VideoParser", "instance": launcher.INSTANCE,
            "ready": all((WEB / f).is_file() for f in ("index.html", "theme.js", "style.css", "app.js", "media.js", "icons.svg", "tray.webp", "favicon.svg"))}


# ----------------------------------------------------------------- 页面
@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB / "index.html")


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


# ----------------------------------------------------------------- 状态
@app.get("/api/status")
def status() -> dict:
    """首页要的一块状态。任何一块读失败都只是「这块空着」，不能让整个接口 500 ——
    之前数据库被锁住时它整条挂掉，页脚就变成「保存到 — · 已下载 0 个作品」。"""
    cfg = cfgmod.load()
    state = login_state()
    root = cfgmod.download_root(cfg)
    notes: list[str] = []

    def soft(fn, default, label):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            notes.append(f"{label}：{exc.__class__.__name__}")
            return default

    return {
        "logged_in": bool(state.get("logged_in")),
        "login_at": state.get("at", 0),
        "download_dir": str(root),
        "counts": soft(store.counts, None, "统计"),
        "config": public_config(cfg),
        "ytdlp": soft(ytdlp_engine.available, False, "yt-dlp"),
        "ytdlp_version": soft(ytdlp_engine.version, "", "yt-dlp 版本"),
        "cookies_usable": soft(ytdlp_engine.cookies_usable, True, "Cookie"),
        "cookies_note": soft(ytdlp_engine.cookie_note, "", "Cookie 说明"),
        "warnings": notes,
    }


@app.get("/api/config")
def get_config() -> dict:
    return public_config(cfgmod.load())


@app.post("/api/config")
def set_config(body: ConfigBody) -> dict:
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if "concurrency" in patch:
        patch["concurrency"] = max(1, min(int(patch["concurrency"]), 6))
    if "cooldown_seconds" in patch:
        patch["cooldown_seconds"] = max(0, min(int(patch["cooldown_seconds"]), 300))
    if "download_dir" in patch:
        raw = str(patch["download_dir"]).strip()
        if not raw:
            raise HTTPException(400, "下载目录不能为空")
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute() or "\x00" in raw:
                raise ValueError
            path = path.resolve()
        except (ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(400, "请选择有效的绝对路径") from exc
        if path.is_relative_to(ROOT):
            raise HTTPException(400, "请在项目目录之外保存下载文件")
        if path.exists() and not path.is_dir():
            raise HTTPException(400, "该路径已存在且不是文件夹")
        try:
            path.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            raise HTTPException(400, f"下载目录不可用：{exc}") from exc
        patch["download_dir"] = str(path)
    if "filename_template" in patch:
        template = str(patch["filename_template"]).strip()
        patch["filename_template"] = template or cfgmod.DEFAULTS["filename_template"]
    if "use_browser_cookies" in patch and patch["use_browser_cookies"] != cfgmod.load().get("use_browser_cookies"):
        # 切换开关时清除上次导出状态。
        ytdlp_engine.reset_cookies()
    return public_config(cfgmod.save(patch))


# ----------------------------------------------------------------- 登录
@app.post("/api/login")
def login() -> dict:
    job = manager.create("login", "登录抖音")
    manager.submit(job, pipeline.run_login, cfgmod.load())
    return job.snapshot()


@app.post("/api/login/check")
def check_login() -> dict:
    try:
        ok = DouyinClient(cfgmod.load()).check_login()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"检测失败：{exc}") from exc
    return {"logged_in": ok}


# ----------------------------------------------------------------- 解析（先看再下）
@app.get("/api/sources")
def sources() -> dict:
    return {"sites": [s._asdict() for s in sites.SITES], "pattern": sites.URL_RE.pattern,
            "trailing": sites.TRAILING, "limit": parsermod.MAX_LINKS}


def _preview_item(item):
    """仅传给浏览器当前解析结果中的媒体引用，代理不接受任意网址。"""
    payload = parsermod.parsed.get(item["token"])
    if payload is None:
        return {**item, "cover": "", "audio": "", "thumbs": []}
    refs = {}
    result = dict(item)
    for key in ("audio", "cover"):
        if item.get(key):
            refs[key] = item[key]
            result[key] = item["token"] + "." + key
    if item.get("thumbs"):
        result["thumbs"] = []
        for i, url in enumerate(item["thumbs"]):
            refs[str(i)] = url
            result["thumbs"].append(item["token"] + "." + str(i))
    payload["preview_refs"] = refs
    return result


def _preview_url(ref, *, audio=False):
    token, _, key = ref.partition(".")
    payload = parsermod.parsed.get(token) or {}
    url = payload.get("preview_refs", {}).get(key)
    if not url or (key == "audio") != audio:
        raise HTTPException(410, "预览已过期，请重新解析")
    return url


@app.post("/api/parse")
def parse_links(body: LinkBody) -> dict:
    """只解析，不下载。返回每条链接的封面/标题/作者，等用户点「下载」。"""
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "先粘贴一个链接")
    try:
        result = parsermod.parse_text(text, cfgmod.load())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"解析失败：{exc}") from exc
    result["items"] = [_preview_item(item) for item in result["items"]]
    return result


@app.post("/api/parse/stream")
def parse_stream(body: LinkBody) -> StreamingResponse:
    """一条一条往下吐（NDJSON）。贴 100 个链接时，先出来的卡片先画出来。"""
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "先粘贴一个链接")
    cfg = cfgmod.load()

    def gen():
        try:
            for event in parsermod.iter_parse(text, cfg):
                if event.get("type") == "item":
                    event["item"] = _preview_item(event["item"])
                yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception as exc:  # noqa: BLE001
            payload = {"type": "error", "done": 0, "total": 0,
                       "error": {"url": "", "message": parsermod.friendly_error(exc)}}
            yield (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    return StreamingResponse(
        gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.post("/api/download")
def download(body: DownloadBody) -> dict:
    tokens = [t for t in (body.tokens or []) if t][:MAX_LINKS_PER_JOB]
    if not tokens:
        raise HTTPException(400, "没有选中要下载的内容")
    options = {}
    if body.export:
        spec = body.export
        if len(tokens) != 1 or spec.action not in ("audio", "gallery", "clip"):
            raise HTTPException(400, "导出选项无效")
        payload = parsermod.parsed.get(tokens[0])
        if not payload:
            raise HTTPException(410, "预览已过期，请重新解析")
        options["action"] = spec.action
        if spec.action == "clip":
            if not 0 <= spec.start < spec.end <= 604800 or spec.end - spec.start < .09:
                raise HTTPException(400, "片段时间无效")
            options.update(start=round(spec.start, 3), end=round(spec.end, 3))
        if spec.action == "gallery":
            indices = sorted(set(spec.indices))
            try:
                media.selected_gallery(payload, indices)
            except downloader.DownloadFailed as exc:
                raise HTTPException(400, str(exc)) from exc
            options["indices"] = indices
    job = manager.create("link", "下载")
    job.options = options
    sources = {t: url for t, url in body.sources.items() if t in tokens
               and url.startswith(("http://", "https://"))}
    pairs = pipeline.prepare_downloads(job, tokens, sources)
    manager.submit(job, pipeline.run_prepared, cfgmod.load(), pairs)
    return job.snapshot()


# ---- 解析历史：解析过的链接留一份标题，方便回头再解 ----
@app.get("/api/history/parse")
def parse_history(limit: int = 60) -> dict:
    return {"items": store.parse_history(min(max(1, limit), 300))}


@app.post("/api/history/parse/clear")
def clear_parse_history() -> dict:
    return {"cleared": store.clear_parse_history()}


# ---- 封面代理：抖音/B站的图床都挑 Referer，直接 <img src> 会被 403 ----
_THUMB_CACHE: dict[str, tuple[bytes, str, float]] = {}
_THUMB_LOCK = threading.Lock()
THUMB_MAX = 200
THUMB_TTL = 1800
THUMB_BYTES = 8 * 1024 * 1024


@app.get("/api/thumb")
def thumb(u: str) -> Response:
    # 浏览器只持有引用，带签名的图片地址按原样留在解析缓存中。
    url = _preview_url(u)
    with _THUMB_LOCK:
        hit = _THUMB_CACHE.get(url)
        if hit and time.time() - hit[2] < THUMB_TTL:
            return Response(hit[0], media_type=hit[1],
                            headers={"Cache-Control": "max-age=1800"})
    headers = {
        "User-Agent": browser_mod.USER_AGENT,
        "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    }
    host = (urlparse(url).hostname or "").lower()
    referer = "https://www.xiaohongshu.com/" if host.endswith(".xhscdn.com") else "https://www.douyin.com/"
    for extra in ({}, {"Referer": referer}):
        try:
            with outbound.get(url, headers={**headers, **extra}, timeout=8) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status_code != 200 or not ctype.startswith("image/"):
                    continue
                buf = bytearray()
                for chunk in resp.iter_content(64 * 1024):
                    if len(buf) + len(chunk) > THUMB_BYTES:
                        raise HTTPException(502, "封面超过大小限制")
                    buf.extend(chunk)
                body = bytes(buf)
        except requests.RequestException:
            # 部分图床在响应头返回后断开连接，重试时也需要覆盖读取过程。
            continue
        ext = imagefetch.image_format(body[:16])
        if not ext:
            continue
        ctype = mimetypes.types_map.get(ext) or "image/" + ext[1:]
        with _THUMB_LOCK:
            _THUMB_CACHE[url] = (body, ctype, time.time())
            while len(_THUMB_CACHE) > THUMB_MAX or sum(len(row[0]) for row in _THUMB_CACHE.values()) > 64 * 1024 * 1024:
                oldest = min(_THUMB_CACHE, key=lambda k: _THUMB_CACHE[k][2])
                _THUMB_CACHE.pop(oldest, None)
        return Response(body, media_type=ctype, headers={"Cache-Control": "max-age=1800"})
    raise HTTPException(502, "封面取不到")


_cover_lock = threading.Lock()


@app.post("/api/cover")
def save_cover(body: CoverBody) -> dict:
    """复用已预览的图片，封面和原作品分开去重，互不占用下载任务。"""
    data = thumb(body.url).body
    ext = imagefetch.image_format(data[:16])
    if not ext:
        raise HTTPException(422, "没有可保存的图片封面")
    digest = hashlib.sha256(data).hexdigest()
    key = "cover:" + digest
    cfg = cfgmod.load()
    title = body.title.strip()[:200] or "作品"
    stem = downloader.build_stem({"date": time.strftime("%Y-%m-%d"), "id": digest[:12],
                                  "title": title, "author": body.author}, cfg)
    with _cover_lock:
        saved = store.saved_file(key)
        if saved:
            return saved
        with naming.reserve(cfgmod.image_root(cfg), stem + "_封面", ext) as path:
            try:
                with path.open("xb") as file:
                    try:
                        file.write(data)
                    except OSError:
                        path.unlink(missing_ok=True)
                        raise
            except OSError as exc:
                raise HTTPException(500, "封面保存失败，请检查图片目录和剩余空间") from exc
            store.mark(key, "封面", title + " · 封面", body.author, str(path), len(data))
            return {"path": str(path), "size": len(data)}


@app.get("/api/subtitles/{token}/{lang}")
def subtitle(token: str, lang: str):
    payload = parsermod.parsed.get(token) or {}
    info = payload.get("info") or {}
    track = info.get("tracks", {}).get(lang)
    if not track:
        raise HTTPException(404, "字幕已过期，请重新解析")
    try:
        if track.get("data"):
            data = track["data"].encode()
        else:
            url = track["url"]
            headers = {"User-Agent": browser_mod.USER_AGENT, "Referer": payload["url"]}
            with outbound.get(url, headers=headers, timeout=15) as resp:
                resp.raise_for_status()
                data = bytearray()
                for chunk in resp.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > 10 * 1024 * 1024:
                        raise HTTPException(413, "字幕文件过大")
        result = media.subtitle_srt(bytes(data), track["ext"])
        if not result or b"-->" not in result:
            raise ValueError()
    except (requests.RequestException, ValueError, TypeError, KeyError, subprocess.SubprocessError,
            downloader.DownloadFailed) as exc:
        raise HTTPException(502, "无法读取字幕，请重新解析") from exc
    name = downloader.build_stem(info, cfgmod.load()) + "." + lang + ".srt"
    return Response(result, media_type="application/octet-stream",
                    headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)})


@app.get("/api/video/{token}")
def video_preview(token: str, request: Request, sound: bool = False, remote: bool = False):
    payload = parsermod.parsed.get(token)
    if not payload:
        raise HTTPException(410, "预览已过期")
    local = media.original(payload)
    if local and not remote and not sound:
        return FileResponse(local)
    for url, headers in media.video_streams(payload, sound):
        headers = {"User-Agent": browser_mod.USER_AGENT, **headers, "Accept-Encoding": "identity"}
        if request.headers.get("range"):
            headers["Range"] = request.headers["range"]
        try:
            resp = outbound.get(url, headers=headers, timeout=(8, 30))
        except requests.RequestException:
            continue
        ctype = resp.headers.get("Content-Type", "").split(";")[0].lower()
        if resp.status_code not in (200, 206) or not (ctype.startswith("video/") or
                (sound and ctype.startswith("audio/")) or ctype == "application/octet-stream"):
            resp.close()
            continue
        out = {k: resp.headers[k] for k in ("Content-Length", "Content-Range", "Accept-Ranges") if k in resp.headers}
        out.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})

        def chunks():
            with resp:
                yield from resp.iter_content(64 * 1024)

        return StreamingResponse(chunks(), status_code=resp.status_code, headers=out,
                                 media_type="audio/mp4" if sound and ctype in ("video/mp4", "application/octet-stream")
                                 else "video/mp4" if ctype == "application/octet-stream" else ctype)
    raise HTTPException(502, "该来源无法直接预览")


@app.get("/api/audio")
def audio_proxy(u: str, request: Request) -> StreamingResponse:
    """音源代理，只给卡片上的「试听」用。

    抖音的 CDN 认 Referer：从本页发出去的请求带着 127.0.0.1 会被 403，
    而浏览器不给 <audio> 改 Referer（设 referrerPolicy 也不生效），所以由后端去取
    —— 后端不带 Referer。Range 原样转过去，试听时才能拖动进度条。
    """
    url = _preview_url(u, audio=True)
    headers = {"User-Agent": browser_mod.USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    rng = request.headers.get("range")
    if rng:
        headers["Range"] = rng
    try:
        resp = outbound.get(url, headers=headers, timeout=15)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"音源取不到：{exc}") from exc
    if resp.status_code not in (200, 206):
        resp.close()
        raise HTTPException(502, "音源取不到")

    ctype = (resp.headers.get("Content-Type") or "audio/mp4").split(";")[0].strip()
    ctype = ctype.lower()
    if ctype in ("video/mp4", "application/octet-stream"):
        ctype = "audio/mp4"
    if not re.fullmatch(r"audio/[a-z0-9.+-]+", ctype):
        resp.close()
        raise HTTPException(502, "来源未返回音频")
    out = {"Accept-Ranges": resp.headers.get("Accept-Ranges") or "bytes"}
    for key in ("Content-Range", "Content-Length"):
        if resp.headers.get(key):
            out[key] = resp.headers[key]

    def body():
        try:
            for chunk in resp.iter_content(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            resp.close()

    return StreamingResponse(body(), status_code=resp.status_code,
                             media_type=ctype, headers=out)


# ----------------------------------------------------------------- 任务
@app.post("/api/jobs/links")
def create_links(body: LinkBody) -> dict:
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "请先粘贴抖音链接或分享文案")
    links = sites.parse_links(text)
    if not links:
        raise HTTPException(400, "没有识别到链接，请粘贴作品链接或分享文案")
    if len(links) > MAX_LINKS_PER_JOB:
        raise HTTPException(400, f"一次最多 {MAX_LINKS_PER_JOB} 个链接，请分批提交")
    job = manager.create("link", "链接下载")
    manager.submit(job, pipeline.run_links, cfgmod.load(), text)
    return job.snapshot()


@app.post("/api/jobs/collect")
def create_collect(body: CollectBody) -> dict:
    kind = body.kind if body.kind in ("like", "favorite") else "like"
    limit = max(1, min(int(body.limit or 50), 1000))
    title = "我喜欢" if kind == "like" else "我的收藏"
    job = manager.create(kind, title)
    manager.submit(job, pipeline.run_collect, cfgmod.load(), kind, limit)
    return job.snapshot()


@app.get("/api/jobs")
def list_jobs() -> dict:
    return {"jobs": manager.list()}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(404, "任务不存在")
    if job.state not in ("queued", "running"):
        return job.snapshot()
    job.cancel.set()
    job.checkpoint()
    job.touch(message="正在取消…")
    return job.snapshot()


@app.post("/api/jobs/{job_id}/pause")
def pause_job(job_id: str, paused: bool) -> dict:
    job = manager.get(job_id)
    if not job or job.state not in ("running", "queued") or job.kind == "login":
        raise HTTPException(409, "任务已结束")
    job.cancel.pause(paused)
    return job.snapshot()


@app.delete("/api/jobs/{job_id}")
def dismiss_job(job_id: str) -> dict:
    manager.dismiss(job_id)
    return {}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str, body: RetryBody) -> dict:
    job = manager.get(job_id)
    if job is None:
        raise HTTPException(404, "任务已过期，请重新解析")
    cfg = cfgmod.load()
    try:
        sources = job.prepare_retry(body.index)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    job.checkpoint()
    manager.submit(job, pipeline.run_retry, cfg, sources)
    return job.snapshot()


@app.get("/api/history")
def history(limit: int = 30, offset: int = 0, q: str = "", kind: str = "all") -> dict:
    return {**store.library(max(1, min(limit, 200)), max(0, offset), q, kind), "counts": store.counts()}


_thumbnail_slots = threading.BoundedSemaphore(2)


@lru_cache(maxsize=192)
def _preview_frame(path: Path, modified: int) -> bytes:
    # 只在打开“已下载”时按需取帧。缓存以修改时间区分，同一时刻最多两个进程。
    with _thumbnail_slots:
        frame = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "1",
             "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-frames:v", "1", "-vf", "scale=384:272:force_original_aspect_ratio=increase,crop=384:272",
             "-threads", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5,
        )
        return frame.stdout if frame.returncode == 0 else b""


@app.get("/api/history/thumb")
def history_thumb(id: str) -> Response:
    saved = store.saved_file(id)
    if saved:
        try:
            path = Path(saved["path"])
            if path.is_dir():
                path = next(p for p in sorted(path.iterdir())
                            if p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".heic"})
            data = _preview_frame(path.resolve(), path.stat().st_mtime_ns)
            if data:
                return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})
        except (OSError, StopIteration, subprocess.TimeoutExpired):
            pass
    return Response(status_code=204)


# ----------------------------------------------------------------- 系统
@app.post("/api/pick-folder")
def pick_folder() -> dict:
    """弹出系统自带的文件夹选择框，返回选中的路径（用户取消则 canceled=true）。"""
    try:
        chosen = system.pick_folder("选择视频下载目录")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"打不开选择窗口：{exc}") from exc
    if not chosen:
        return {"path": "", "canceled": True}
    path = Path(chosen).expanduser()
    if path.exists() and not path.is_dir():
        raise HTTPException(400, "选中的不是文件夹")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"这个位置不可写：{exc}") from exc
    return {"path": str(path), "canceled": False}


@app.post("/api/open")
def open_folder(payload: dict | None = None) -> dict:
    cfg = cfgmod.load()
    target = (payload or {}).get("path") or ""
    if not isinstance(target, str) or "\x00" in target:
        raise HTTPException(400, "路径不合法")
    path = Path(target) if target else None
    if path and (not path.is_absolute() or
                 (path != cfgmod.download_root(cfg) and not store.has_download_path(str(path)))):
        raise HTTPException(403, "只允许定位下载目录或已下载的作品")
    # 没给路径（或给的路径已经被删/被挪走）：优先落到最近下载的那个文件上。
    # 直接开 download_root 会把人丢进 Downloads 那一百多个杂物里，找不着刚下的东西。
    if path is not None and not path.exists():
        raise HTTPException(404, "文件已移动或删除，请重新解析")
    if path is None:
        path = None
        for row in store.recent(30):
            candidate = (row.get("path") or "").strip()
            if not candidate:
                continue
            candidate_path = Path(candidate).expanduser()
            if candidate_path.exists():
                path = candidate_path
                break
        if path is None:
            path = cfgmod.download_root(cfg)
    # 给的是文件就顺手选中它 —— 只开目录等于让用户自己在几十个文件里翻
    if path.is_symlink() or not (path.is_dir() or path.is_file()):
        raise HTTPException(403, "无法定位此路径")
    reveal = path.is_file()
    if reveal:
        # 文件所在的那一层才是用户想看的目录
        folder = path.parent
    else:
        folder = path
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)] if reveal else ["open", "-a", "Finder", str(folder)])
        elif sys.platform.startswith("win"):
            subprocess.Popen(["explorer", f"/select,{path}"] if reveal else ["explorer", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"打不开目录：{exc}") from exc
    return {"ok": True, "path": str(folder), "file": str(path) if reveal else ""}


# ----------------------------------------------------------------- 启动
def _probe_login() -> None:
    try:
        DouyinClient(cfgmod.load()).check_login()
    except Exception:
        pass
    finally:
        try:
            browser_mod.worker.run(lambda worker: worker.close_context(), timeout=30)
        except Exception:
            pass


def _startup() -> None:
    cfgmod.ensure_dirs()
    manager.restore()
    Path(cfgmod.load()["download_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
    # 统计与列表已按实际路径过滤。外接盘离线时保留历史，重连后可恢复。
    try:
        used = any(cfgmod.BROWSER_DIR.iterdir())
    except Exception:
        used = False
    if used:
        threading.Thread(target=_probe_login, daemon=True).start()


if __name__ == "__main__":
    options = launcher.arguments()
    if options.background or options.desktop:
        launcher.launch(options)
    else:
        cfgmod.ensure_dirs()
        with launcher.bind_server(options.port) as sock:
            port = sock.getsockname()[1]
            launcher.save_key(port, security.ACCESS_KEY)
            launcher.PORT_FILE.write_text(str(port))
            if sys.stdout.isatty():
                print(f"视频下载器 → {launcher.local_url(port)}", flush=True)
            server = uvicorn.Server(uvicorn.Config(
                app, host=launcher.HOST, port=port, log_level="warning", server_header=False,
                access_log=False, proxy_headers=False, limit_concurrency=80,
            ))
            try:
                server.run(sockets=[sock])
            finally:
                launcher.key_path(port).unlink(missing_ok=True)
