# -*- coding: utf-8 -*-
"""配置读写：所有可调项落在 data/config.json。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
BROWSER_DIR = DATA_DIR / "browser"
CONFIG_PATH = DATA_DIR / "config.json"


def default_download_dir() -> str:
    """直接存进系统的「下载」文件夹本身，不再套一层子目录。

    用户的原话是「下载到这个页面」——指的是访达侧边栏里那个「下载」，
    也就是 ~/Downloads，点进去就该看见文件。
    """
    home = Path.home()
    downloads = home / "Downloads"
    if not downloads.is_dir():
        # 极少数系统没有 ~/Downloads，退回用户主目录
        downloads = home
    return str(downloads)


CONFIG_VERSION = 4

DEFAULTS: dict = {
    "config_version": CONFIG_VERSION,   # 配置结构版本，用于一次性迁移
    "download_dir": default_download_dir(),
    "concurrency": 3,
    "headless": False,          # 显示浏览器窗口更不容易触发风控
    "default_limit": 50,
    "download_images": True,    # 图集作品是否下载图片
    "save_metadata": False,     # 是否保存同名 .json 元数据（默认关闭）
    "skip_downloaded": True,    # 跳过历史已下载
    # 只留「日期_标题前五字」：{short} 就是标题前五个字，别再加 ID，用户嫌长
    "filename_template": "{date}_{short}",
    "cookie": "",               # 可选：手动粘贴的 Cookie，留空则用浏览器登录态
    "use_browser_cookies": False,  # 非抖音站点（B站高清、YouTube 等）借用 Chrome 登录态
    "safe_mode": True,          # 保守模式：拟人节奏 + 限流，降低风控概率
    "cooldown_seconds": 30,     # 保守模式下两次抓取之间的冷却
}

# v3 及更早的默认模板：读到就换成新默认值（用户自己改过的不动）
LEGACY_TEMPLATES = {"{date}_{title}_{id}", "{title}_{id}"}

# 老版本的默认目录。读到这些值说明用户从没自己改过，可以安全迁到新默认值。
LEGACY_DEFAULTS = {
    str(Path.home() / "Movies" / "抖音下载"),
    str(Path.home() / "Movies" / "视频下载"),
    str(Path.home() / "Downloads" / "视频下载"),
}

_lock = threading.RLock()


def ensure_dirs() -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and DATA_DIR.stat().st_mode & 0o077:
        DATA_DIR.chmod(0o700)
    if os.name == "posix" and CONFIG_PATH.is_file() and not CONFIG_PATH.is_symlink():
        if CONFIG_PATH.stat().st_mode & 0o077:
            CONFIG_PATH.chmod(0o600)
    BROWSER_DIR.mkdir(parents=True, exist_ok=True)


def load() -> dict:
    ensure_dirs()
    first_run = not CONFIG_PATH.exists()
    cfg = copy.deepcopy(DEFAULTS)
    raw: dict = {}
    if not first_run:
        try:
            loaded = json.loads(CONFIG_PATH.read_text("utf-8"))
        except Exception:
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded
            for key, value in raw.items():
                if key not in cfg:
                    continue
                if isinstance(cfg[key], dict) and isinstance(value, dict):
                    cfg[key].update(value)
                else:
                    cfg[key] = value
    # 版本要看磁盘上的文件，不能看合并后的默认值（默认值里已经是最新版本号了）
    version = _version(raw)
    migrated = _normalize_dir(cfg, migrate_legacy=version < CONFIG_VERSION)
    if version < CONFIG_VERSION:
        migrated = _normalize_template(cfg) or migrated
        cfg["config_version"] = CONFIG_VERSION
    if first_run or migrated or version < CONFIG_VERSION:
        # 首次运行就把默认配置写出来（方便直接改文件），迁移结果也立刻落盘
        _write(cfg)
    return cfg


def _normalize_template(cfg: dict) -> bool:
    """v3 的默认模板是 {date}_{title}_{id}，换成 {date}_{short}。

    只换「还是老默认值」的那种；用户自己写过的模板一律不动。
    """
    template = str(cfg.get("filename_template") or "").strip()
    if template in LEGACY_TEMPLATES:
        cfg["filename_template"] = DEFAULTS["filename_template"]
        return True
    return False


def _version(cfg: dict) -> int:
    try:
        return int(cfg.get("config_version") or 1)
    except (TypeError, ValueError):
        return 1


def _normalize_dir(cfg: dict, migrate_legacy: bool) -> bool:
    """空值 → 默认值；老版本的默认值 → 新默认值（只在本机从没改过时迁）。

    migrate_legacy 只在读取配置时开：用户手动把目录改回老路径也该被尊重，
    不能每次保存又给他迁走。
    """
    raw = str(cfg.get("download_dir") or "").strip()
    if not raw:
        cfg["download_dir"] = DEFAULTS["download_dir"]
        return True
    path = Path(raw).expanduser()
    if (migrate_legacy and str(path) in LEGACY_DEFAULTS
            and str(path) != DEFAULTS["download_dir"]):
        cfg["download_dir"] = DEFAULTS["download_dir"]
        return True
    cfg["download_dir"] = str(path)
    return False


def _write(cfg: dict) -> dict:
    ensure_dirs()
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_DIR, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.close()
            temp.replace(CONFIG_PATH)
        finally:
            temp.unlink(missing_ok=True)
    return cfg


def save(patch: dict) -> dict:
    with _lock:
        cfg = load()
        for key, value in (patch or {}).items():
            if key in DEFAULTS:
                cfg[key] = value
        _normalize_dir(cfg, migrate_legacy=False)
        _write(cfg)
        Path(cfg["download_dir"]).expanduser().mkdir(parents=True, exist_ok=True)
        return cfg


def download_root(cfg: dict | None = None) -> Path:
    cfg = cfg or load()
    raw = str(cfg.get("download_dir") or "").strip()
    path = Path(raw or DEFAULTS["download_dir"]).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


# 下载目录里只放这几个子目录，视频归视频、图片归图片、歌归歌，别再把根目录堆成货架
VIDEO_SUBDIR = "视频"
IMAGE_SUBDIR = "图片"
AUDIO_SUBDIR = "音乐"


def video_root(cfg: dict | None = None) -> Path:
    """视频统一落这里：下载目录/视频/。"""
    path = download_root(cfg) / VIDEO_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def image_root(cfg: dict | None = None) -> Path:
    """图片统一落这里：下载目录/图片/。两张以上才在里面再开一条的文件夹。"""
    path = download_root(cfg) / IMAGE_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def audio_root(cfg: dict | None = None) -> Path:
    """音乐（汽水音乐等）落这里：下载目录/音乐/。"""
    path = download_root(cfg) / AUDIO_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    return path
