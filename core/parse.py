# -*- coding: utf-8 -*-
"""两段式：先解析「这条链接里有什么」，等用户点了下载再落盘。

解析结果只放在进程内存里，前端拿到的是一串 token；下载时按 token 取回。
这样前端不用来回传 CDN 地址（那些地址还带签名），也不会因为页面刷新
把解析结果弄丢到一半。
"""
from __future__ import annotations

import random
import re
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlparse

from . import imagefetch, qishui, sites, store, ytdlp_engine, remote
from .douyin import DouyinClient
from .downloader import DownloadFailed

MAX_LINKS = 120      # 一次最多解析这么多条（前端粘贴 100 条也够）
MAX_ITEMS = 400      # 内存里最多留这么多份解析结果，要装得下一整批
WORKERS = 3


class ParsedStore:
    """token → 解析结果。超出上限就丢最旧的。"""

    def __init__(self, limit: int = MAX_ITEMS) -> None:
        self._lock = threading.Lock()
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._limit = limit

    def put(self, payload: dict) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._data[token] = payload
            while len(self._data) > self._limit:
                self._data.popitem(last=False)
        return token

    def get(self, token: str) -> dict | None:
        with self._lock:
            item = self._data.get(token)
            if item is not None:
                self._data.move_to_end(token)
            return item

    def drop(self, token: str) -> None:
        with self._lock:
            self._data.pop(token, None)


parsed = ParsedStore()


def history_key(code: str, media_id: str) -> str:
    if not media_id:
        return ""
    return media_id if code == "douyin" else f"{code}:{media_id}"


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


# yt-dlp 抛的是一大段英文 + 让人去提 issue 的链接，直接糊到界面上很劝退。
# 只翻最常见的几种；翻不出来的统一给一句中文，英文一律不进界面。
_ERROR_MAP = (
    (("tls fingerprint", "ip address is blocked", "access to this resource has been denied"),
     "站点限制了当前网络访问，请尝试其他公开作品"),
    (("account authentication is required", "login required", "log in to"),
     "这条作品需要登录，公开链接也可能受到平台限制"),
    (("sign in to confirm", "not a bot", "confirm your age", "age-restricted"),
     "这条需要登录态才能看：设置里打开「使用 Chrome 登录态」再试"),
    (("private video", "members-only", "join this channel", "this video is private"),
     "这条是私密 / 会员内容，打开「使用 Chrome 登录态」用你自己的账号试"),
    (("in your country", "geo restrict", "not available in your"),
     "地区限制，这个地区看不了"),
    (("unsupported url", "no suitable extractor"),
     "暂不支持该页面，请尝试作品的完整链接"),
    (("no video formats", "requested format is not available", "no formats found"),
     "这条没有能下的内容（可能已下架，或者要登录才给看）"),
    (("http error 401", "http error 403", "forbidden"),
     "对方拒绝了这次请求，过一会儿再试，或者打开「使用 Chrome 登录态」"),
    (("extractor error", "keyerror('bvid')", "unable to extract"),
     "这条没解析出来，可能已删除、或者链接不全"),
    (("video unavailable", "does not exist", "has been removed", "not found", "404"),
     "这条作品不存在或已被删除"),
    (("timed out", "timeout", "connection reset", "connection aborted", "max retries",
      "unable to download webpage"),
     "网络没连上，重试一次通常就好"),
)


def _clip(text: str, limit: int = 88) -> str:
    """去掉 URL 和 yt-dlp 的模板话，留一句能看的。"""
    text = re.sub(r"https?://\S+", "", text or "")
    for stop in ("; please report", " please report", "Confirm you are", "You might want to use"):
        idx = text.find(stop)
        if idx > 0:
            text = text[:idx]
    text = re.sub(r"\s+", " ", text).strip(" ：:;,.，。")
    return text[:limit].strip()


