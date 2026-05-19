#!/bin/bash
DIR="$(cd "$(dirname "$0")" && pwd)"
echo "Starting Video Downloader..."
python3 "$DIR/downloader.py"
