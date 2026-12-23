@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Missing virtual environment. See README.md.
    pause
    exit /b 1
)
chcp 65001 >nul
".venv\Scripts\python.exe" -X utf8 "%~dp0reachy_demo.py"
if errorlevel 1 pause
