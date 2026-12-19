@echo off
cd /d "%~dp0"
python -X utf8 -B scripts/new_task.py
if errorlevel 1 pause
