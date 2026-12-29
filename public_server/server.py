"""Public control plane. Only JSON metadata crosses the browser API."""
import ipaddress
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import requests
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import accounts as store
from rules import target, validate_file, MAX_SIZE

PREVIEW = os.environ.get("LOCAL_PREVIEW") == "1"
ORIGIN = os.environ["ORIGIN"]
DOMAIN = urlsplit(ORIGIN).hostname
EDGE = os.getenv("EDGE_TOKEN", "")
SITE = os.getenv("TURNSTILE_SITE", "")
SECRET = os.getenv("TURNSTILE_SECRET", "")
WORKER = os.getenv("WORKER","http://worker:8080")
COOKIE = "preview_session" if PREVIEW else "__Host-vp"
STATIC = Path(__file__).parent / "static"
slots = threading.BoundedSemaphore(3)
bursts = OrderedDict()


def burst(ip):
    # 在写数据库之前丢弃突发高频请求，限制单进程计数器大小。
    t = time.monotonic()
    start, n = bursts.pop(ip, (t,0))
    if t - start >= 2:
        start, n = t, 0
    bursts[ip] = (start,n+1)
    if len(bursts)>8192:
        bursts.popitem(last=False)
    if n >= 40:
        raise HTTPException(429,"请求过快",headers={"Retry-After":"2"})


if PREVIEW:
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{2,5}", ORIGIN) or SITE or SECRET or len(EDGE)<32:
        raise RuntimeError("Invalid local preview setup")
elif (not re.fullmatch(r"https://[a-z0-9.-]+\.[a-z]{2,}", ORIGIN)
      or len(EDGE)<32 or len(SITE)<16 or len(SECRET)<20 or SITE.startswith(("1x000","2x000","3x000"))
      or SECRET.startswith(("1x000","2x000","3x000"))):
    raise RuntimeError("Configure HTTPS, edge key and real Turnstile credentials")
if not 1 <= store.LIMIT <= 1000 or not 1 <= MAX_SIZE <= 10*1024**3:
    raise RuntimeError("Invalid quota")


@asynccontextmanager
async def lifespan(app):
    store.init()
    yield


app = FastAPI(openapi_url=None, lifespan=lifespan, redirect_slashes=False)
app.mount("/static", StaticFiles(directory=STATIC))


@app.exception_handler(RequestValidationError)
async def invalid(req, exc):
    return JSONResponse({"detail":"参数无效，请检查输入"}, status_code=422)


@app.middleware("http")
async def guard(req: Request, call_next):
    try:
        headers = req.headers
        if headers.getlist("host") != [urlsplit(ORIGIN).netloc]:
            raise HTTPException(403)
        if not secrets.compare_digest(headers.get("x-edge-key","").encode(),EDGE.encode()):
            raise HTTPException(403)
        ip = str(ipaddress.ip_address(headers.get("x-client-ip","")))
        if PREVIEW and ip != "127.0.0.1":
            raise HTTPException(403)
        burst(ip)
        req.state.ip = ip
        if req.method not in ("GET","POST","HEAD"):
            raise HTTPException(405)
        if req.method == "POST":
            if (headers.getlist("origin") != [ORIGIN] or headers.get("sec-fetch-site","same-origin") != "same-origin"
                    or headers.get("content-type","").split(";")[0].lower() != "application/json"):
                raise HTTPException(403, "请从本站发起操作")
            length = headers.get("content-length","")
            if (not re.fullmatch(r"[0-9]{1,5}",length) or int(length)>16384 or "transfer-encoding" in headers):
                raise HTTPException(413, "请求内容过大")
        await run_in_threadpool(store.take, "ip:"+ip, 180, 60)
        response = await call_next(req)
    except HTTPException as e:
        response = JSONResponse({"detail":e.detail},status_code=e.status_code,headers=e.headers)
    except Exception:
        response = JSONResponse({"detail":"服务暂时不可用"},status_code=503)
    response.headers.update({
        "Cache-Control":"private, no-store",
        "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; "
            "script-src 'self' https://challenges.cloudflare.com; frame-src https://challenges.cloudflare.com; "
            "style-src 'self'; img-src 'self' data:; connect-src 'self' https:",
        "X-Frame-Options":"DENY", "X-Content-Type-Options":"nosniff", "Referrer-Policy":"no-referrer",
        "Permissions-Policy":"camera=(), microphone=(), geolocation=()",
        "Cross-Origin-Resource-Policy":"same-origin","X-Robots-Tag":"noindex, nofollow, noarchive"})
    if not PREVIEW:
        response.headers["Strict-Transport-Security"]="max-age=31536000"
    return response


def require(req, admin=False):
    row = store.user(req.cookies.get(COOKIE,""))
    if not row:
        raise HTTPException(401,"请先登录")
    if admin and not row["admin"]:
        raise HTTPException(403,"需要管理权限")
    return row


