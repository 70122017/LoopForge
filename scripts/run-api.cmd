@echo off
set "PATH=C:\Users\Lenovo\AppData\Local\Programs\Python\Python311;C:\Users\Lenovo\AppData\Local\Programs\Python\Python311\Scripts;C:\Program Files\nodejs;%PATH%"
cd /d "%~dp0.."
python -m uvicorn apps.api.app.main:app --host 127.0.0.1 --port 8001 > "%~dp0..\logs\api.log" 2>&1