def friendly_error(exc: BaseException | str, url: str = "") -> str:
    """把底层报错变成一句人话。界面上不出现英文原文。"""
    raw = str(exc).strip()
    low = raw.lower()
    for keys, message in _ERROR_MAP:
        if any(key in low for key in keys):
            return message
    clipped = _clip(raw)
    # 中文报错（我们自己抛的）原样用，英文一律换成固定说法
    if clipped and re.search(r"[\u4e00-\u9fff]", clipped):
        return clipped
    host = _host(url)
    return f"{host} 这条没解析出来，可能链接失效了" if host else "这条没解析出来，可能链接失效了"


def _list_url(url, code):
    parsed_url = urlparse(url)
    path = parsed_url.path.rstrip("/")
    query = parse_qs(parsed_url.query)
    if code == "youtube":
        if path == "/playlist" and query.get("list"):
            return url
        channel = r"/(?:@[^/]+|(?:channel|user|c)/[^/]+)"
        if re.fullmatch(channel, path):
            return parsed_url._replace(path=path+"/videos").geturl()
        if re.fullmatch(channel + "/(?:videos|shorts|streams)", path):
            return url
    if code == "bilibili":
        if parsed_url.hostname == "space.bilibili.com" or path.startswith(("/list/", "/medialist/")):
            return url
        if path.startswith("/video/") and not query.get("p"):
            return url
    if code == "soundcloud" and "/sets/" in path:
        return url
    return None


def _expand(links, cfg):
    # 只展开一层，同一批普通链接和合集共用上限。单条 B 站视频复用探测结果。
    results, cached, failures = {}, {}, {}
    expanded = False
    for url, code, label in links[:MAX_LINKS]:
        target = _list_url(url, code)
        if not target:
            results[url] = (url, code, label)
        else:
            try:
                info = ytdlp_engine.probe(target, cfg, expand=MAX_LINKS+1)
                if "entries" not in info:
                    cached[url] = info
                    results[url] = (url, code, label)
                    continue
                expanded = True
                found = False
                for entry in info["entries"]:
                    child = entry.get("webpage_url") or entry.get("url") or ""
                    if code == "youtube" and re.fullmatch(r"[a-zA-Z0-9_-]{11}", child):
                        child = "https://www.youtube.com/watch?v=" + child
                    if not child.startswith(("http://", "https://")) or sites.detect(child)[0] != code:
                        continue
                    if child == target or entry.get("is_live") or entry.get("availability") == "private":
                        continue
                    found = True
                    results[child] = (child, code, label)
                    if len(results) > MAX_LINKS:
                        break
                if not found:
                    raise DownloadFailed("未找到可访问的公开作品")
            except Exception as exc:
                failures[url] = friendly_error(exc, url)
                results[url] = (url, code, label)
        if len(results) > MAX_LINKS:
            break
    truncated = len(links) > MAX_LINKS or len(results) > MAX_LINKS
    return list(results.values())[:MAX_LINKS], cached, failures, expanded, truncated


