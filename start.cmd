@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting RPT Unity Dashboard on http://127.0.0.1:39900 ...
start "" "http://127.0.0.1:39900"
py -3 scripts\dashboard.py --port 39900
pause
