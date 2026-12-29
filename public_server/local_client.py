# /// script
# requires-python = ">=3.11"
# dependencies = ["yt-dlp==2026.12.12", "requests==2.34.2", "playwright==1.66.1"]
# ///
"""Optional local client. Run with uv run local_client.py and FFmpeg on PATH.
MIT License

Copyright (c) 2026 YxzRainy

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.parse import parse_qs, urljoin, urlsplit

import requests
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, js_to_json

LIMIT = 512 * 1024**2
BILI = {"www.bilibili.com", "m.bilibili.com", "bilibili.com"}
XHS = {"www.xiaohongshu.com", "xiaohongshu.com"}
YT = {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
SHORT = {"b23.tv", "www.b23.tv", "xhslink.com", "xhslink.cn"}
NOTE = r"/(?:explore|discovery/item|user/profile/[^/]+)/([a-f0-9]{24})/?"
ACCESS = "原站要求登录或验证。请前往原站确认访问权限，助手不会读取浏览器账号。"


class Stop(Exception):
    pass


def check(url, hosts):
    u = urlsplit(url)
    if (u.scheme != "https" or u.hostname not in hosts or u.netloc.lower() != u.hostname
            or len(url) > 8192 or re.search(r'[\s\\\x00-\x1f\x7f]', url)):
        raise Stop("仅支持这三个平台的 HTTPS 作品链接。")
    return u


def page(url, hosts, until=None):
    for _ in range(6):
        u = check(url, hosts)
        if until and u.hostname in until:
            return url, None
        headers = {"User-Agent": "VideoParser/1.0 (+https://github.com/YxzRainy/VideoParser)"}
        with requests.get(url, headers=headers, timeout=(5, 12), stream=True, allow_redirects=False) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers["Location"])
                continue
            if r.status_code in (401, 403, 412, 429):
                raise Stop(ACCESS)
            r.raise_for_status()
            data = bytearray()
            for block in r.iter_content(32768):
                data.extend(block)
                if len(data) > 4 * 1024**2:
                    raise Stop("页面过大，已停止。")
            return url, data.decode("utf-8", "replace")
    raise Stop("短链接跳转次数过多。")


def source(text):
    text = text.strip()
    if re.fullmatch(r"BV[A-Za-z0-9]{10}", text):
        text = "https://www.bilibili.com/video/" + text
    m = re.search(r"""https?://[^\s，。；、【】“”"'<>]+""", text)
    if not m:
        raise Stop("请粘贴完整链接或 BV 号。")
    url = m[0].rstrip(".,;!）")
    if url.startswith("http://") and urlsplit(url).hostname in SHORT | {"youtu.be"}:
        url = "https" + url[4:]
    u = check(url, BILI | YT | XHS | SHORT)
    if u.hostname in SHORT:
        dest = BILI if "b23" in u.hostname else XHS
        url, _ = page(url, SHORT | dest, until=dest)
        u = check(url, dest)
    if u.hostname in YT:
        vid = (parse_qs(u.query).get("v", [""])[0] if u.path == "/watch" else
               u.path.strip("/") if u.hostname == "youtu.be" else
               u.path.rstrip("/").split("/")[-1] if u.path.startswith(("/shorts/", "/embed/")) else "")
        if re.fullmatch(r"[\w-]{11}", vid, re.ASCII):
            return "youtube", "https://www.youtube.com/watch?v=" + vid, None
    if u.hostname in XHS and re.fullmatch(NOTE, u.path):
        return "xhs", url, None
    m = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[0-9]{1,18})/?", u.path)
    if u.hostname in BILI and m:
        part = parse_qs(u.query).get("p", ["1"])[0]
        if not re.fullmatch(r"[1-9][0-9]{0,4}", part):
            raise Stop("分 P 参数无效。")
        key = "bvid="+m[1] if m[1].startswith("BV") else "aid="+m[1][2:]
        _, raw = page("https://api.bilibili.com/x/web-interface/view?"+key, {"api.bilibili.com"})
        info = json.loads(raw).get("data") or {}
        rights = info.get("rights") or {}
        if (rights.get("download") != 1 or rights.get("pay") or info.get("redirect_url")
                or info.get("is_upower_exclusive") or info.get("is_upower_preview")
                or info.get("is_chargeable_season")):
            raise Stop("未能确认 B 站允许下载，或作品有访问限制。")
        parts = info.get("pages") or [info]
        if int(part) > len(parts):
            raise Stop("该分 P 不存在。")
        return "bili", "https://www.bilibili.com/video/"+m[1]+"/?p="+part, parts[int(part)-1].get("duration")
    raise Stop("请使用单条作品链接。")