def challenge(req, token, action):
    if PREVIEW:
        return
    if not token:
        raise HTTPException(403, "请先完成人机验证")
    store.take("verify:"+token,1,330)
    try:
        res = requests.post("https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data={"secret":SECRET,"response":token,"remoteip":req.state.ip}, timeout=(3,6), allow_redirects=False)
        res.raise_for_status()
        verdict = res.json()
    except (requests.RequestException, ValueError):
        raise HTTPException(503, "验证服务暂时不可用") from None
    if (not isinstance(verdict,dict) or verdict.get("success") is not True
            or verdict.get("hostname") != DOMAIN or verdict.get("action") != action):
        store.record("challenge_failed")
        raise HTTPException(403,"人机验证未通过，请重试")


class Proof(BaseModel):
    proof: str = Field("",max_length=2048)


class Login(Proof):
    name: str = Field(max_length=32)
    password: str = Field(max_length=128)


class Source(Proof):
    url: str = Field(max_length=8192)


class Ban(BaseModel):
    uid: int = Field(gt=0,lt=2**63)
    banned: bool


@app.get("/")
def home():
    return FileResponse(STATIC/"index.html")


@app.get("/downloads/VideoParser.py")
def client_source():
    return FileResponse(STATIC.parent/"local_client.py", filename="VideoParser.py",
                        media_type="application/octet-stream")


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n",media_type="text/plain")


@app.get("/api/me")
def me(request: Request):
    return {"user":store.user(request.cookies.get(COOKIE,"")), "site":SITE, "preview":PREVIEW,
            "max":MAX_SIZE, "registration":os.getenv("REGISTRATION","open")=="open"}


@app.post("/api/auth/{action}")
def login(action: str, body: Login, request: Request, response: Response):
    if action not in ("login","register"):
        raise HTTPException(404)
    name = body.name.strip().lower()
    store.take("auth:"+request.state.ip,10,300)
    if action == "register":
        if os.getenv("REGISTRATION","open") != "open":
            raise HTTPException(403,"注册暂未开放")
        store.take("signup:"+request.state.ip,4,3600)
    store.take("account:"+name,12,300)
    challenge(request,body.proof,action)
    uid = store.credentials(name,body.password,create=action=="register")
    token = store.issue(uid)
    response.set_cookie(COOKIE,token,max_age=store.TTL,secure=not PREVIEW,httponly=True,samesite="strict",path="/")
    return store.user(token)


@app.post("/api/logout")
def logout(request:Request,response:Response):
    with store.db() as c:
        c.execute("DELETE FROM sessions WHERE token=?", (store.digest(request.cookies.get(COOKIE,"")),))
    response.delete_cookie(COOKIE,path="/",secure=not PREVIEW,httponly=True,samesite="strict")
    return {}


FAILURES = {
    "login":"来源站要求登录或人机验证。公网版不读取你的登录信息，请在来源站打开作品。",
    "xhs":"小红书没有返回目标笔记。请重新复制完整分享链接，或选择本机已保存的笔记网页。",
    "xhs_blocked":"小红书限制了本次访问。若能在原站查看并获准保存，请使用下方本地笔记选项。",
    "douyin":"抖音没有在公开页面提供可访问的视频，可能需要验证或登录。",
    "share":"未识别到单条作品，请使用完整的分享链接或视频页地址。",
    "permission":"来源站未允许公开下载这条作品。",
    "split":"来源站只提供了分段或音视频分离的资源，无法直接保存为完整文件。",
    "gallery":"这篇笔记没有单个可保存的文件，暂不支持多图笔记。",
    "render":"公开页面加载失败，请稍后重试。",
    "timeout":"来源站响应超时，请稍后重试。",
    "media_denied":"已识别作品，但来源站拒绝直连媒体文件。请使用来源站提供的保存功能。",
    "media_unverified":"已找到候选地址，但无法确认文件类型或大小。",
    "too_large":"文件超过本站允许的大小。",
    "unavailable":"没有找到可供浏览器直接保存的公开单文件。",
}


@app.post("/api/resolve")
def resolve(body: Source,request: Request):
    u = require(request)
    store.take("resolve:"+request.state.ip,16,60)
    store.take("uid:"+str(u["id"]),6,60)
    try:
        target(body.url)
    except ValueError:
        raise HTTPException(400,"请使用受支持站点的 HTTPS 作品链接，或已允许的媒体域名") from None
    challenge(request,body.proof,"resolve")
    if not slots.acquire(False):
        raise HTTPException(429,"解析繁忙，请稍后再试")
    try:
        store.charge(u["id"])
        reply = requests.post(WORKER+"/resolve",json={"url":body.url},timeout=(3,50),allow_redirects=False)
        if reply.status_code in (422,429):
            code = reply.json().get("detail")
            if not isinstance(code, str):
                code = "unavailable"
            if reply.status_code == 429 or code=="busy":
                raise HTTPException(429,"解析繁忙，请稍后重试")
            store.record("unavailable")
            raise HTTPException(422,FAILURES.get(code, FAILURES["unavailable"]))
        reply.raise_for_status()
        result = validate_file(reply.json())
        require(request)
        store.record("resolved")
        return result
    except (requests.RequestException,ValueError,TypeError,KeyError):
        store.record("unavailable")
        raise HTTPException(422,"没有可验证的直链。来源站可能需要登录、限制访问、超过大小上限或只提供分段媒体。") from None
    finally:
        slots.release()


@app.get("/api/admin")
def dashboard(request: Request,page: int=0):
    require(request,admin=True)
    return store.dashboard(max(0,min(100000,page)))


@app.post("/api/admin/ban")
def ban(body: Ban,request: Request):
    require(request,admin=True)
    store.block(body.uid,body.banned)
    return {}
