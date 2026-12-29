"""Resolve public metadata in a disposable child. Rendering runs in a separate container."""
import base64
import io
import json
import os
import re
import subprocess
import sys
import threading
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

import requests
from fastapi import FastAPI, HTTPException
from rules import target, is_page, validate_file, TYPES

GATEWAY = os.environ.get("GATEWAY", "http://gateway:8080")
app = FastAPI(openapi_url=None)
slots = threading.BoundedSemaphore(3)


def gateway(url, method="HEAD", data=None, content_type=""):
    target(url, page=method != "HEAD")
    body = {"url":url, "method":method, "json":"json" in content_type,
            "data":base64.b64encode(data or b"").decode()}
    return requests.post(GATEWAY+"/fetch", json=body, timeout=14, allow_redirects=False)


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}

    def handle_starttag(self, tag, attrs):
        row = dict(attrs)
        if tag == "meta":
            key = row.get("property") or row.get("name")
            if key and row.get("content"):
                self.tags.setdefault(key.lower(), row["content"])
        if tag in ("video", "source") and row.get("src"):
            self.tags.setdefault("video", row["src"])


def extract(url):
    import yt_dlp
    from yt_dlp.networking.common import Request, Response
    from yt_dlp.networking.exceptions import HTTPError, TransportError

    class MetadataOnly(yt_dlp.YoutubeDL):
        calls = 0

        def urlopen(self, req):
            self.calls += 1
            if self.calls > 10:
                raise TransportError("limit")
            if isinstance(req, str):
                req = Request(req)
            try:
                if req.method not in ("GET", "POST"):
                    raise ValueError
                r = gateway(req.url, req.method, req.data, req.headers.get("Content-Type", ""))
                response = Response(io.BytesIO(r.content), r.headers["X-Final-URL"],
                                    {"Content-Type":r.headers["Content-Type"]}, r.status_code)
            except Exception:
                raise TransportError("metadata unavailable") from None
            if not r.ok:
                raise HTTPError(response)
            return response

    with MetadataOnly({"quiet":True, "no_warnings":True, "skip_download":True, "cachedir":False,
                       "noplaylist":True, "playlistend":1, "extractor_retries":0,
                       "js_runtimes":{}, "remote_components":set(), "socket_timeout":5}) as ydl:
        return ydl.extract_info(url, download=False, process=False)


def candidates(info):
    if (info.get("is_live") or info.get("has_drm") or info.get("_type", "video") != "video"
            or info.get("availability") not in (None, "public", "unlisted")):
        return []
    formats = info.get("formats") or [info]
    sound = any(f.get("vcodec") == "none" for f in formats)
    result = []
    for f in formats:
        if (not f.get("url") or f.get("has_drm") or f.get("fragments") or f.get("manifest_url")
                or f.get("protocol", "https") not in ("https", "http")
                or any(k.lower() in ("cookie","authorization") for k in (f.get("http_headers") or {}))):
            continue
        if f.get("vcodec") == "none" and any(g.get("vcodec") != "none" for g in formats):
            continue
        if f.get("acodec") == "none" and sound:
            continue
        result.append(f)
    result.sort(key=lambda f: (f.get("acodec") != "none", f.get("height") or 0), reverse=True)
    return [f["url"] for f in result[:4]]


class Unavailable(ValueError):
    pass


def douyin(url):
    u = urlsplit(url)
    if u.hostname == "v.douyin.com" or u.path.startswith("/share/"):
        page = gateway(url, "GET")
        u = urlsplit(page.headers.get("X-Final-URL",""))
    match = re.fullmatch(r"/(?:share/)?video/(\d{10,22})/?",u.path,re.ASCII)
    if u.hostname not in ("www.douyin.com","douyin.com","www.iesdouyin.com") or not match:
        raise Unavailable("share")
    result = requests.post("http://renderer:8080/video",json={"id":match[1]},
                           timeout=(2,36),allow_redirects=False)
    if result.status_code == 429:
        raise Unavailable("busy")
    if result.status_code != 200:
        raise Unavailable("render")
    data = result.json()
    if not data.get("links"):
        raise Unavailable("douyin")
    return data["title"], data["links"]


