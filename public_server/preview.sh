#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
mkdir -p runtime
if [ ! -s runtime/preview.env ]; then
    printf 'EDGE_TOKEN=%s\n' "$(openssl rand -hex 32)" >runtime/preview.env
fi
unset EDGE_TOKEN
docker compose --env-file runtime/preview.env -p videoparser-preview -f compose.yaml -f preview.yaml "$@"
