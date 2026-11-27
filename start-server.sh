#!/bin/sh
set -eu
if [ "${UPDATE_YTDLP_ON_START:-0}" = "1" ]; then
  timeout 60 python -m pip install --upgrade --no-cache-dir 'yt-dlp[default]' || echo 'Update unavailable; using installed version' >&2
fi
exec gunicorn --bind "0.0.0.0:${PORT:-7891}" --workers 1 --worker-class gthread --threads 8 --timeout 600 --keep-alive 75 downloader:app
