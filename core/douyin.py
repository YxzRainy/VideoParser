# -*- coding: utf-8 -*-
"""抖音抓取：链接解析 / 单条详情 / 喜欢与收藏列表。

说明：抖音 Web 接口带 a_bogus 签名，纯 requests 调用极易被拒。
这里用「真实浏览器 + 拦截接口响应」的方式取数据，签名由浏览器自己完成，
稳定性远高于自行伪造签名。
"""
from __future__ import annotations

import json
import random
import re
import time
from datetime import datetime
from pathlib import Path

import requests

from . import browser as browser_mod
from .config import DATA_DIR, ensure_dirs

DOUYIN = "https://www.douyin.com"
STATE_PATH = DATA_DIR / "login.json"

ID_RE = re.compile(r"/(?:video|note|slides|share/(?:video|note))/(\d{6,})")

TABS = {
    "like": ["https://www.douyin.com/user/self?showTab=like"],
    "favorite": [
        "https://www.douyin.com/user/self?showTab=favorite_collection",
        "https://www.douyin.com/user/self?showTab=collection",
    ],
}

LIST_HINTS = {
    "like": ("aweme/favorite",),
    "favorite": ("listcollection", "collection"),
}
DETAIL_HINTS = ("aweme/detail",)
# 连续碰到这么多条「已经下载过」的作品时，认为已经翻到上次的进度，
# 后面的都是更旧的旧内容，提前收手（列表按时间倒序）。
INCREMENTAL_RUN = 12

# ---------------------------------------------------------------- 页面内取详情
# 抖音的 a_bogus 是页面里的安全 SDK 给 XHR / fetch 打上的签名。与其自己伪签，
# 不如让页面替我们发这个请求：图文的详情页根本不会自己调 detail 接口（正文走
# SSR 渲染），所以「等接口出现」这种办法对图文永远是空等。在页面上下文里主动
# 请求一次，签名由 SDK 补齐，图文和视频就都通了。
DETAIL_JS = """
async (aid) => {
  const q = new URLSearchParams({
    aweme_id: aid, device_platform: 'webapp', aid: '6383',
    channel: 'channel_pc_web', pc_client_type: '1',
    version_code: '170400', version_name: '17.4.0',
    cookie_enabled: 'true', platform: 'PC'
  });
  try {
    const r = await fetch('/aweme/v1/web/aweme/detail/?' + q.toString(),
                          {credentials: 'include'});
    return r.ok ? await r.text() : '';
  } catch (e) { return ''; }
}
"""

# 最后兜底：直接从渲染好的页面里捞图文图片。
# 只在 detail 接口失效时用，拿不到发布时间等元数据。
DOM_JS = """
() => {
  const urls = [];
  const seen = new Set();
  document.querySelectorAll('img').forEach(el => {
    const src = el.currentSrc || el.src || '';
    if (!src || src.indexOf('douyinpic') < 0) return;
    if (src.indexOf('aweme_image') < 0) return;      // 只要作品图，别把头像/推荐位带进来
    const key = src.split('~')[0];
    if (seen.has(key)) return;
    seen.add(key);
    urls.push(src);
  });
  let author = '';
  document.querySelectorAll("script[type='application/ld+json']").forEach(el => {
    try {
      const data = JSON.parse(el.textContent);
      const list = data.itemListElement || [];
      // 面包屑：1=抖音 2=作者 3=作品类型
      if (list.length >= 3 && list[1] && list[1].name) author = list[1].name;
    } catch (e) {}
  });
  return {
    title: (document.title || '').replace(/\\s*-\\s*抖音\\s*$/, ''),
    author: author,
    images: urls,
  };
}
"""


def _trailing_known(order: list[str], known: set[str], window: int) -> int:
    """从列表末尾往前数，连续命中 known 的条数。"""
    count = 0
    for offset in range(1, window + 1):
        if len(order) - offset < 0:
            break
        if order[-offset] in known:
            count += 1
        else:
            break
    return count



