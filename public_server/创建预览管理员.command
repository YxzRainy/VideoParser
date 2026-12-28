#!/bin/zsh
set -e
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
./preview.sh up -d --build --wait
read "name?管理员用户名（3–32 位英文字母、数字或下划线）："
./preview.sh exec web python accounts.py "$name"
open http://127.0.0.1:8910/
