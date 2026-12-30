@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -m maoyan_monitor login
pause