class LoginRequired(RuntimeError):
    pass


class ParseError(RuntimeError):
    """解析失败。needs_visible=True 表示大概是验证码/登录墙挡住了，
    换成可见窗口再试一次有机会过。"""

    def __init__(self, message: str, needs_visible: bool = False):
        super().__init__(message)
        self.needs_visible = needs_visible


# ---------------------------------------------------------------- 链接解析
def extract_id(url: str) -> str | None:
    match = ID_RE.search(url)
    return match.group(1) if match else None


def resolve_id(url: str) -> tuple[str, str]:
    """短链/分享页 → (aweme_id, 规范化页面地址)。

    图集（/note/）必须保留 note 路径，换成 /video/ 会打不开。
    """
    direct = extract_id(url)
    if direct:
        kind = "note" if "/note/" in url else "video"
        return direct, f"{DOUYIN}/{kind}/{direct}"
    headers = {"User-Agent": browser_mod.USER_AGENT}
    try:
        resp = requests.get(url, headers=headers, allow_redirects=True, timeout=15)
        final = resp.url
    except Exception as exc:
        raise ParseError(f"短链解析失败：{exc}") from exc
    found = extract_id(final)
    if not found:
        raise ParseError(f"没能从链接里找到作品 ID：{final}")
    kind = "note" if "/note/" in final else "video"
    return found, f"{DOUYIN}/{kind}/{found}"


# ---------------------------------------------------------------- 数据规整
def _https(url: str) -> str:
    return "https://" + url[7:] if url.startswith("http://") else url


def _pick_image(url_list) -> str:
    """从 url_list 里挑一张存：优先 jpeg（macOS 上到哪都能打开），避开带水印的模板。"""
    fallback = ""
    for url in url_list or []:
        if not isinstance(url, str) or not url:
            continue
        path = url.split("?")[0].lower()
        if "dy-water" in path or "watermark" in path:
            continue
        if path.endswith((".jpeg", ".jpg")):
            return _https(url)
        if not fallback:
            fallback = _https(url)
    return fallback


def normalize_aweme(raw: dict) -> dict:
    aweme_id = str(raw.get("aweme_id") or raw.get("awemeId") or "").strip()
    desc = (raw.get("desc") or "").strip()
    author = ((raw.get("author") or {}).get("nickname") or "未知作者").strip()
    create_time = int(raw.get("create_time") or 0)
    video = raw.get("video") or {}

    candidates: list[tuple[int, str]] = []
    for item in video.get("bit_rate") or []:
        addr = item.get("play_addr") or {}
        for url in addr.get("url_list") or []:
            candidates.append((int(item.get("bit_rate") or 0), url))
    for key in ("play_addr", "play_addr_h264", "play_addr_265", "download_addr"):
        for url in ((video.get(key) or {}).get("url_list") or []):
            candidates.append((0, url))

    seen: set[str] = set()
    video_urls: list[str] = []
    for _, url in sorted(candidates, key=lambda x: -x[0]):
        url = _https(url)
        if url in seen:
            continue
        seen.add(url)
        video_urls.append(url)

    images: list[dict] = []
    for image in raw.get("images") or []:
        still = _pick_image(image.get("url_list"))
        # 动图（live photo）：静态图旁边还挂了一段短视频，存下来才留得住「动」的部分
        clip = ""
        video = image.get("video") or {}
        for key in ("play_addr", "play_addr_h264", "download_addr"):
            for url in ((video.get(key) or {}).get("url_list") or []):
                clip = _https(url)
                break
            if clip:
                break
        if not clip:
            for item in video.get("bit_rate") or []:
                for url in ((item.get("play_addr") or {}).get("url_list") or []):
                    clip = _https(url)
                    break
                if clip:
                    break
        if still or clip:
            images.append({"url": still, "video": clip})

    stats = raw.get("statistics") or {}
    cover = images[0]["url"] if images else _pick_image((video.get("cover") or {}).get("url_list"))
    return {
        "id": aweme_id,
        "title": desc or f"抖音作品 {aweme_id}",
        "author": author,
        "cover": cover or "",
        "create_time": create_time,
        "date": datetime.fromtimestamp(create_time).strftime("%Y-%m-%d")
        if create_time else datetime.now().strftime("%Y-%m-%d"),
        "video_urls": video_urls,
        "images": images,
        "duration": int(video.get("duration") or 0),
        "digg": int(stats.get("digg_count") or 0),
        "comment": int(stats.get("comment_count") or 0),
        "collect": int(stats.get("collect_count") or 0),
        "share_url": f"{DOUYIN}/video/{aweme_id}",
        "raw": raw if isinstance(raw, dict) else {},
    }


