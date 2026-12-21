@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] Checking dependencies...
python -c "import fastapi, uvicorn, httpx, PIL" 2>nul
if errorlevel 1 (
    echo Installing requirements...
    python -m pip install -r requirements.txt
)
echo [2/2] Starting server at http://127.0.0.1:8848
echo       (same Wi-Fi / LAN devices can use the LAN address printed below)
start "" http://127.0.0.1:8848
python server.py
pause
