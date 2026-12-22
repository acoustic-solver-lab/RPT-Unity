@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Starting QuestPool (Unity) Dashboard on http://127.0.0.1:39899 ...
start "" "http://127.0.0.1:39899"
py -3 scripts\dashboard.py --port 39899
pause
