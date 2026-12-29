#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
for tool in uv ffmpeg ffprobe; do
  if ! command -v "$tool" >/dev/null; then
    echo "缺少 $tool。请先安装 uv 和 FFmpeg，再重新打开。"
    exit 1
  fi
done
exec uv run --script ./local_client.py
