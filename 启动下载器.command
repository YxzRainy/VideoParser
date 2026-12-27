#!/bin/zsh
cd "$(dirname "$0")" || exit 1
exec ./run.sh --desktop
