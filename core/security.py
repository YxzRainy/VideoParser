"""单用户本机服务的请求边界。所有计数按进程共享，不信任转发头。"""
from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.datastructures import MutableHeaders

ACCESS_KEY = secrets.token_urlsafe(32)
MEDIA_KEY = secrets.token_urlsafe(32)
MAX_BODY = 3 * 1024 * 1024  # 文本文件经 JSON 转义后可能大于原文件
PUBLIC = {"/", "/api/health", "/favicon.ico", "/robots.txt"}
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
        "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
}


def budget(path, method):
    if path in {"/api/parse", "/api/parse/stream", "/api/jobs/links",
                "/api/download", "/api/jobs/collect"} or path.endswith("/retry"):
        return "work", 30
    if path in {"/api/open", "/api/pick-folder", "/api/login", "/api/login/check"}:
        return "desktop", 15
    if method not in ("GET", "HEAD"):
        return "write", 90
    if is_media(path):
        return "media", 900
    return "read", 360


def is_media(path):
    return path in {"/api/thumb", "/api/audio", "/api/history/thumb"} or path.startswith("/api/video/")


class LocalOnly:
    def __init__(self, app):
        self.app = app
        self.hits = defaultdict(deque)
        self.parsing = 0

    def allowed(self, group, limit):
        now = time.monotonic()
        window = self.hits[group]
        while window and window[0] <= now - 60:
            window.popleft()
        if len(window) >= limit:
            return False
        window.append(now)
        return True

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        req = Request(scope)
        path = scope["path"].rstrip("/") or "/"
        port = scope["server"][1]
        host = f"127.0.0.1:{port}" if port != 80 else "127.0.0.1"

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.update(HEADERS)
                headers["Cache-Control"] = ("no-cache, must-revalidate" if path.startswith("/static/")
                                            else "private, no-store")
            await send(message)

        async def reject(code, detail):
            headers = {"Retry-After": "60"} if code == 429 else {}
            await JSONResponse({"detail": detail}, code, headers=headers)(scope, receive, secure_send)

        if (not req.client or req.client.host != "127.0.0.1"
                or req.headers.getlist("host") != [host]
                or any(v != "http://" + host for v in req.headers.getlist("origin"))
                or any(v not in ("same-origin", "none") for v in req.headers.getlist("sec-fetch-site"))
                or any(k == "forwarded" or k.startswith("x-forwarded-") for k in req.headers)):
            return await reject(403, "仅允许本机页面访问")

        public = path in PUBLIC or path.startswith("/static/")
        if not public:
            # 原生 img、audio、video 无法携带自定义请求头。该 Cookie 仅授权读取媒体。
            if req.method == "GET" and is_media(path):
                supplied = req.cookies.get(f"vp_media_{port}", "")
                expected = MEDIA_KEY
            else:
                supplied = req.headers.get("x-videoparser-key", "")
                expected = ACCESS_KEY
            if not secrets.compare_digest(supplied.encode(), expected.encode()):
                return await reject(401, "请重新从本机启动器打开下载器")
            if not self.allowed(*budget(path, req.method)):
                return await reject(429, "操作过于频繁，请稍后再试")
        elif not self.allowed("public", 360):
            return await reject(429, "资源请求过于频繁")

        if req.method not in ("GET", "HEAD", "DELETE"):
            if req.method != "POST" or req.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return await reject(415, "仅接受 JSON 请求")
            # 同时限制分块上传。读取完毕后继续传递断开事件，保证流式解析能取消。
            size = req.headers.get("content-length", "0")
            if not size.isdecimal() or len(size) > 10 or int(size) > MAX_BODY:
                return await reject(413, "请求内容过大")
            data = bytearray()
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return
                data.extend(msg["body"])
                if len(data) > MAX_BODY:
                    return await reject(413, "请求内容过大")
                if not msg.get("more_body"):
                    break
            original = receive

            async def replay():
                nonlocal data
                if data is None:
                    return await original()
                body, data = bytes(data), None
                return {"type": "http.request", "body": body, "more_body": False}

            receive = replay

        parsing = path in ("/api/parse", "/api/parse/stream")
        if parsing and self.parsing >= 2:
            return await reject(429, "已有两批链接正在解析")
        self.parsing += int(parsing)
        try:
            await self.app(scope, receive, secure_send)
        finally:
            self.parsing -= int(parsing)