# ---------------------------------------------------------------- 登录态缓存
def login_state() -> dict:
    ensure_dirs()
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text("utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"logged_in": False, "at": 0, "nickname": ""}


def set_login_state(logged_in: bool, nickname: str = "") -> dict:
    ensure_dirs()
    data = {"logged_in": bool(logged_in), "at": time.time(), "nickname": nickname}
    STATE_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


# ---------------------------------------------------------------- 客户端
class DouyinClient:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.worker = browser_mod.worker
        self.ua = browser_mod.USER_AGENT
        self.cookie_header = ""
        self.last_note = ""
        self.incremental_stop = False

    # ---- 拟人化小工具 ----
    @staticmethod
    def _pause(page, low: float, high: float) -> None:
        page.wait_for_timeout(int(random.uniform(low, high) * 1000))

    @staticmethod
    def _nudge(page) -> None:
        try:
            page.mouse.move(random.randint(320, 980), random.randint(220, 700))
        except Exception:
            pass

    # ---- 工具 ----
    def _remember(self, ctx, page) -> None:
        try:
            self.ua = page.evaluate("navigator.userAgent") or self.ua
        except Exception:
            pass
        try:
            jar = ctx.cookies("https://www.douyin.com")
            if jar:
                self.cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in jar)
        except Exception:
            pass

    @staticmethod
    def _has_session(ctx) -> bool:
        try:
            names = {c["name"] for c in ctx.cookies("https://www.douyin.com")}
        except Exception:
            return False
        return "sessionid" in names or "sessionid_ss" in names

    @staticmethod
    def _captcha_visible(page) -> bool:
        try:
            return bool(page.query_selector(
                "#captcha_container, .captcha_verify_container, .captcha-verify-container"
            ))
        except Exception:
            return False

    # ---- 登录 ----
    def login(self, on_status=None, cancel=None) -> dict:
        cfg = self.cfg

        def op(worker):
            ctx = worker.context(headless=False, cookie_string=cfg.get("cookie", ""))
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if on_status:
                on_status("请在打开的 Chrome 窗口里扫码登录抖音（最多等 5 分钟）")
            try:
                page.goto(DOUYIN, wait_until="domcontentloaded", timeout=60000)
            except Exception:
                pass
            deadline = time.time() + 300
            while time.time() < deadline:
                if cancel is not None and cancel.is_set():
                    raise LoginRequired("已取消登录")
                if self._has_session(ctx):
                    page.wait_for_timeout(2000)
                    self._remember(ctx, page)
                    if on_status:
                        on_status("登录成功，正在保存登录态…")
                    return True
                page.wait_for_timeout(1500)
            return False

        ok = self.worker.run(op, timeout=420)
        set_login_state(bool(ok))
        if not ok:
            raise LoginRequired("未检测到登录态，请重新点击「登录抖音」扫码")
        return {"logged_in": True}

    def check_login(self) -> bool:
        cfg = self.cfg

        def op(worker):
            ctx = worker.context(headless=True, cookie_string=cfg.get("cookie", ""))
            return self._has_session(ctx)

        try:
            ok = self.worker.run(op, timeout=120)
        except Exception:
            return bool(login_state().get("logged_in"))
        set_login_state(ok)
        return ok

    # ---- 列表抓取 ----
    def collect(self, kind: str, limit: int, on_progress=None,
                known: set[str] | None = None, cancel=None) -> list[dict]:
        """抓取「我喜欢 / 我的收藏」。

        known 传入已下载过的作品 ID：连续命中足够多条就判定到达增量边界，
        立刻停止翻页，既省时间也少打扰平台。
        """
        cfg = self.cfg
        self.incremental_stop = False
        tab_urls = TABS.get(kind) or TABS["like"]
        hints = LIST_HINTS.get(kind, LIST_HINTS["like"])
        threshold = min(INCREMENTAL_RUN, max(3, int(limit)))
        seen_known = bool(known)

        def op(worker):
            ctx = worker.context(headless=cfg["headless"], cookie_string=cfg.get("cookie", ""))
            page = ctx.new_page()
            found: dict[str, dict] = {}
            order: list[str] = []

            def on_response(resp):
                if "/aweme/v1/web/" not in resp.url:
                    return
                low = resp.url.lower()
                if not any(hint in low for hint in hints):
                    return
                try:
                    data = resp.json()
                except Exception:
                    return
                batch = data.get("aweme_list") if isinstance(data, dict) else None
                for item in batch or []:
                    if not isinstance(item, dict):
                        continue
                    raw_id = str(item.get("aweme_id") or "")
                    if not raw_id or raw_id in found:
                        continue
                    found[raw_id] = normalize_aweme(item)
                    order.append(raw_id)

            def scroll_until(target: int, max_stale: int = 12) -> None:
                safe = bool(cfg.get("safe_mode", True))
                gap = (1.6, 3.4) if safe else (0.9, 1.8)
                stale = 0
                rounds = 0
                while len(order) < target and stale < max_stale and rounds < 500:
                    if cancel is not None and cancel.is_set():
                        return
                    rounds += 1
                    before = len(order)
                    self._nudge(page)
                    try:
                        page.mouse.wheel(0, 2800)
                    except Exception:
                        pass
                    try:
                        page.evaluate("window.scrollBy(0, 2200)")
                    except Exception:
                        pass
                    self._pause(page, *gap)
                    # 每隔一段来一次长停顿，别一路匀速滚到底
                    if rounds % 7 == 0:
                        self._pause(page, *(5.0, 11.0) if safe else (2.0, 4.0))
                    if self._captcha_visible(page):
                        if on_progress:
                            on_progress(len(order), "检测到验证码，请在浏览器里完成验证…")
                        for _ in range(60):
                            if cancel is not None and cancel.is_set():
                                return
                            page.wait_for_timeout(1000)
                            if not self._captcha_visible(page):
                                break
                    if rounds % 5 == 0 and not self._has_session(ctx):
                        raise LoginRequired("登录态已失效，请重新登录后再抓取")
                    if len(order) == before:
                        stale += 1
                    else:
                        stale = 0
                        if on_progress:
                            on_progress(len(order), f"已读取 {len(order)} 条")
                    if seen_known and _trailing_known(order, known, threshold) >= threshold:
                        self.incremental_stop = True
                        if on_progress:
                            on_progress(len(order), "已到上次下载的进度，停止继续翻页")
                        break

            page.on("response", on_response)
            try:
                for tab_url in tab_urls:
                    if cancel is not None and cancel.is_set():
                        break
                    try:
                        page.goto(tab_url, wait_until="domcontentloaded", timeout=60000)
                    except Exception:
                        continue
                    page.wait_for_timeout(3500 if not order else 2000)
                    if not self._has_session(ctx):
                        raise LoginRequired("需要先登录抖音，才能读取「我喜欢 / 我的收藏」")
                    self._remember(ctx, page)
                    scroll_until(limit)
                    if order:
                        break
            finally:
                try:
                    page.close()
                except Exception:
                    pass
            if self.incremental_stop:
                self.last_note = (
                    f"已到上次下载的进度，提前停止翻页（本轮共读取 {len(order)} 条）"
                )
            elif 0 < len(order) < limit:
                self.last_note = (
                    f"抖音对翻页有深度限制，本次只取到 {len(order)} 条（可隔一段时间分批再抓）"
                )
            return [found[i] for i in order[: max(limit, 1)]]

        return self.worker.run(op, timeout=1200)

    # ---- 单条详情 ----
    def fetch(self, url: str, on_status=None) -> dict:
        """解析单条作品。

        默认无头：单条链接不该为了看一张图就弹个浏览器窗口出来。
        真被验证码挡住时，才换可见窗口重试一次——这时候弹窗才是必要的。
        """
        aweme_id, page_url = resolve_id(url)
        try:
            return self._fetch_once(aweme_id, page_url, headless=True)
        except ParseError as exc:
            if not exc.needs_visible:
                raise
        if on_status:
            on_status("需要人工过一下验证，正在打开窗口…")
        return self._fetch_once(aweme_id, page_url, headless=False)

    def _fetch_once(self, aweme_id: str, page_url: str, headless: bool) -> dict:
        cfg = self.cfg

        def op(worker):
            ctx = worker.context(headless=headless,
                                 cookie_string=cfg.get("cookie", ""),
                                 reuse_existing=True)
            page = ctx.new_page()
            holder: dict[str, dict] = {}

            def on_response(resp):
                if not any(h in resp.url for h in DETAIL_HINTS):
                    return
                try:
                    data = resp.json()
                except Exception:
                    return
                detail = (data or {}).get("aweme_detail")
                if isinstance(detail, dict) and detail.get("aweme_id"):
                    holder.setdefault(str(detail["aweme_id"]), detail)

            page.on("response", on_response)
            detail = None
            dom = None
            captcha = False
            try:
                try:
                    page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:
                    raise ParseError(f"打开作品页失败：{exc}") from exc

                # 等页面里的安全 SDK 起来，再让它替我们请求详情（签名由它补）
                for attempt in range(3):
                    page.wait_for_timeout(900 if attempt == 0 else 600)
                    detail = holder.get(aweme_id) or self._detail_in_page(page, aweme_id)
                    if detail:
                        break
                if not detail:
                    # 图文页正文是 SSR 渲染的，接口要是也没给，就从渲染结果里捞图
                    page.wait_for_timeout(1200)
                    dom = self._dom_snapshot(page)
                self._remember(ctx, page)
                captcha = self._captcha_visible(page)
            finally:
                try:
                    page.close()
                except Exception:
                    pass

            if detail:
                return normalize_aweme(detail)
            if dom and dom.get("images"):
                raw = {
                    "aweme_id": aweme_id,
                    "desc": dom.get("title") or "",
                    "author": {"nickname": dom.get("author") or ""},
                    "images": [{"url_list": [u]} for u in dom["images"]],
                }
                return normalize_aweme(raw)
            raise ParseError(
                "没读到这条作品：可能已删除或设为私密，也可能被平台临时拦了一下。再试一次通常就好。",
                needs_visible=captcha,
            )

        return self.worker.run(op, timeout=180)

    @staticmethod
    def _detail_in_page(page, aweme_id: str) -> dict | None:
        """在页面上下文里请求详情接口，签名由页面的安全 SDK 自动补齐。"""
        try:
            raw = page.evaluate(DETAIL_JS, aweme_id)
        except Exception:
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        detail = (data or {}).get("aweme_detail")
        return detail if isinstance(detail, dict) and detail.get("aweme_id") else None

    @staticmethod
    def _dom_snapshot(page) -> dict | None:
        try:
            data = page.evaluate(DOM_JS)
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    # ---- 下载用的请求头 ----
    def media_headers(self) -> dict:
        return {
            "User-Agent": self.ua,
            "Referer": "https://www.douyin.com/",
            "Origin": "https://www.douyin.com",
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "identity",
            **({"Cookie": self.cookie_header} if self.cookie_header else {}),
        }
