"""Resolve public metadata in a disposable child. No browser, account cookies or downloads."""
import base64
import io
import json
import os
import subprocess
import sys
import threading
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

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


def resolve(url):
    title = unquote(urlsplit(url).path.split("/")[-1]) or "原文件"
    links = [url]
    ext = urlsplit(url).path.lower().rsplit(".",1)[-1]
    if is_page(url) and ext not in {*TYPES.values(),"jpeg"}:
        try:
            info = extract(url)
        except Exception:
            info = None
        if info:
            links = candidates(info)
            title = info.get("title") or title
        else:
            page = gateway(url, "GET")
            page.raise_for_status()
            tags = Tags()
            tags.feed(page.content.decode("utf-8", "replace"))
            title = tags.tags.get("og:title") or title
            links = [urljoin(page.headers["X-Final-URL"], tags.tags[k])
                     for k in ("og:video:secure_url", "og:video:url", "og:video", "video", "og:audio")
                     if k in tags.tags]
    for link in dict.fromkeys(links):
        try:
            head = gateway(link)
            head.raise_for_status()
            return validate_file({**head.json(), "title":title})
        except (KeyError, ValueError, requests.RequestException):
            continue
    raise ValueError("no file")


@app.post("/resolve")
def run(spec: dict):
    if not slots.acquire(False):
        raise HTTPException(429)
    try:
        proc = subprocess.run([sys.executable, "-B", __file__], input=json.dumps(spec).encode(),
                              timeout=30, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if proc.returncode:
            raise ValueError
        return validate_file(json.loads(proc.stdout))
    except Exception:
        raise HTTPException(422, "No direct file") from None
    finally:
        slots.release()


if __name__ == "__main__":
    print(json.dumps(resolve(json.load(sys.stdin)["url"])))
