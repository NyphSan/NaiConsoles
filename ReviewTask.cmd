@echo off
cd /d "%~dp0"
python -X utf8 -B scripts/review_task.py
if errorlevel 1 pause

