# -*- coding: utf-8 -*-
"""图片 / 动图下载。

覆盖三种情况：
1. 链接本身就是图片（jpg / png / gif / webp / avif …）—— 直接落盘；
2. 链接是图文页面 —— 从 og:image、JSON-LD、图床正则里把图片捞出来；
3. 抖音图文里的动图（live photo）—— 由 downloader 存成 mp4，不走这里。

gif / webp / apng 这些动图保持原扩展名，不做转码，动效不会丢。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests

from . import naming, sites, store, xhs, remote
from .downloader import stopped, Cancelled, DownloadFailed, download_file, safe_name, build_stem

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".apng", ".heic"}
CTYPE_EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
    "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif",
    "image/apng": ".apng", "image/bmp": ".bmp", "image/heic": ".heic",
}
META_KEYS = {"og:image", "og:image:url", "og:image:secure_url",
             "twitter:image", "twitter:image:src"}
# 页面里的头像、logo、埋点像素之类，捞进来只会脏文件夹
BAD_WORDS = ("avatar", "logo", "icon", "emoji", "sprite", "favicon",
             "pixel", "placeholder", "qrcode", "loading", "spinner")
MAX_IMAGES = 40
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

META_RE = re.compile(r"<meta\b[^>]*>", re.I)
ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
LDJSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
# 小红书图床：sns-webpic-qc.xhscdn.com/...（头像在 sns-avatar-*，已被 BAD_WORDS 挡掉）
XHS_RE = re.compile(r"https://sns-webpic[^\"'\\\s<>]+", re.I)


def _image_suffix(url: str) -> str:
    parts = urlparse(url)
    ext = Path(parts.path).suffix.lower()
    if ext not in IMAGE_EXTS and parts.hostname in {"pbs.twimg.com", "images.unsplash.com"}:
        params = parse_qs(parts.query)
        ext = "." + (params.get("format") or params.get("fm") or [""])[0].lower()
    return ext if ext in IMAGE_EXTS else ""


def is_image_url(url: str) -> bool:
    return bool(_image_suffix(url))


def display_name(url: str) -> str:
    # 仅解码最后一段给用户看。请求和去重仍用原链接，保留签名中的 %2F 等。
    return safe_name(unquote(urlparse(url).path.rsplit("/", 1)[-1]), 100) or "图片"


def ext_for(url: str, ctype: str = "") -> str:
    ext = _image_suffix(url)
    if ext:
        return ".jpg" if ext == ".jpeg" else ext
    low = (ctype or "").lower()
    for key, value in CTYPE_EXT.items():
        if key in low:
            return value
    return ".jpg"


def image_id(url: str) -> str:
    """同一条链接重复抓时得到同一个 ID，方便去重。"""
    return "img:" + hashlib.md5(url.encode("utf-8")).hexdigest()[:16]


def looks_like_media(path: Path) -> bool:
    """粗判下载到的确实是图片（而不是登录页 / 验证页）。"""
    try:
        with path.open("rb") as stream:
            head = stream.read(16)
    except Exception:
        return False
    return bool(image_format(head))


def image_format(head: bytes) -> str:
    """封面地址可能没有后缀，按实际图片字节确定保存格式。"""
    for prefix, ext in ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"),
                        (b"GIF8", ".gif"), (b"BM", ".bmp")):
        if head.startswith(prefix):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:8] == b"ftyp":
        if head[8:12] in (b"avif", b"avis"):
            return ".avif"
        if head[8:12] in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return ".heic"
    return ""


# ------------------------------------------------------------------ 页面解析
def _meta_images(html: str) -> list[str]:
    found: list[str] = []
    for tag in META_RE.findall(html):
        attrs: dict[str, str] = {}
        for match in ATTR_RE.finditer(tag):
            key = (match.group(1) or "").lower()
            value = match.group(2) if match.group(2) is not None else match.group(3)
            attrs[key] = value or ""
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        content = attrs.get("content") or ""
        if key in META_KEYS and content:
            found.append(content)
    return found


def _ldjson_images(html: str) -> list[str]:
    found: list[str] = []
    for raw in LDJSON_RE.findall(html):
        try:
            data = json.loads(raw.strip())
        except Exception:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                for key, value in node.items():
                    if key.lower() in ("image", "thumbnailurl", "contenturl"):
                        if isinstance(value, str):
                            found.append(value)
                        elif isinstance(value, list):
                            found.extend(v for v in value if isinstance(v, str))
                        elif isinstance(value, dict) and isinstance(value.get("url"), str):
                            found.append(value["url"])
                    elif isinstance(value, (dict, list)):
                        stack.append(value)
            elif isinstance(node, list):
                stack.extend(node)
    return found


def _clean_image_urls(urls: list[str], base: str, page: str) -> list[str]:
    page_host = (urlparse(page).hostname or "").lower()
    out: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        url = (raw or "").strip()
        if not url or url.startswith("data:"):
            continue
        url = urljoin(base, url)
        low = url.lower()
        if not low.startswith(("http://", "https://")):
            continue
        if any(word in low for word in BAD_WORDS):
            continue
        if url in seen or url == page:
            continue
        seen.add(url)
        out.append(url)
    # 同一张图常有 ?x-oss-process=... 之类变体，按去参数后的地址再去一次重
    deduped: list[str] = []
    keys: set[str] = set()
    for url in out:
        key = url.split("?")[0].split("#")[0]
        if key in keys:
            continue
        keys.add(key)
        deduped.append(url)
    return deduped[:MAX_IMAGES]


def _page_title(html: str) -> str:
    match = TITLE_RE.search(html)
    if not match:
        return ""
    text = re.sub(r"\s+", " ", match.group(1)).strip()
    return text[:80]


def extract_images(html: str, base_url: str, page_url: str) -> list[str]:
    """从 HTML 里找出这篇内容包含的图片地址（保序、去重）。"""
    if not html:
        return []
    candidates = _meta_images(html) + _ldjson_images(html) + XHS_RE.findall(html)
    return _clean_image_urls(candidates, base_url, page_url)


def no_video_error(message: str) -> bool:
    """yt-dlp 的报错是否说明「这链接里根本没有视频」。"""
    text = (message or "").lower()
    keys = (
        "no video", "there's no video", "no media", "no formats",
        "unsupported url", "only images", "no video formats",
        "没有视频", "not a video",
    )
    return any(key in text for key in keys)


# ------------------------------------------------------------------ 落盘
def _headers_for(url: str, headers: dict | None) -> dict:
    base = {"User-Agent": UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
    if headers:
        base.update(headers)
    host = urlparse(url).hostname or ""
    if "xhscdn" in host:
        base.setdefault("Referer", "https://www.xiaohongshu.com/")
    elif "twimg" in host:
        base.setdefault("Referer", "https://x.com/")
    return base


def _save_one(url: str, dest: Path, headers: dict | None,
              on_progress=None, cancel=None) -> int:
    download_file(url, dest, _headers_for(url, headers), on_progress, cancel)
    if not looks_like_media(dest):
        try:
            dest.unlink()
        except Exception:
            pass
        raise DownloadFailed("下载到的不是图片（可能被要求登录）")
    return dest.stat().st_size


def save_direct(url: str, root: Path, author: str = "", title: str = "",
                headers: dict | None = None, on_progress=None,
                cancel=None, cfg=None, key="") -> dict | None:
    """链接本身就是图片时直接存下来；不是图片返回 None（交给别的链路）。"""
    name = Path(display_name(url)).stem
    label = safe_name(title or name, 60)
    # 文件名统一「日期_标题前五字」，跟视频、图集一个规矩
    stem = build_stem({"date": time.strftime("%Y-%m-%d"), "title": label, "author": author,
                       "id": image_id(url)}, cfg or {})
    root.mkdir(parents=True, exist_ok=True)

    def _cb(done: int, total: int) -> None:
        if on_progress and total:
            on_progress(int(done * 100 / total), done, total)

    ext = ext_for(url)
    previous = store.find_path(key or image_id(url))
    with naming.reserve(root, stem, ext, keep=previous) as dest:
        if dest.exists() and dest.stat().st_size > 0:
            size = dest.stat().st_size
        else:
            try:
                size = _save_one(url, dest, headers, _cb, cancel)
                # 有些图床会把 .gif 重定向到 PNG，保留原字节并修正文件后缀。
                with dest.open("rb") as stream:
                    actual = image_format(stream.read(16))
                if actual and actual != ext and (ext, actual) != (".apng", ".png"):
                    with naming.reserve(root, stem, actual, keep=previous) as corrected:
                        dest = dest.replace(corrected)
            except Cancelled:
                raise
            except Exception:
                return None
        return {
            "path": str(dest), "size": size, "count": 1,
            # author 只用来决定落盘文件夹，界面上平台已经单独显示了，这里就不再重复
            "title": label, "author": "", "id": image_id(url),
        }


def save_from_page(url: str, root: Path, author: str = "", headers: dict | None = None,
                   on_progress=None, cancel=None) -> dict | None:
    """旧下载入口也使用相同的解析结果。"""
    page = probe_page(url, headers)
    if not page or page.get("video"):
        return None
    return save_page(page, root, author, headers, on_progress, cancel)


def probe_page(url: str, headers: dict | None = None) -> dict | None:
    """仅取公开网页中的图片清单，不在预览阶段写文件。"""
    request_headers = _headers_for(url, headers)
    request_headers.setdefault("Accept-Language", "zh-CN,zh;q=0.9")
    request_headers["Accept"] = "text/html,application/xhtml+xml,image/*;q=0.8,*/*;q=0.5"
    try:
        with remote.get(url, headers=request_headers, timeout=(10, 30)) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if resp.status_code != 200:
                return None
            if ctype.startswith("image/"):
                return {"url": url, "images": [resp.url], "title": Path(urlparse(url).path).stem or "图片",
                        "ext": ext_for(resp.url, ctype)}
            if "html" not in ctype and "xml" not in ctype:
                return None
            body = bytearray()
            for chunk in resp.iter_content(65536):
                body.extend(chunk)
                if len(body) > 8 * 1024 * 1024:
                    return None
    except requests.RequestException:
        return None
    encoding = resp.encoding or "utf-8"
    if encoding.lower() in ("iso-8859-1", "latin-1"):
        encoding = "utf-8"
    try:
        html = body.decode(encoding, "replace")
    except (LookupError, UnicodeError):
        html = body.decode("utf-8", "replace")
    if sites.detect(url)[0] == "xhs" or sites.detect(resp.url)[0] == "xhs":
        return xhs.extract_note(url, resp.url, html)
    images = extract_images(html, resp.url, url)
    if not images:
        return None

    title = _page_title(html) or Path(urlparse(url).path).stem or "图片"
    title = safe_name(title, 60)
    return {"url": url, "title": title, "images": images, "ext": ext_for(images[0])}


def save_page(page, root, author="", headers=None, on_progress=None, cancel=None, cfg=None, key=""):
    title, url, images = page["title"], page["url"], page["images"]
    media_id = page.get("id") or image_id(url)
    stem = build_stem({"date": page.get("date") or time.strftime("%Y-%m-%d"), "title": title,
                       "author": page.get("author") or author, "id": media_id}, cfg or {})
    prev = store.find_path(key or media_id)
    suffix = "" if len(images) > 1 else page["ext"]
    with naming.reserve(root, stem, suffix, keep=prev) as dest:
        return _save_images(page, dest, headers, on_progress, cancel)


def _save_images(page, target, headers, on_progress, cancel):
    title, url, images = page["title"], page["url"], page["images"]
    multi = len(images) > 1
    folder = target if multi else target.parent
    folder.mkdir(parents=True, exist_ok=True)
    total = len(images)
    saved = 0
    size = 0
    first_path: Path | None = None
    for index, image_url in enumerate(images, start=1):
        if stopped(cancel):
            raise Cancelled("已取消")
        number = page["numbers"][index-1] if "numbers" in page else index
        filename = f"{number:02d}{ext_for(image_url)}" if multi else target.name
        dest = folder / filename
        if dest.exists() and dest.stat().st_size > 0:
            saved += 1
            size += dest.stat().st_size
        else:
            try:
                size += _save_one(image_url, dest, headers, None, cancel)
                saved += 1
            except Cancelled:
                raise
            except Exception:
                continue
        if first_path is None:
            first_path = dest
        if on_progress:
            on_progress(int(index * 100 / total), index, total)

    if not saved:
        if multi:
            try:
                folder.rmdir()
            except Exception:
                pass
        return None
    if saved != total:
        raise DownloadFailed(f"图集只保存了 {saved}/{total} 张，请重试")
    return {
        "path": str(folder if multi else (first_path or folder)), "size": size, "count": saved,
        "title": title, "author": page.get("author", ""), "id": page.get("id") or image_id(url),
    }
