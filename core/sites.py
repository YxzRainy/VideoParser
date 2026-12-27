# -*- coding: utf-8 -*-
"""分享文案、平台识别以及界面中的链接示例。"""
from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import urlparse


class Site(NamedTuple):
    code: str
    label: str
    domains: tuple[str, ...]
    kinds: tuple[str, ...]
    example: str
    short: str = ""
    note: str = ""


VIDEO = ("video",)
AUDIO = ("audio",)
AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".ogg", ".oga", ".wav", ".aac", ".opus", ".weba", ".aiff"}
POST = ("video", "image")
# 子域名专用规则优先，例如汽水音乐不能分到抖音。
SITES = (
    Site("qishui", "汽水音乐", ("qishui.douyin.com", "music.douyin.com"), AUDIO,
         "单曲分享链接", "qishui.douyin.com/s/…"),
    Site("douyin", "抖音", ("douyin.com", "iesdouyin.com"), POST,
         "douyin.com/video/…", "v.douyin.com/…"),
    Site("bilibili", "B站", ("bilibili.com", "b23.tv", "bili2233.cn"), VIDEO,
         "视频、分 P、合集、UP 主空间", "b23.tv/…"),
    Site("youtube", "YouTube", ("youtube.com", "youtu.be", "youtube-nocookie.com"), VIDEO,
         "视频、Shorts、播放列表、频道", "youtu.be/…"),
    Site("xhs", "小红书", ("xiaohongshu.com", "xhslink.com", "xhslink.cn"), POST,
         "xiaohongshu.com/explore/…", "xhslink.com/…"),
    Site("x", "X", ("x.com", "twitter.com", "t.co"), VIDEO, "x.com/…/status/…", "t.co/…"),
    Site("weibo", "微博", ("weibo.com", "weibo.cn"), VIDEO, "m.weibo.cn/status/…"),
    Site("instagram", "Instagram", ("instagram.com", "instagr.am"), VIDEO, "instagram.com/reel/…"),
    Site("facebook", "Facebook", ("facebook.com", "fb.watch"), VIDEO, "facebook.com/reel/…", "fb.watch/…"),
    Site("dailymotion", "Dailymotion", ("dailymotion.com", "dai.ly"), VIDEO, "dailymotion.com/video/…", "dai.ly/…"),
    Site("twitch", "Twitch", ("twitch.tv",), VIDEO, "视频与剪辑", "clips.twitch.tv/…"),
    Site("bluesky", "Bluesky", ("bsky.app",), VIDEO, "bsky.app/profile/…/post/…"),
    Site("netease", "网易云音乐", ("music.163.com", "163cn.tv"), AUDIO, "music.163.com/song?id=…", "163cn.tv/…"),
    Site("soundcloud", "SoundCloud", ("soundcloud.com", "snd.sc"), AUDIO, "单曲或歌单", "on.soundcloud.com/…"),
    Site("bandcamp", "Bandcamp", ("bandcamp.com",), AUDIO, "艺人页 /track/…"),
    Site("tiktok", "TikTok", ("tiktok.com",), VIDEO, "tiktok.com/@…/video/…", "vm.tiktok.com/…", "有地区限制"),
    Site("reddit", "Reddit", ("reddit.com", "redd.it"), VIDEO, "reddit.com/r/…/comments/…", "redd.it/…", "可能需登录"),
    Site("vimeo", "Vimeo", ("vimeo.com",), VIDEO, "vimeo.com/…", note="访问受限"),
    Site("kuaishou", "快手", ("kuaishou.com", "gifshow.com"), VIDEO, "kuaishou.com/short-video/…",
         "v.kuaishou.com/…", "仅尝试通用解析"),
)
LABELS = {s.code: s.label for s in SITES}
_DOMAINS = "|".join(re.escape(d) for s in SITES for d in s.domains)
# 只有已知平台可省略协议。不能把邮箱、仿冒域名或链接内的 BV 号再识别一遍。
# 前端用同一个表达式预览数量，输入时不发送分享文案。
_BARE = rf"(?<![a-z0-9_@./-])(?:[a-z0-9-]+\.){{0,2}}(?:{_DOMAINS})/"
_ID = r"(?<![a-z0-9_@./-])(?:BV[a-z0-9]{10}|av[0-9]{1,18})(?![a-z0-9_])"
_START = rf"(?:https?://|{_BARE})"
# 常规分享文案把紧跟链接的中文当作说明。媒体直链则允许文件名含汉字、括号。
_TAIL = rf"""(?:[^\s\u200b-\u200d\ufeff\u4e00-\u9fff，。、；：！？“”‘’"'<>()（）【】「」《》|,;]|[,;](?!{_START}))+"""
_FILE = (r"""[^\s?#,;:，。；！、"'<>|]{1,1024}\."""
         r"(?:mp4|mov|webm|mkv|mp3|m4a|flac|aac|ogg|wav|opus|jpe?g|png|apng|gif|webp|avif|bmp|heic)"
         r"(?=$|[\s?#,;，。；！、）)】\u4e00-\u9fff])")
URL_RE = re.compile(rf"{_START}(?:{_FILE}(?:[?#]{_TAIL})?|{_TAIL})|{_ID}", re.I)
TRAILING = ".,;:!?]}…\x60"


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def detect(url: str) -> tuple[str, str]:
    host = host_of(url)
    for site in SITES:
        if any(host == d or host.endswith("." + d) for d in site.domains):
            return site.code, site.label
    return "generic", "通用"


def normalize(raw: str) -> str:
    raw = raw.rstrip(TRAILING)
    if "/" not in raw:
        prefix = "BV" if raw[:2].lower() == "bv" else "av"
        return "https://www.bilibili.com/video/" + prefix + raw[2:]
    if not raw.lower().startswith(("http://", "https://")):
        return "https://" + raw
    scheme, rest = raw.split("://", 1)
    return scheme.lower() + "://" + rest


def parse_links(text: str) -> list[tuple[str, str, str]]:
    """提取链接，保留原始签名参数，按首次出现的顺序去重。"""
    seen: set[str] = set()
    result = []
    for match in URL_RE.finditer(text or ""):
        url = normalize(match[0])
        if url in seen or not host_of(url):
            continue
        seen.add(url)
        result.append((url, *detect(url)))
    return result

