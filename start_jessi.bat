@echo off
title Jessi Server
cd /d "%~dp0"
venv\Scripts\python -m uvicorn server.main:app --host 127.0.0.1 --port 8000
