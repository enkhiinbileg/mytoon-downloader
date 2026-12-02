@echo off
cd /d "%~dp0"
start "" pythonw video_downloader.py
if errorlevel 1 (
    python video_downloader.py
    pause
)
