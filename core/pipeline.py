# -*- coding: utf-8 -*-
"""任务编排：登录 / 链接解析 / 列表抓取 / 批量下载。

链接分两条链路：
- 抖音 → 浏览器拦截（无水印原画、支持图集与列表）
- 其它站点 → yt-dlp 通用引擎
"""
from __future__ import annotations

import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import downloader, imagefetch, media, parse, sites, store, ytdlp_engine
from .config import audio_root, image_root, video_root
from .douyin import DouyinClient, LoginRequired, set_login_state
from .jobs import Job

_last_collect_at: float = 0.0
SAFE_MAX_LIMIT = 100
# 不管保不保守，单次抓取最多就要这么多；再多也没意义（平台翻页本来就有深度限制），
# 只会把任务明细撑爆。
HARD_MAX_LIMIT = 300


# ------------------------------------------------------------------ 通用
def _fail_text(exc: BaseException) -> str:
    """失败文案：抖音链路自己那句中文要留着，只砍掉后面 yt-dlp 的英文尾巴。"""
    raw = str(exc)
    if "（另外" in raw:
        return parse._clip(raw.split("（另外")[0], 140)
    return parse.friendly_error(raw)


def _paced_sleep(cfg: dict) -> None:
    if cfg.get("safe_mode", True):
        time.sleep(random.uniform(0.6, 2.0))