def iter_parse(text: str, cfg: dict):
    """逐条吐出解析结果：前端一拿到卡片就能画，不用等全部跑完。

    一次可以贴很多条（上限见 MAX_LINKS）。抖音那条链路是同一个浏览器串行跑的，
    所以这里在每条之前加一点随机停顿，别像机器一样连着怼平台。
    """
    links = sites.parse_links(text)
    if not links:
        yield {"type": "start", "total": 0, "truncated": False}
        yield {"type": "error", "index": 0, "done": 1, "total": 1,
               "error": {"url": "", "message": "没有识别到链接"}}
        return

    links, cached, failures, expanded, truncated = _expand(links, cfg)
    client = DouyinClient(cfg)
    total = len(links)
    yield {"type": "start", "total": total, "truncated": truncated, "expanded": expanded}

    def work(position: int) -> dict:
        url, code, label = links[position]
        if code == "douyin" and total > 1:
            time.sleep(random.uniform(0.3, 1.0))
        try:
            if url in failures:
                raise DownloadFailed(failures[url])
            if url in cached:
                item = _video_item(url, code, label, cached[url], None)
            else:
                item = _one(url, code, label, cfg, client)
        except Exception as exc:  # noqa: BLE001
            item = {"ok": False, "url": url, "platform": label,
                    "message": friendly_error(exc, url)}
        if item.get("ok"):
            key = history_key(code, item.get("id"))
            existing = store.saved_file(key) if cfg.get("skip_downloaded", True) else None
            item["downloaded"] = bool(existing)
            if existing:
                item.update(existing, history_key=key)
        item["index"] = position
        return item

    pool = ThreadPoolExecutor(max_workers=max(1, min(WORKERS, total)))
    futures = [pool.submit(work, i) for i in range(total)]
    done = 0
    try:
        for future in as_completed(futures):
            item = future.result()
            done += 1
            if item.get("ok"):
                # 解析成功就记一笔（同一条链接只更新时间），方便回头再解
                try:
                    store.remember_parse(item.get("url") or "", item.get("platform") or "",
                                         item.get("title") or "", item.get("author") or "")
                except Exception:  # noqa: BLE001  历史写失败不该影响解析
                    pass
                yield {"type": "item", "item": item, "done": done, "total": total}
            else:
                yield {"type": "error", "index": item["index"], "done": done, "total": total,
                       "error": {"url": item.get("url", ""),
                                 "platform": item.get("platform", ""),
                                 "message": item.get("message") or "解析失败"}}
    finally:
        # 前端关掉页面时别把线程池一直挂着
        pool.shutdown(wait=False, cancel_futures=True)


def parse_text(text: str, cfg: dict, on_progress=None) -> dict:
    """一次性拿全量结果（保留给不需要流式的地方）。"""
    result: dict = {"items": [], "errors": [], "truncated": False}
    for event in iter_parse(text, cfg):
        kind = event.get("type")
        if kind == "start":
            result["truncated"] = bool(event.get("truncated"))
            result["expanded"] = bool(event.get("expanded"))
        elif kind == "item":
            result["items"].append(event["item"])
        elif kind == "error":
            result["errors"].append(event["error"])
        if on_progress and kind in ("item", "error"):
            on_progress(event.get("done", 0), event.get("total", 0))
    return result


