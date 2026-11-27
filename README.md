---
title: Video Downloader
emoji: 🎥
colorFrom: blue
colorTo: purple
sdk: docker
app_port: 7891
pinned: false
---

# VideoGet

Flask + yt-dlp video downloader.

## V2 deployment
Replace the existing repository files with this release, commit and push, then use Render Manual Deploy > Clear build cache & deploy. Keep AUTH_USER, AUTH_PASS and SECRET_KEY configured. Use one instance and one Gunicorn worker because progress is in memory. Downloads and progress are not persistent across Render restarts. The speed shown is source-to-server, not browser transfer speed. Six fragment connections are used where supported; direct HTTP downloads may not benefit. Source IP blocks and authentication restrictions may still prevent extraction. Only download content you are authorized to save.

Validation: Python compilation and JavaScript syntax checks; live extraction and Render deployment require testing in your environment.

## V3 reliability
Deploy with Clear build cache & deploy. Optionally set UPDATE_YTDLP_ON_START=1 to check for stable yt-dlp updates before each server startup (adds startup time; failure falls back to installed version). FRAGMENT_CONNECTIONS defaults to 4; set 1–8 to tune supported fragmented transfers. Authenticated /diagnostics reports installed extractor version, runtime availability and cooldown. Temporary extraction/network errors get up to two delayed retries; explicit rate limits trigger a two-minute application cooldown rather than aggressive retries. Retry failed playlist entries after the batch ends. Preview uses the same Node runtime setting. No guarantee of upstream access or throughput; use only authorized content. Render ephemeral storage and one active batch remain limitations. Live tests require deployed environment.
