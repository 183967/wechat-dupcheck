@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 优先用系统里安装的 Python，找不到再退回 PATH 里的 python
set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if not exist "%PYEXE%" set "PYEXE=python"
echo [1/2] Checking dependencies...
"%PYEXE%" -c "import fastapi, uvicorn, httpx, PIL" 2>nul
if errorlevel 1 (
    echo Installing requirements...
    "%PYEXE%" -m pip install -r requirements.txt
)
echo [2/2] Starting server at http://127.0.0.1:8848
echo       (same Wi-Fi / LAN devices can use the LAN address printed below)
start "" http://127.0.0.1:8848
"%PYEXE%" server.py
pause
