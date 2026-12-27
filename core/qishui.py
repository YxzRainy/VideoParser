# -*- coding: utf-8 -*-
"""汽水音乐（qishui.douyin.com）单曲解析。

分享页是个 SPA，音频地址不在静态 HTML 里，但页面会把整首歌的信息塞进
`window._ROUTER_DATA.loaderData.track_page.audioWithLyricsOption`：
曲名、歌手、封面、时长、音源地址都在里面。所以照旧用真实浏览器打开一次，
把这份数据读出来 —— 不猜接口、不伪造签名。

音源是 `audio/mp4`（AAC 装进 MP4 容器，就是 .m4a），Apple 全家桶直接能播。
"""
from __future__ import annotations

import time
from urllib.parse import parse_qs, urlencode, urlparse

from .browser import BrowserError, worker
from .downloader import DownloadFailed

HOSTS = ("qishui.douyin.com", "music.douyin.com")
LABEL = "汽水音乐"

# 页面里读数据：优先读 SSR 数据，读不到就退回 <audio> 元素
_READ_JS = r"""
() => {
  const clean = (s) => String(s || '').replace(/@汽水音乐.*$/, '').trim()
                             .replace(/^《/, '').replace(/》$/, '').trim();
  const audioSrc = () => {
    const a = document.querySelector('audio');
    return a ? (a.currentSrc || a.src || '') : '';
  };
  try {
    const d = window._ROUTER_DATA || window._SSR_DATA || null;
    const ld = (d && d.loaderData) || {};
    const tp = ld.track_page || null;
    if (tp && tp.audioWithLyricsOption) {
      const o = tp.audioWithLyricsOption;
      const out = {
        id: String(o.track_id || tp.track_id || ''),
        title: clean(o.trackName || ''),
        author: String(o.artistName || ''),
        cover: String(o.coverURL || ''),
        duration: Number(o.duration || 0),
        audio_url: String(o.url || ''),
        create_time: Number(o.create_time || 0),
      };
      if (!out.audio_url) out.audio_url = audioSrc();
      return out;
    }
    if (ld.playlist_page) return {playlist: true};
  } catch (e) {}
  const src = audioSrc();
  if (src) {
    return {
      id: '', title: clean(document.title || ''),
      author: '', cover: '',
      duration: Number((document.querySelector('audio') || {}).duration || 0),
      audio_url: src, create_time: 0,
    };
  }
  return null;
}
"""


def is_qishui(url: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def normalize(url: str) -> str:
    """桌面版页面复制出来的 `?trackId=` 只会渲染出一个空壳，SSR 里没有音源；
    换成页面自己认的 `?track_id=` 才带数据。手机分享的 /s/ 短链跳转后本来就是后者。
    """
    try:
        parts = urlparse(url)
        query = parse_qs(parts.query, keep_blank_values=True)
    except ValueError:
        return url
    if "trackId" not in query or "track_id" in query:
        return url
    query["track_id"] = query.pop("trackId")
    flat = {key: value[-1] if value else "" for key, value in query.items()}
    return parts._replace(query=urlencode(flat)).geturl()


def _stamp(raw: float) -> str:
    """把 create_time 变成 2026-11-03；拿不到就用今天。"""
    try:
        value = float(raw or 0)
    except (TypeError, ValueError):
        value = 0
    if value > 1e12:      # 毫秒
        value /= 1000.0
    if value <= 0:
        return time.strftime("%Y-%m-%d")
    return time.strftime("%Y-%m-%d", time.localtime(value))


def _scrape(browser, url: str) -> dict:
    ctx = browser.context(headless=True, reuse_existing=True)
    page = ctx.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        deadline = time.monotonic() + 30
        data = {}
        while time.monotonic() < deadline:
            try:
                current = page.evaluate(_READ_JS) or {}
            except Exception:      # 页面正在跳转，元素还没挂上
                current = {}
            if current.get("playlist"):
                data = current
                break
            # 音频标签有时比曲目信息先出现，保留音源并给页面最多 4 秒补齐信息。
            if current.get("audio_url") and not data.get("audio_url"):
                deadline = min(deadline, time.monotonic() + 4)
            data.update({k: v for k, v in current.items() if v})
            if all(data.get(k) for k in ("audio_url", "id", "title", "author", "cover", "duration")):
                break
            page.wait_for_timeout(250 if data.get("audio_url") else 500)
    finally:
        try:
            page.close()
        except Exception:
            pass

    if not data:
        raise DownloadFailed("这条音乐没打开成功，可能是链接过期了，回汽水重新复制一次")
    if data.get("playlist"):
        raise DownloadFailed("这是歌单链接，先点开具体一首歌，再复制那首歌的链接")
    if not data.get("audio_url"):
        raise DownloadFailed("这首歌没有可下载的音源（可能要会员，或者已经下架）")

    title = (data.get("title") or "").strip() or "汽水音乐"
    return {
        "id": str(data.get("id") or ""),
        "title": title,
        "author": (data.get("author") or "").strip(),
        "cover": data.get("cover") or "",
        "duration": int(round(float(data.get("duration") or 0))),
        "audio_url": data["audio_url"],
        "date": _stamp(data.get("create_time") or 0),
        "platform": LABEL,
    }


def fetch(url: str, cfg: dict) -> dict:
    """在浏览器线程里打开分享页，把单曲信息取出来。"""
    url = normalize(url)
    try:
        return worker.run(lambda w: _scrape(w, url), timeout=180)
    except BrowserError:
        raise
    except DownloadFailed:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DownloadFailed(f"汽水音乐解析失败：{str(exc)[:120]}") from exc