def _one(url: str, code: str, label: str, cfg: dict, client: DouyinClient) -> dict:
    if code in ("qishui", "douyin") or imagefetch.is_image_url(url):
        remote.resolve(url)
    if code == "qishui":
        track = qishui.fetch(url, cfg)
        token = parsed.put({"type": "qishui", "track": track, "code": code, "url": url,
                            "label": qishui.LABEL})
        return {
            "ok": True, "token": token, "url": url, "platform": qishui.LABEL,
            "kind": "audio", "title": track["title"], "author": track["author"],
            "date": track["date"], "cover": track["cover"] or "",
            "duration": track["duration"], "count": 1,
            "id": track["id"], "ext": "m4a", "code": code,
            # 卡片上点「试听」直接用这个地址，音源本身不校验 Referer
            "audio": track.get("audio_url") or "",
        }

    if code == "douyin":
        aweme = client.fetch(url)
        images = aweme.get("images") or []
        token = parsed.put({
            "type": "douyin",
            "url": url,
            "code": code,
            "aweme": aweme,
            "ua": client.ua,
            "cookies": client.cookie_header,
        })
        item = {
            "ok": True, "token": token, "url": url, "platform": "抖音",
            "kind": "images" if images else "video",
            "title": aweme["title"], "author": aweme["author"],
            "date": aweme.get("date") or "", "cover": aweme.get("cover") or "",
            # 抖音给的是毫秒，其它站点给秒；统一成秒，前端只认一种
            "duration": int(round((aweme.get("duration") or 0) / 1000)),
            "count": len(images) or 1, "id": aweme["id"],
        }
        item["playable"] = not images and bool(aweme.get("video_urls"))
        if len(images) > 1:
            item["thumbs"] = [i.get("url") for i in images]
        return item

    if imagefetch.is_image_url(url):
        token = parsed.put({"type": "image", "url": url, "code": code, "label": "图片"})
        ext = imagefetch.ext_for(url).lstrip(".")
        return {
            "ok": True, "token": token, "url": url, "platform": "图片",
            "kind": "image", "title": imagefetch.display_name(url), "author": "",
            "date": "", "cover": url, "duration": 0, "count": 1,
            "id": imagefetch.image_id(url), "ext": ext, "code": code,
        }

    page = None
    prepared = None
    if code == "xhs":
        try:
            page = imagefetch.probe_page(url)
            if not page:
                raise DownloadFailed("小红书笔记暂时无法访问，请检查分享链接")
        except DownloadFailed as reason:
            # 保留已有的登录态解析路径。登录页和错误页不允许回退到整页搜图。
            if not cfg.get("use_browser_cookies", False) or not ytdlp_engine.cookies_usable():
                raise
            try:
                info = ytdlp_engine.probe(url, cfg)
                if info.get("extractor") != "XiaoHongShu":
                    raise reason
            except Exception:
                raise reason from None
    else:
        try:
            info = ytdlp_engine.probe(url, cfg)
        except Exception as exc:
            if not cfg.get("download_images", True) or not imagefetch.no_video_error(str(exc)):
                raise
            page = imagefetch.probe_page(url)
            if not page:
                raise
    if page and page.get("video"):
        prepared = page["video"]
        info = {"title": page["title"], "author": page["author"], "date": page["date"],
                "id": page["id"], "cover": prepared["thumbnail"], "duration": prepared["duration"],
                "extractor": prepared["extractor_key"], "webpage_url": url}
    elif page:
        if not cfg.get("download_images", True):
            raise DownloadFailed("这是图文笔记，请在设置中开启下载图集")
        images = page["images"]
        previews = page.get("previews") or images
        token = parsed.put({"type": "gallery", "url": url, "page": page,
                            "code": code, "label": label})
        return {
            "ok": True, "token": token, "url": url, "platform": label,
            "kind": "images", "title": page["title"], "author": page.get("author", ""),
            "date": page.get("date", ""), "cover": previews[0], "duration": 0, "count": len(images),
            "thumbs": previews, "id": page.get("id") or imagefetch.image_id(url), "code": code,
        }
    return _video_item(url, code, label, info, prepared)


def _video_item(url, code, label, info, prepared):
    kind = info.get("kind", "video")
    if code == "generic" and info.get("extractor") == "Generic":
        label = "音频" if kind == "audio" else "视频"
    streams = ytdlp_engine.progressive(prepared or info)
    token = parsed.put({"type": "ytdlp", "url": url, "info": info,
                        "code": code, "label": label, "prepared": prepared})
    return {
        "ok": True, "token": token, "url": info.get("webpage_url") or url,
        "platform": label, "kind": kind, "audio": info.get("audio") or "", "ext": info.get("ext") or "",
        "title": info.get("title") or url, "author": info.get("author") or "",
        "date": info.get("date") or "", "cover": info.get("cover") or "",
        "duration": int(info.get("duration") or 0), "count": 1,
        "id": info.get("id") or "", "extractor": info.get("extractor") or "",
        "code": code, "playable": bool(streams),
        "split": bool(streams and streams[0].get("sound")),
        "subtitles": list(info.get("tracks", {})),
        "width": info.get("width"), "height": info.get("height"),
    }


def media_headers(payload: dict) -> dict:
    """抖音的 CDN 地址要求带同一套 UA / Referer / Cookie，解析时抓到的就存着。"""
    if payload.get("type") != "douyin":
        return {}
    headers = {
        "User-Agent": payload.get("ua") or "Mozilla/5.0",
        "Referer": "https://www.douyin.com/",
        "Origin": "https://www.douyin.com",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept-Encoding": "identity",
    }
    cookies = payload.get("cookies") or ""
    if cookies:
        headers["Cookie"] = cookies
    return headers
