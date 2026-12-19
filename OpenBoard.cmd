@echo off
cd /d "%~dp0"
python -X utf8 -B scripts/open_console.py --standalone
if errorlevel 1 pause
