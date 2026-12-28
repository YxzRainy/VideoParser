"""Shared policy for source pages, external requests and links returned to the browser."""
import os
import re
from urllib.parse import urlsplit

PLATFORMS = ("youtube.com", "youtu.be", "youtube-nocookie.com", "bilibili.com",
             "b23.tv", "douyin.com", "iesdouyin.com", "vimeo.com", "tiktok.com",
             "xiaohongshu.com", "xhslink.com", "xhslink.cn", "weibo.com", "weibo.cn",
             "twitter.com", "x.com", "instagram.com", "dailymotion.com", "dai.ly")
METADATA = PLATFORMS + ("youtubei.googleapis.com", "i.ytimg.com", "syndication.twimg.com",
                        "api.twitter.com", "player.vimeo.com")
CDNS = ("googlevideo.com", "bilivideo.com", "bilivideo.cn", "hdslb.com", "douyinvod.com",
        "douyinpic.com", "byteimg.com", "ixigua.com", "pstatp.com", "xhscdn.com",
        "twimg.com", "cdninstagram.com", "fbcdn.net", "sinaimg.cn", "weibocdn.com",
        "tiktokcdn.com", "tiktokv.com", "vimeocdn.com", "dmcdn.net", "akamaized.net",
        "interactive-examples.mdn.mozilla.net", "upload.wikimedia.org")
EXTRA = tuple(s.strip().lower() for s in os.environ.get("MEDIA_HOSTS", "").split(",") if s.strip())
MAX_SIZE = int(os.getenv("MAX_MIB", "512")) * 1048576
TYPES = {"video/mp4":"mp4", "video/webm":"webm", "video/quicktime":"mov",
         "audio/mpeg":"mp3", "audio/mp4":"m4a", "audio/webm":"webm", "audio/wav":"wav",
         "audio/ogg":"ogg", "audio/flac":"flac", "image/webp":"webp", "image/jpeg":"jpg",
         "image/png":"png", "image/gif":"gif", "image/avif":"avif"}


def target(url, page=False):
    if not isinstance(url, str) or not 1 <= len(url) <= 8192 or re.search(r'[\s\\\x00-\x1f\x7f]', url):
        raise ValueError("URL")
    u = urlsplit(url)
    host = u.hostname or ""
    if (u.scheme != "https" or u.netloc.lower() not in (host, host+":443")
            or not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host):
        raise ValueError("HTTPS")
    allowed = METADATA if page else METADATA + CDNS
    if not any(host == d or host.endswith("."+d) for d in allowed) and (page or host not in EXTRA):
        raise ValueError("domain")
    return host


def is_page(url):
    host = target(url)
    return any(host == d or host.endswith("."+d) for d in PLATFORMS)


def validate_file(item):
    target(item["url"])
    if item["mime"] not in TYPES or not 0 < item["size"] <= MAX_SIZE:
        raise ValueError("file")
    return {"url":item["url"], "size":item["size"], "mime":item["mime"],
            "ext":TYPES[item["mime"]], "title":str(item.get("title") or "作品")[:150]}
