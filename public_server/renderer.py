"""Read standard HTML video elements on a public work page, without logging in."""
import re
import threading
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from playwright.sync_api import sync_playwright
from browser_net import HOSTS

app = FastAPI(openapi_url=None)
slots = threading.BoundedSemaphore(1)


def sources(page):
    # Only inspect the first player while still on the requested single-work page.
    return page.evaluate("""() => {
        const main = document.querySelector('video');
        if (!main) return [];
        return [main.currentSrc, main.src, ...Array.from(main.querySelectorAll('source'), s=>s.src)]
            .filter(Boolean);
    }""")


def render(vid):
    url = "https://www.douyin.com/video/" + vid
    deadline = time.monotonic()+32
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium-headless-shell",
            proxy={"server":"http://browser-net:8091"}, headless=True, timeout=10000,
            args=["--disable-quic","--disable-background-networking"])
        try:
            ctx = browser.new_context(accept_downloads=False, service_workers="block")
            page = ctx.new_page()
            page.set_default_timeout(2000)
            count = 0

            def allow(route):
                nonlocal count
                req = route.request
                u = urlsplit(req.url)
                if (req.method != "GET" or u.scheme != "https" or u.netloc not in HOSTS
                        or req.resource_type not in ("document","script","stylesheet","xhr","fetch")
                        or (req.resource_type=="document" and req.url.split("?")[0] != url)
                        or (req.resource_type in ("xhr","fetch") and u.hostname != "www.douyin.com")
                        or count >= 270):
                    return route.abort()
                count += 1
                route.continue_()

            ctx.route("**/*",allow)
            page.goto(url,wait_until="commit",timeout=9000)
            while time.monotonic()<deadline:
                page.wait_for_timeout(350)
                if page.url.split("?")[0] != url:
                    break
                try:
                    candidates = sources(page)
                    title = page.title()
                except Exception:
                    continue
                found = [s for s in candidates if s.startswith("https://") and
                         (urlsplit(s).hostname or "").endswith(".douyinvod.com")]
                if found and title:
                    return {"links":list(dict.fromkeys(found))[:4],"title":title[:150]}
            return {"links":[]}
        finally:
            browser.close()


@app.post("/video")
def video(spec: dict):
    vid = spec.get("id","")
    if not isinstance(vid,str) or not re.fullmatch(r"\d{10,22}",vid,re.ASCII):
        raise HTTPException(400)
    if not slots.acquire(False):
        raise HTTPException(429)
    try:
        return render(vid)
    except Exception:
        raise HTTPException(502) from None
    finally:
        slots.release()
