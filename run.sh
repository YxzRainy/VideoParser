#!/bin/zsh
set -e
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=.venv/bin/python

if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  BASE_PY=""
  for candidate in python3 "$HOME"/.workbuddy/binaries/python/versions/*/bin/python3(NOn); do
    if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
      BASE_PY="$candidate"
      break
    fi
  done
  if [[ -z "$BASE_PY" ]]; then
    echo "请先安装 Python 3.10 或更新版本（brew install python）" >&2
    exit 1
  fi
  echo "正在准备 Python 环境…"
  "$BASE_PY" -m venv .venv
fi

if ! "$PY" -c "import fastapi, uvicorn, playwright, requests, yt_dlp; assert hasattr(requests.adapters.HTTPAdapter, 'build_connection_pool_key_attributes')" >/dev/null 2>&1; then
  echo "正在安装依赖…"
  "$PY" -m pip install -q -r requirements.txt
fi
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "未检测到 ffmpeg，部分视频的清晰度及本地封面预览将受限。可执行 brew install ffmpeg 安装。"
fi
exec "$PY" -m core.launcher "$@"
