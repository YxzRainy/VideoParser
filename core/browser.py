# -*- coding: utf-8 -*-
"""浏览器会话：一个常驻线程独占 Playwright，避免 sync API 跨线程报错。

设计要点
- 用本机 Chrome（channel="chrome"）+ 独立 user-data-dir，登录一次即持久化；
- 上下文懒加载；headless 开关变化时重建；
- 所有操作串行化，调用方通过 run(fn) 在浏览器线程里执行。
"""
from __future__ import annotations

import queue
import threading
from concurrent.futures import Future

from .config import BROWSER_DIR, ensure_dirs

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-features=IsolateOrigins,site-per-process",
    "--lang=zh-CN",
]

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
"""


class BrowserError(RuntimeError):
    pass


def parse_cookie_string(raw: str) -> list[dict]:
    """把浏览器里复制的 `a=1; b=2` 字符串转成 Playwright cookie 列表。"""
    cookies: list[dict] = []
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name:
            continue
        cookies.append({
            "name": name,
            "value": value,
            "domain": ".douyin.com",
            "path": "/",
            "secure": True,
            "sameSite": "Lax",
        })
    return cookies


class BrowserWorker:
    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="playwright", daemon=True)
        self._pw = None
        self._init_error: str | None = None
        self._ctx = None
        self._headless: bool | None = None
        self._ready = threading.Event()
        self._thread.start()
        self._ready.wait(timeout=30)

    # ---------- 内部 ----------
    def _loop(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
        except Exception as exc:  # pragma: no cover - 环境问题
            self._init_error = f"{type(exc).__name__}: {exc}"
        finally:
            self._ready.set()

        while True:
            item = self._queue.get()
            if item is None:
                break
            fn, fut = item
            try:
                fut.set_result(fn(self))
            except BaseException as exc:  # noqa: BLE001
                if not fut.done():
                    fut.set_exception(exc)

    def run(self, fn, timeout: float = 900):
        """在浏览器线程中执行 fn(worker) 并返回结果。"""
        if self._init_error:
            raise BrowserError(
                "Playwright 未就绪：" + self._init_error + "（请重新运行 run.sh 安装依赖）"
            )
        fut: Future = Future()
        self._queue.put((fn, fut))
        return fut.result(timeout=timeout)

    # ---------- 上下文 ----------
    def close_context(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None
            self._headless = None

    def context(self, headless: bool = False, cookie_string: str = "",
                reuse_existing: bool = False):
        """获取（必要时创建）持久化上下文。必须在浏览器线程内调用。

        reuse_existing=True：已经有一个窗口开着就直接用它，不为了一次解析
        把它关掉重开——单条链接要的是「别弹窗」，而不是「必须无头」。
        """
        if self._ctx is not None and (self._headless == headless or reuse_existing):
            return self._ctx
        self.close_context()
        ensure_dirs()
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(
                str(BROWSER_DIR),
                channel="chrome",
                headless=headless,
                viewport={"width": 1280, "height": 900},
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                user_agent=USER_AGENT,
                args=LAUNCH_ARGS,
                ignore_default_args=["--enable-automation"],
            )
        except Exception as exc:
            raise BrowserError(
                f"启动 Chrome 失败：{exc}。请确认已安装 Google Chrome，"
                "或把设置里的「显示浏览器窗口」关闭后重试。"
            ) from exc
        self._ctx.add_init_script(STEALTH_JS)
        if cookie_string.strip():
            cookies = parse_cookie_string(cookie_string)
            if cookies:
                try:
                    self._ctx.add_cookies(cookies)
                except Exception:
                    pass
        self._headless = headless
        return self._ctx

    # ---------- 便捷读取 ----------
    def cookie_header(self, headless: bool = False, cookie_string: str = "") -> str:
        def op(worker):
            ctx = worker.context(headless, cookie_string)
            jar = ctx.cookies("https://www.douyin.com")
            return "; ".join(f"{c['name']}={c['value']}" for c in jar)
        return self.run(op, timeout=120)

    def user_agent(self, headless: bool = False, cookie_string: str = "") -> str:
        def op(worker):
            ctx = worker.context(headless, cookie_string)
            page = ctx.new_page()
            try:
                ua = page.evaluate("navigator.userAgent")
            finally:
                page.close()
            return ua or USER_AGENT
        return self.run(op, timeout=120)


worker = BrowserWorker()
