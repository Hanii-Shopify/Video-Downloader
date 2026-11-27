@echo off
cd /d "%~dp0"
where deno >nul 2>&1 || (echo Install Deno and reopen this terminal. & pause & exit /b 1)
where ffmpeg >nul 2>&1 || (echo Install FFmpeg and reopen this terminal. & pause & exit /b 1)
if not exist .venv\Scripts\python.exe py -3 -m venv .venv
if errorlevel 1 exit /b 1
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
set SERVER_MODE=0
.venv\Scripts\python.exe downloader.py
pause
