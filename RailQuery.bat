@echo off
rem RailQuery: double-click to start everything (database, local model, web app).
rem Close this window (or press Ctrl+C) to stop the web app.
setlocal
cd /d "%~dp0"
title RailQuery
set PY=.venv\Scripts\python.exe

if not exist "%PY%" (
    echo The project's Python environment ^(.venv^) is missing. See README.md, "Quick start".
    pause
    exit /b 1
)

rem Already running? Just open it.
netstat -ano | findstr /r /c:":8501 .*LISTENING" >nul
if not errorlevel 1 (
    echo RailQuery is already running. Opening http://localhost:8501 ...
    start "" http://localhost:8501
    ping -n 4 127.0.0.1 >nul
    exit /b 0
)

echo [1/3] Starting the database ...
"%PY%" scripts\devdb.py start
if errorlevel 1 (
    echo Could not start the database. See the message above.
    pause
    exit /b 1
)

echo [2/3] Loading the AI model into the GPU (up to a minute the first time) ...
"%PY%" scripts\warmup.py

echo [3/3] Starting the web app at http://localhost:8501 ...
start "" /b cmd /c "ping -n 7 127.0.0.1 >nul & start "" http://localhost:8501"
"%PY%" -m streamlit run ui\streamlit_app.py
