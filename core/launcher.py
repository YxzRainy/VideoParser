"""本地启动入口。只有当前目录的页面资源就绪时，才打开浏览器。"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
import tempfile
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
DEFAULT_PORT = 8800
PORT_FILE = ROOT / "data" / "server.port"
INSTANCE = hashlib.sha256((str(ROOT) + ":local-v2").encode()).hexdigest()[:16]


def key_path(port):
    return PORT_FILE.with_name(f"access-{port}.key")


def save_key(port, key):
    with tempfile.NamedTemporaryFile(mode="w", dir=PORT_FILE.parent, delete=False) as f:
        f.write(key)
    Path(f.name).replace(key_path(port))


def local_url(port):
    key = key_path(port).read_text().strip()
    return f"http://{HOST}:{port}/#access={key}"


def arguments():
    parser = argparse.ArgumentParser(description="视频下载器")
    parser.add_argument("--port", type=int, default=os.getenv("VD_PORT") or os.getenv("PORT") or DEFAULT_PORT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="后台启动并打开浏览器")
    mode.add_argument("--background", action="store_true", help="后台启动")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口范围为 1–65535")
    return args


def bind_server(start: int) -> socket.socket:
    """先占用可用端口，直到 uvicorn 接管，避免选好端口后被抢占。"""
    for port in range(start, min(start + 12, 65536)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if os.name == "posix":
                # 重启时旧连接可能仍在 TIME_WAIT，不应因此改变浏览器访问地址。
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((HOST, port))
        except OSError:
            sock.close()
            continue
        return sock
    raise SystemExit("没有可用端口，请通过 --port 指定其他端口")


def ready_port(preferred: int) -> int | None:
    try:
        port = int(PORT_FILE.read_text().strip())
    except (OSError, ValueError):
        return None
    if not preferred <= port < min(preferred + 12, 65536):
        return None
    conn = http.client.HTTPConnection(HOST, port, timeout=0.5)
    try:
        conn.request("GET", "/api/health")
        response = conn.getresponse()
        if response.status == 200:
            info = json.loads(response.read(1024))
            if (isinstance(info, dict) and info.get("app") == "VideoParser"
                    and info.get("instance") == INSTANCE and info.get("ready") is True):
                return port
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return None


def start_background(preferred: int) -> int:
    # 双击两次时，第二次等待第一次启动完成，再复用已就绪的服务。
    import fcntl

    PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    log = PORT_FILE.with_suffix(".log")
    with PORT_FILE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = ready_port(preferred)
        if existing:
            return existing
        with log.open("ab") as output:
            child = subprocess.Popen(
                [sys.executable, "-u", "app.py", "--port", str(preferred)],
                cwd=ROOT, start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and child.poll() is None:
            port = ready_port(preferred)
            if port:
                return port
            time.sleep(0.2)
        raise SystemExit(f"服务尚未就绪，请查看 {log}")


def launch(args) -> None:
    port = start_background(args.port)
    url = local_url(port)
    if not args.desktop and sys.stdout.isatty():
        print(f"视频下载器已就绪 → {url}")
    else:
        print(f"视频下载器已就绪 → http://{HOST}:{port}/")
    if args.desktop:
        webbrowser.open(url)


if __name__ == "__main__":
    options = arguments()
    if options.desktop or options.background:
        launch(options)
    else:
        os.execv(sys.executable, [sys.executable, "app.py", "--port", str(options.port)])
