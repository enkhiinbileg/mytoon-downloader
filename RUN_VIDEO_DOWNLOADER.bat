@echo off
cd /d "%~dp0"
start "" pythonw mytoon_studio.py
if errorlevel 1 (
    python mytoon_studio.py
    pause
)
