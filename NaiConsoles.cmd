@echo off
cd /d "%~dp0"
python -X utf8 -B scripts/manage_console.py
if errorlevel 1 pause