def bilibili(url):
    u = urlsplit(url)
    if u.hostname in ("b23.tv","www.b23.tv"):
        page = gateway(url,"GET")
        u = urlsplit(page.headers.get("X-Final-URL",""))
    match = re.fullmatch(r"/video/(BV[a-zA-Z0-9]{10}|av\d{1,18})/?",u.path)
    if u.hostname not in ("www.bilibili.com","m.bilibili.com","bilibili.com") or not match:
        raise Unavailable("share")
    ident = match[1]
    key = "bvid="+ident if ident.startswith("BV") else "aid="+ident[2:]
    view = gateway("https://api.bilibili.com/x/web-interface/view?"+key,"GET").json()
    info = view.get("data") or {}
    rights = info.get("rights") or {}
    if (view.get("code") != 0 or rights.get("download") != 1 or rights.get("pay")
            or info.get("redirect_url") or info.get("is_upower_exclusive") or info.get("is_upower_preview")
            or info.get("is_chargeable_season")):
        raise Unavailable("permission")
    part = parse_qs(u.query).get("p",["1"])[0]
    pages = info.get("pages") or [info]
    if not re.fullmatch("[0-9]{1,5}",part) or not 1 <= int(part) <= len(pages):
        raise Unavailable("share")
    item = pages[int(part)-1]
    cid = int(item["cid"])
    title = info["title"]
    if len(pages)>1:
        title += " · " + str(item.get("part") or part)
    # Ask for the public single-file rendition only; never pass a DASH track as a full video.
    endpoint = f"https://api.bilibili.com/x/player/playurl?{key}&cid={cid}&qn=64&fnval=1"
    res = gateway(endpoint,"GET").json()
    data = res.get("data") or {}
    if (res.get("code") != 0 or data.get("is_preview") or data.get("has_drm")
            or data.get("drm") or data.get("drm_tech_type")):
        raise Unavailable("permission")
    duration = item.get("duration") or info.get("duration")
    if duration and data.get("timelength") and data["timelength"]/1000 + 2 < duration:
        raise Unavailable("permission")
    parts = data.get("durl") or []
    if len(parts) != 1 or data.get("format") != "mp4":
        raise Unavailable("split")
    return title, [parts[0]["url"], *(parts[0].get("backup_url") or [])[:3]]


def xhs(url):
    page = gateway(url, "GET")
    if page.status_code in (401,403):
        raise Unavailable("login")
    u = urlsplit(page.headers.get("X-Final-URL",""))
    if u.path.startswith(("/login","/website-login")):
        raise Unavailable("login")
    if u.path.startswith("/404"):
        if parse_qs(u.query).get("error_code", [""])[0] in ("300031", "300011"):
            raise Unavailable("xhs_blocked")
        raise Unavailable("xhs")
    match = re.fullmatch(r"/(?:explore|discovery/item|user/profile/[^/]+)/([0-9a-f]{24})/?",u.path)
    if u.hostname not in ("www.xiaohongshu.com","xiaohongshu.com") or not match:
        raise Unavailable("share")
    text = page.content.decode("utf-8","replace")
    state = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>",text,re.S)
    if not state:
        raise Unavailable("xhs")
    from yt_dlp.utils import js_to_json
    note_id = match[1]
    notes = json.loads(js_to_json(state[1])).get("note",{}).get("noteDetailMap",{})
    note = notes.get(note_id,{}).get("note") or {}
    if note.get("allowDownload") in (False, 0) or note.get("disableDownload"):
        raise Unavailable("permission")
    if note.get("noteId",note_id)!=note_id or not note:
        raise Unavailable("xhs")
    title = note.get("title") or note.get("desc") or "小红书笔记"
    if note.get("video") or note.get("type")=="video":
        media = (note.get("video") or {}).get("media") or {}
        if (media.get("video") or {}).get("drmType") not in (None, 0, "0"):
            raise Unavailable("permission")
        streams = media.get("stream") or {}
        links = [link for codec in ("h264","h265","av1") for item in streams.get(codec,[])
                 if not item.get("drm") and not item.get("has_drm")
                 for link in [item.get("masterUrl"),*(item.get("backupUrls") or [])] if link]
    else:
        images = note.get("imageList") or []
        if len(images)!=1:
            raise Unavailable("gallery")
        links = [images[0].get("urlDefault") or images[0].get("urlPre")]
    return title, ["https://"+s[7:] if s.startswith("http://") else s
                   for s in links if s and (urlsplit(s).hostname or "").endswith(".xhscdn.com")]