def note_data(url, html):
    ident = re.fullmatch(NOTE, check(url, XHS).path)[1]
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>", html, re.S)
    notes = json.loads(js_to_json(m[1])).get("note", {}).get("noteDetailMap", {}) if m else {}
    note = notes.get(ident, {}).get("note") or {}
    if not note or note.get("noteId", ident) != ident:
        raise Stop("页面中没有对应笔记，请检查原站访问状态。")
    if note.get("allowDownload") in (False, 0) or note.get("disableDownload"):
        raise Stop("该笔记不允许下载。")
    media = (note.get("video") or {}).get("media") or {}
    if (media.get("video") or {}).get("drmType") not in (None, 0, "0"):
        raise Stop("不支持受保护的视频。")
    streams = media.get("stream") or {}
    links = []
    for codec in ("h264", "h265", "av1"):
        for row in streams.get(codec) or []:
            if row.get("drm") or row.get("has_drm"):
                continue
            for src in [row.get("masterUrl"), *(row.get("backupUrls") or [])]:
                if src and (urlsplit(src).hostname or "").endswith(".xhscdn.com"):
                    links.append(re.sub("^http://", "https://", src))
    if links:
        return list(dict.fromkeys(links))[:4], note.get("title") or ident
    raise Stop("笔记没有可直接下载的公开单文件视频。")


