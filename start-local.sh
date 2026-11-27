#!/bin/sh
set -eu
cd "$(dirname "$0")"
export PATH="$HOME/.deno/bin:$PATH"
command -v python3 >/dev/null || { echo 'Install Python 3 first.'; exit 1; }
command -v ffmpeg >/dev/null || { echo 'Install FFmpeg (brew install ffmpeg on Mac).'; exit 1; }
command -v deno >/dev/null || { echo 'Install Deno (brew install deno on Mac).'; exit 1; }
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
export SERVER_MODE=0
exec .venv/bin/python downloader.py
