#!/bin/zsh
set -e
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v docker >/dev/null; then
    echo "请先安装 Docker Desktop"
    exit 1
fi
if ! docker info >/dev/null 2>&1; then
    open -g -a Docker
    for attempt in {1..60}; do
        docker info >/dev/null 2>&1 && break
        sleep 2
    done
fi
./preview.sh up -d --build --wait
open http://127.0.0.1:8910/