def browser_note(url):
    """Visitor explicitly opts into a temporary window. No existing profile is attached."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(channel="chrome", headless=False)
        except Exception:
            raise Stop("无法打开 Chrome，请安装 Chrome 或选择本机笔记网页。") from None
        try:
            tab = browser.new_page(accept_downloads=False)
            tab.goto("https://www.xiaohongshu.com/", wait_until="commit", timeout=20000)
            input("请在临时 Chrome 窗口确认能正常访问小红书。如需登录，仅在原站操作，完成后回车打开笔记。")
            tab.goto(url, wait_until="commit", timeout=20000)
            input("请确认浏览器已显示对应笔记且允许下载，回车读取。关闭窗口即可取消。")
            if tab.is_closed():
                raise Stop("窗口已关闭。")
            ident = re.fullmatch(NOTE, check(url, XHS).path)[1]
            match = re.fullmatch(NOTE, check(tab.url, XHS).path)
            if not match or match[1] != ident:
                raise Stop("小红书未打开对应的笔记，已停止。")
            html = tab.content()
            if len(html.encode()) > 8*1024**2:
                raise Stop("该网页过大。")
            return html
        finally:
            browser.close()


def xhs_video(url, path, html=None):
    if html is True:
        html = browser_note(url)
    if html is None:
        end, html = page(url, XHS)
        if urlsplit(end).path.rstrip("/") != urlsplit(url).path.rstrip("/"):
            raise Stop("小红书未返回目标笔记。可在浏览器正常打开后，用本地保存的笔记 HTML 重试。")
    links, title = note_data(url, html)
    for src in links:
        try:
            save_note_file(src, path)
            verify(path, None)
            return title
        except (Stop, requests.RequestException, ValueError, subprocess.SubprocessError):
            path.unlink(missing_ok=True)
    raise Stop("小红书未提供可直连的完整 MP4 文件，或文件超过 512 MiB。")


def save_note_file(src, path):
    host = urlsplit(src).hostname
    check(src, {host})
    with requests.get(src, stream=True, allow_redirects=False, timeout=(6, 15)) as r:
        if r.status_code != 200 or r.headers.get("Content-Type","").split(";")[0] != "video/mp4":
            raise Stop("小红书拒绝直连，或文件不是 MP4。")
        length = int(r.headers.get("Content-Length", 0))
        if not 0 < length <= LIMIT:
            raise Stop("无法验证视频大小或超过 512 MiB。")
        with path.open("xb") as out:
            for chunk in r.iter_content(65536):
                if out.tell()+len(chunk) > length:
                    raise Stop("文件大小发生了变化。")
                out.write(chunk)
            if out.tell() != length:
                raise Stop("文件不完整。")


class Log:
    message = ""

    def debug(self, _):
        pass

    warning = debug

    def error(self, msg):
        if any(x in msg.lower() for x in ("sign in", "login", "confirm", "private video")):
            self.message = ACCESS
        elif "403" in msg:
            self.message = "原站拒绝了媒体请求，请使用原站下载功能。"


def download_video(kind, url, path, duration):
    log = Log()
    suffixes = (".bilivideo.com", ".bilivideo.cn") if kind == "bili" else (".googlevideo.com",)
    sizes = {}

    def progress(event):
        sizes[event["filename"]] = event.get("downloaded_bytes") or 0
        if sum(sizes.values()) > LIMIT:
            raise Stop("文件超过 512 MiB。")

    options = dict(logger=log, quiet=True, cachedir=False, noplaylist=True, socket_timeout=12,
                   extractor_retries=0, retries=1, js_runtimes={}, remote_components=set(),
                   format="bv[protocol=https][vcodec^=avc][height<=1080]+ba[protocol=https][ext=m4a]/b[protocol=https][ext=mp4]",
                   merge_output_format="mp4", outtmpl=str(path.with_suffix(""))+".%(ext)s",
                   max_filesize=LIMIT, progress_hooks=[progress], fixup="never")
    try:
        with YoutubeDL(options) as dl:
            data = dl.extract_info(url, download=False)
            if (data.get("_type", "video") != "video" or data.get("is_live") or data.get("has_drm")
                    or data.get("availability") not in (None, "public", "unlisted")):
                raise Stop("仅支持单个公开的非直播、非加密视频。")
            jobs = data.get("requested_downloads") or [data]
            if len(jobs) != 1:
                raise Stop("无法确定唯一作品。")
            tracks = jobs[0].get("requested_formats") or [jobs[0]]
            for track in tracks:
                addr = track.get("url", "")
                host = urlsplit(addr).hostname or ""
                if (not host.endswith(suffixes) or track.get("protocol") != "https"
                        or track.get("has_drm") or track.get("fragments") or track.get("manifest_url")):
                    raise Stop("没有可直接读取的公开音视频轨。")
                check(addr, {host})
            if sum(f.get("filesize") or 0 for f in tracks) > LIMIT:
                raise Stop("文件超过 512 MiB。")
            if duration and (data.get("duration") or 0) + 2 < duration:
                raise Stop("仅取得试看内容。")
            # Reuse the exact selected formats without resolving the URL a second time.
            dl.process_info(dict(data, **jobs[0]))
            return data.get("title") or "Video"
    except DownloadError:
        raise Stop(log.message or "原站未提供可用文件，或暂时无法访问。") from None


def verify(path, duration):
    if not path.exists() or not 0 < path.stat().st_size <= LIMIT:
        raise Stop("未得到完整文件或文件超过 512 MiB。")
    result = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
                             "-f", "mov", "-show_entries", "stream=codec_type:format=duration",
                             "-of", "json", str(path)], timeout=25, capture_output=True, check=True)
    info = json.loads(result.stdout)
    kinds = {s["codec_type"] for s in info["streams"]}
    if "video" not in kinds or float(info["format"]["duration"]) + 2 < (duration or 0):
        raise Stop("缺少画面或视频不完整。")
    return "audio" in kinds


def save(text, directory, html=None):
    if not all(shutil.which(t) for t in ("ffmpeg", "ffprobe")):
        raise Stop("请先安装 FFmpeg（含 ffprobe）。")
    kind, url, duration = source(text)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / "video.mp4"
        title = xhs_video(url, path, html) if kind == "xhs" else download_video(kind, url, path, duration)
        sound = verify(path, duration)
        if kind != "xhs" and not sound:
            raise Stop("音轨缺失，未保留静音文件。")
        safe = re.sub(r'[\\/:*?"<>|\x00-\x1f\u202a-\u202e\u2066-\u2069]', "_", title)[:60].strip(". ")
        dest = directory / ("VP-" + (safe or "Video") + "-" + os.urandom(4).hex() + ".mp4")
        if dest.exists():
            raise Stop("目标文件已存在，请重试。")
        path.rename(dest)
        return dest


def main():
    print("VideoParser · 本机直存    仅保存自己的或获授权的作品。输入空行退出。")
    while True:
        raw = input("粘贴 B 站、小红书或 YouTube 单条链接或 BV 号 > ").strip()
        if not raw:
            return
        try:
            html = None
            if "xiaohongshu.com/" in raw or "xhslink." in raw:
                local = input("回车使用公开页面，输入 b 打开临时 Chrome，或输入本机笔记 HTML 路径 > ").strip()
                if local.lower() == "b":
                    html = True
                elif local:
                    p = Path(local.strip("'\"")).expanduser()
                    if not p.is_file() or p.suffix.lower() not in (".htm", ".html") or p.stat().st_size > 8*1024**2:
                        raise Stop("请选择小于 8 MiB 的 HTML 文件。")
                    html = p.read_text(encoding="utf-8", errors="replace")
            print("正在从原站解析并保存到本机…")
            print("已保存", save(raw, Path.home()/"Downloads"/"VideoParser", html))
        except Stop as exc:
            print(exc)
        except Exception:
            print("未能保存。请检查网络、原站访问权限、磁盘空间和 FFmpeg 安装。")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        pass