def _run_pool(job: Job, cfg: dict, count: int, task) -> None:
    if count <= 0:
        return
    workers = max(1, min(int(cfg.get("concurrency") or 3), 6))
    if cfg.get("safe_mode", True):
        workers = min(workers, 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        def transfer(index):
            job.cancel.ready.wait()
            task(index)
        list(pool.map(transfer, range(count)))


def _summary(job: Job) -> str:
    if job.failed:
        return f"完成，其中 {job.failed} 条失败"
    if job.ok == 0 and job.skipped:
        # 一句「已下载过」不够：用户会以为没下、到处找文件
        return "此前已下载过，文件还在原处（点明细可在访达里定位）"
    return "全部完成"


def _wait_cooldown(job: Job, cfg: dict) -> None:
    """保守模式下，两次抓取之间留出冷却时间。"""
    if not cfg.get("safe_mode", True):
        return
    total = float(cfg.get("cooldown_seconds") or 0)
    if total <= 0:
        return
    left = total - (time.time() - _last_collect_at)
    while left > 0:
        if job.cancel.is_set():
            return
        job.touch(message=f"保守模式：冷却 {int(left) + 1} 秒后开始，降低风控风险")
        time.sleep(1)
        left -= 1


# ------------------------------------------------------------------ 登录
def run_login(job: Job, cfg: dict) -> None:
    job.touch(message="正在打开浏览器，请在窗口里扫码登录…")
    client = DouyinClient(cfg)
    client.login(lambda msg: job.touch(message=msg), cancel=job.cancel)
    job.touch(message="登录成功，登录态已保存在本机")


# ------------------------------------------------------------------ 链接下载
def run_links(job: Job, cfg: dict, text: str) -> None:
    links = sites.parse_links(text)
    if not links:
        raise ValueError("没有识别到链接，请粘贴作品链接或分享文案")

    job.touch(total=len(links), message=f"识别到 {len(links)} 个链接，逐个解析…")
    client = DouyinClient(cfg)
    douyin_pairs: list[tuple[int, dict]] = []
    # (index, url, code, label, note) —— note 是抖音浏览器链路失败的原因，
    # 万一 yt-dlp 兜底也没成，要把那句更准确的话留给用户，而不是 yt-dlp 的原始报错。
    generic_pairs: list[tuple[int, str, str, str, str]] = []

    for url, code, label in links:
        if job.cancel.is_set():
            job.touch(state="canceled", message="已取消")
            return
        index = job.add_item(title=url, source=url, author="", platform=label, state="parsing",
                             message="正在解析（后台进行，不会弹出窗口）")

        if code != "douyin":
            generic_pairs.append((index, url, code, label, ""))
            continue

        def on_status(msg: str, index: int = index) -> None:
            job.update_item(index, message=msg)

        try:
            aweme = client.fetch(url, on_status=on_status)
        except Exception as exc:  # 单条失败不影响其它链接
            message = str(exc)[:300]
            if ytdlp_engine.available():
                job.update_item(index, state="fallback", error=message)
                generic_pairs.append((index, url, code, label, message))
            else:
                job.update_item(index, state="failed", error=message)
                job.bump(done=1, failed=1)
            continue
        job.update_item(index, aweme_id=aweme["id"], title=aweme["title"],
                        author=aweme["author"], state="pending")
        douyin_pairs.append((index, aweme))

    if not douyin_pairs and not generic_pairs:
        raise ValueError("所有链接都没能解析成功，请确认链接有效")

    job.touch(message=f"开始下载 {len(douyin_pairs) + len(generic_pairs)} 条")
    job.checkpoint()
    if douyin_pairs:
        _download_awemes(job, cfg, client, douyin_pairs, "link")
    # 旧的一步下载入口也要沿用预览页的音频识别、图集判断和历史键。
    regular = [(idx, "", url) for idx, url, code, _, _ in generic_pairs if code != "douyin"]
    fallback = [pair for pair in generic_pairs if pair[2] == "douyin"]
    if regular:
        _download_items(job, cfg, regular)
    if fallback:
        _download_generic(job, cfg, fallback)

    if job.cancel.is_set():
        job.touch(state="canceled", message="已取消")
    else:
        job.touch(message=_summary(job))


def _download_generic(job: Job, cfg: dict,
                      pairs: list[tuple[int, str, str, str, str]]) -> None:
    lock = threading.Lock()

    def task(position: int) -> None:
        index, url, code, label, note = pairs[position]
        if job.cancel.is_set():
            job.update_item(index, state="canceled")
            return

        job.update_item(index, state="downloading")
        _paced_sleep(cfg)

        def on_meta(meta: dict) -> None:
            job.update_item(index,
                            title=meta.get("title") or url,
                            author=meta.get("author") or "",
                            platform=label)

        def on_progress(percent: int, done: int, total: int) -> None:
            job.update_item(index, progress=percent, size=total or 0)

        result = None
        error = ""

        # 1) 链接本身就是图片 / 动图，直接存，不必先让 yt-dlp 判定失败
        if imagefetch.is_image_url(url):
            try:
                result = imagefetch.save_direct(url, image_root(cfg), author=label,
                                                on_progress=on_progress,
                                                cancel=job.cancel)
            except downloader.Cancelled:
                job.update_item(index, state="canceled")
                with lock:
                    job.bump(done=1)
                return
            if result is None:
                error = "这个链接不是可直接下载的图片"

        # 2) 视频链路
        if result is None:
            try:
                result = ytdlp_engine.download(url, video_root(cfg), cfg, on_progress,
                                               job.cancel, on_meta)
            except downloader.Cancelled:
                job.update_item(index, state="canceled")
                with lock:
                    job.bump(done=1)
                return
            except Exception as exc:  # noqa: BLE001
                message = str(exc)[:300]
                if not imagefetch.no_video_error(message):
                    error = message
                else:
                    # 3) yt-dlp 说「这里没有视频」→ 当成图文/图片页再试一次
                    job.update_item(index, message="没找到视频，正在找页面里的图片…")
                    try:
                        result = imagefetch.save_from_page(url, image_root(cfg), author=label,
                                                           on_progress=on_progress,
                                                           cancel=job.cancel)
                    except downloader.Cancelled:
                        job.update_item(index, state="canceled")
                        with lock:
                            job.bump(done=1)
                        return
                    except Exception:  # noqa: BLE001
                        result = None
                    if result is None:
                        error = f"{message}（也没找到可下载的图片）"

        if result is None:
            message = error or "下载失败"
            if note:
                # 抖音那条是「先浏览器、再 yt-dlp」，结尾保留我们自己更准确的说法，
                # 别让 yt-dlp 的「Fresh cookies needed」把原因带偏成「要登录」。
                message = f"{note}（另外用 yt-dlp 也试了：{message[:110]}）"
            job.update_item(index, state="failed", error=message[:300])
            with lock:
                job.bump(done=1, failed=1)
            return

        media_id = result.get("id") or url
        title = result.get("title") or url
        count = int(result.get("count") or 1)
        if count > 1:
            title = f"{title} · {count} 张"
        job.update_item(index, state="done", progress=100, path=result["path"],
                        size=result["size"], aweme_id=media_id, title=title,
                        author=result.get("author") or "")
        store.mark(f"{code}:{media_id}", label, title, result.get("author") or "",
                   result["path"], result["size"], "done")
        with lock:
            job.bump(done=1, ok=1)

    _run_pool(job, cfg, len(pairs), task)


# ------------------------------------------------------------------ 两段式：先解析后下载
def prepare_downloads(job: Job, tokens: list[str], sources: dict | None = None) -> list:
    """进入线程池前记录下载意图，排队中的任务也能恢复。"""
    pairs = []
    for token in tokens:
        payload = parse.parsed.get(token)
        if payload is None:
            source = (sources or {}).get(token, "")
            job.add_item(title=source or "解析结果已过期", token=token, source=source,
                         state="failed", error="解析结果已过期，请重新解析")
            job.bump(done=1, failed=1)
            continue
        info = _payload_summary(payload)
        index = job.add_item(title=info["title"], author=info["author"],
                             platform=info["platform"], aweme_id=info["id"],
                             token="" if job.options else token, source=payload.get("url", ""))
        pairs.append((index, token, payload))
    title = job.items[0]["title"] if len(tokens) == 1 else f"{len(tokens)} 个作品"
    job.touch(total=len(tokens), title=title, message="开始下载")
    job.checkpoint()
    return pairs


def run_downloads(job: Job, cfg: dict, tokens: list[str], sources: dict | None = None) -> None:
    run_prepared(job, cfg, prepare_downloads(job, tokens, sources))


def run_prepared(job: Job, cfg: dict, pairs: list) -> None:
    _download_items(job, cfg, pairs)


def run_retry(job: Job, cfg: dict, sources: dict[int, str]) -> None:
    job.checkpoint()
    # 任务中的 token 始终用来关联最初的预览卡。每次重试重新解析源链接。
    _download_items(job, cfg, [(index, "", url) for index, url in sources.items()])


def _download_items(job: Job, cfg: dict, pairs: list) -> None:
    def task(position: int) -> None:
        index, token, payload = pairs[position]

        def on_progress(percent: int, done: int, total: int) -> None:
            job.update_item(index, progress=percent, size=total or 0)

        try:
            if job.cancel.is_set():
                raise downloader.Cancelled()
            if isinstance(payload, str):
                job.update_item(index, state="parsing")
                url = payload
                code, label = sites.detect(url)
                item = parse._one(url, code, label, cfg, DouyinClient(cfg))
                token = item["token"]
                payload = parse.parsed.get(token)
                if not payload:
                    raise ValueError("解析已过期，请重试")
            info = _payload_summary(payload)
            key = parse.history_key(payload.get("code") or payload["type"], info["id"])
            key = media.variant_key(key or payload.get("url", ""), job.options) if job.options else key
            job.update_item(index, title=info["title"], platform=info["platform"],
                            author=info["author"], aweme_id=info["id"])
            saved = store.saved_file(key) if cfg.get("skip_downloaded", True) else None
            if saved:
                job.update_item(index, state="skipped", progress=100, history_key=key, **saved)
                job.bump(done=1, skipped=1)
                return

            job.update_item(index, state="downloading")
            _paced_sleep(cfg)
            if downloader.stopped(job.cancel):
                raise downloader.Cancelled()
            action = job.options.get("action")
            target_cfg = {**cfg, "_history_key": key}
            if action == "gallery":
                payload = media.selected_gallery(payload, job.options["indices"])
            if action and action != "gallery":
                result, label = media.export(payload, target_cfg, job.options, on_progress, job.cancel)
            else:
                result, label = _run_one(payload, target_cfg, on_progress, job.cancel)
            count = int(result.get("count") or 1)
            title = result.get("title") or info["title"]
            if count > 1:
                title = f"{title} · {count} 张"
            if payload["type"] not in ("douyin", "qishui") or (action and action != "gallery"):
                key = key or parse.history_key(payload.get("code") or "media", result.get("id") or token)
                store.mark(key, label, title, info["author"], result["path"], result["size"])
            job.update_item(index, state="done", progress=100, path=result["path"],
                            size=result["size"], title=title, history_key=key)
            job.bump(done=1, ok=1)
        except downloader.Cancelled:
            job.update_item(index, state="canceled")
        except Exception as exc:
            job.update_item(index, state="failed", error=_fail_text(exc))
            job.bump(done=1, failed=1)

    _run_pool(job, cfg, len(pairs), task)
    if not job.cancel.is_set():
        job.touch(message=_summary(job))


def _payload_summary(payload: dict) -> dict:
    kind = payload.get("type")
    if kind == "douyin":
        aweme = payload.get("aweme") or {}
        return {"title": aweme.get("title") or "抖音作品",
                "author": aweme.get("author") or "",
                "platform": "抖音", "id": str(aweme.get("id") or "")}
    if kind == "qishui":
        track = payload.get("track") or {}
        return {"title": track.get("title") or "汽水音乐",
                "author": track.get("author") or "",
                "platform": track.get("platform") or "汽水音乐",
                "id": str(track.get("id") or "")}
    if kind == "gallery":
        page = payload["page"]
        return {"title": page["title"], "author": page.get("author", ""), "platform": payload["label"],
                "id": page.get("id") or imagefetch.image_id(payload["url"])}
    if kind == "image":
        url = payload.get("url") or ""
        name = imagefetch.display_name(url)
        return {"title": name, "author": "",
                "platform": payload.get("label") or "图片",
                "id": imagefetch.image_id(url)}
    info = payload.get("info") or {}
    return {"title": info.get("title") or payload.get("url") or "视频",
            "author": info.get("author") or "",
            "platform": payload.get("label") or "视频",
            "id": str(info.get("id") or "")}


def _run_one(payload: dict, cfg: dict, on_progress, cancel):
    kind = payload.get("type")
    if kind == "douyin":
        aweme = payload["aweme"]
        headers = parse.media_headers(payload)
        result = downloader.save_aweme(aweme, cfg, headers, "link", on_progress, cancel)
        return result, "抖音"
    if kind == "qishui":
        result = downloader.save_audio(payload["track"], cfg, on_progress, cancel)
        return result, "汽水音乐"
    if kind == "gallery":
        result = imagefetch.save_page(payload["page"], image_root(cfg), on_progress=on_progress,
                                      cancel=cancel, cfg=cfg, key=cfg["_history_key"])
        if result is None:
            raise downloader.DownloadFailed("图集没有保存成功")
        return result, "图片"
    if kind == "image":
        url = payload["url"]
        result = imagefetch.save_direct(url, image_root(cfg), on_progress=on_progress, cancel=cancel,
                                        cfg=cfg, key=cfg["_history_key"])
        if result is None:
            raise downloader.DownloadFailed("这个地址没下到图片")
        return result, "图片"
    url = payload.get("url") or ""
    audio = payload["info"].get("kind") == "audio"
    root = audio_root(cfg) if audio else video_root(cfg)
    result = ytdlp_engine.download(url, root, cfg, on_progress, cancel,
                                   prepared=payload.get("prepared"), audio=audio)
    return result, "音频" if audio else "视频"


# ------------------------------------------------------------------ 列表抓取
def run_collect(job: Job, cfg: dict, kind: str, limit: int) -> None:
    global _last_collect_at
    safe = bool(cfg.get("safe_mode", True))
    limit = max(1, min(int(limit), HARD_MAX_LIMIT))
    if safe:
        limit = min(limit, SAFE_MAX_LIMIT)
    label = "我喜欢" if kind == "like" else "我的收藏"
    try:
        _wait_cooldown(job, cfg)
        if job.cancel.is_set():
            job.touch(state="canceled", message="已取消")
            return

        client = DouyinClient(cfg)
        job.touch(message=f"正在打开「{label}」页面，请稍候…")
        # 增量收集：把已下载过的 ID 交给抓取层，连续命中说明翻到了旧内容，可以提前收手。
        known = store.known_ids() if cfg.get("skip_downloaded", True) else set()

        def on_progress(count: int, message: str = "") -> None:
            job.touch(total=count, message=message or f"已读取 {count} 条")

        try:
            awemes = client.collect(kind, limit, on_progress, known=known, cancel=job.cancel)
        except LoginRequired:
            set_login_state(False)
            raise
        set_login_state(True)
        if not awemes:
            raise ValueError("没有读到作品。可能列表为空、需要登录，或页面弹出了验证码")

        seen: set[str] = set()
        pairs: list[tuple[int, dict]] = []
        for aweme in awemes:
            if aweme["id"] in seen:
                continue
            seen.add(aweme["id"])
            index = job.add_item(aweme_id=aweme["id"], title=aweme["title"], source=aweme.get("share_url") or f"https://www.douyin.com/video/{aweme['id']}",
                                 author=aweme["author"], platform="抖音",
                                 state="pending")
            pairs.append((index, aweme))

        note = f"（{client.last_note}）" if client.last_note else ""
        job.touch(total=len(pairs), note=client.last_note, message=f"读取到 {len(pairs)} 条，开始下载{note}")
        job.checkpoint()
        _download_awemes(job, cfg, client, pairs, kind)
        if not job.cancel.is_set():
            job.touch(message=_summary(job))
    finally:
        _last_collect_at = time.time()



def _download_awemes(job: Job, cfg: dict, client: DouyinClient,
                     pairs: list[tuple[int, dict]], kind: str) -> None:
    headers = client.media_headers()
    known = store.known_ids() if cfg.get("skip_downloaded", True) else set()
    lock = threading.Lock()

    def task(position: int) -> None:
        index, aweme = pairs[position]
        if job.cancel.is_set():
            job.update_item(index, state="canceled")
            return
        saved = store.saved_file(aweme["id"]) if aweme["id"] in known else None
        if saved:
            job.update_item(index, state="skipped", progress=100, **saved)
            with lock:
                job.bump(done=1, skipped=1)
            return

        job.update_item(index, state="downloading")
        _paced_sleep(cfg)

        def on_progress(percent: int, done: int, total: int) -> None:
            job.update_item(index, progress=percent, size=total or 0)

        try:
            result = downloader.save_aweme(aweme, cfg, headers, kind,
                                           on_progress, job.cancel)
        except downloader.Cancelled:
            job.update_item(index, state="canceled")
            with lock:
                job.bump(done=1)
            return
        except Exception as exc:  # noqa: BLE001
            job.update_item(index, state="failed", error=_fail_text(exc))
            with lock:
                job.bump(done=1, failed=1)
            return

        job.update_item(index, state="done", progress=100,
                        path=result["path"], size=result["size"])
        with lock:
            job.bump(done=1, ok=1)
            job.touch(message=f"已处理 {job.done} 条")

    _run_pool(job, cfg, len(pairs), task)
