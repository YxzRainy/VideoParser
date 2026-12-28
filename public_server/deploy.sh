#!/bin/sh
set -eu
cd "$(dirname "$0")"
test -f .env || { echo "请先按 README.md 填写 .env"; exit 1; }
chmod 600 .env
docker compose --env-file .env -p videoparser-live -f compose.yaml -f production.yaml "$@"
