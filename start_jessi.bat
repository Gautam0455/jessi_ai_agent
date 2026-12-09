@echo off
title Jessi Server
cd /d "%~dp0"
if exist "venv\Scripts\pythonw.exe" (
    start "" /B venv\Scripts\pythonw.exe -m overlay
) else (
    start "" /MIN venv\Scripts\python.exe -m overlay
)
venv\Scripts\python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