def metadata(url):
    host = target(url)
    if host in ("v.douyin.com","douyin.com","www.douyin.com","www.iesdouyin.com"):
        return douyin(url)
    if host in ("b23.tv","www.b23.tv","bilibili.com","www.bilibili.com","m.bilibili.com"):
        return bilibili(url)
    if host in ("xhslink.com","xhslink.cn","xiaohongshu.com","www.xiaohongshu.com"):
        return xhs(url)
    try:
        info = extract(url)
    except Exception as exc:
        msg = str(exc).lower()
        if any(s in msg for s in ("sign in","login required","private video","members-only","not a bot")):
            raise Unavailable("login") from None
        info = None
    if info:
        links = candidates(info)
        if not links:
            if info.get("has_drm") or info.get("availability") in ("private","premium_only","subscriber_only"):
                raise Unavailable("permission")
            raise Unavailable("split" if info.get("formats") else "unavailable")
        return info.get("title") or "原文件", links
    page = gateway(url, "GET")
    page.raise_for_status()
    tags = Tags()
    tags.feed(page.content.decode("utf-8", "replace"))
    title = tags.tags.get("og:title") or "原文件"
    links = [urljoin(page.headers["X-Final-URL"], tags.tags[k])
             for k in ("og:video:secure_url", "og:video:url", "og:video", "video", "og:audio")
             if k in tags.tags]
    return title,links


def resolve(url):
    title = unquote(urlsplit(url).path.split("/")[-1]) or "原文件"
    links = [url]
    ext = urlsplit(url).path.lower().rsplit(".",1)[-1]
    if is_page(url) and ext not in {*TYPES.values(),"jpeg"}:
        title, links = metadata(url)
    reason = "unavailable"
    for link in list(dict.fromkeys(links))[:4]:
        try:
            head = gateway(link)
            if head.status_code == 422:
                code = head.json().get("detail")
                if code in ("too_large","media_denied","media_unverified"):
                    reason = code
                continue
            head.raise_for_status()
            return validate_file({**head.json(), "title":title})
        except (KeyError, ValueError, requests.RequestException):
            continue
    raise Unavailable(reason)


@app.post("/resolve")
def run(spec: dict):
    if not slots.acquire(False):
        raise HTTPException(429)
    try:
        proc = subprocess.run([sys.executable, "-B", __file__], input=json.dumps(spec).encode(),
                              timeout=46, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if proc.returncode:
            raise ValueError
        result = json.loads(proc.stdout)
        if "failure" in result:
            raise HTTPException(422,result["failure"])
        return validate_file(result)
    except HTTPException:
        raise
    except subprocess.TimeoutExpired:
        raise HTTPException(422,"timeout") from None
    except Exception:
        raise HTTPException(422,"unavailable") from None
    finally:
        slots.release()


if __name__ == "__main__":
    try:
        result = resolve(json.load(sys.stdin)["url"])
    except Unavailable as exc:
        result = {"failure":str(exc)}
    print(json.dumps(result))
