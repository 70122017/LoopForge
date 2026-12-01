@echo off
set "PATH=C:\Program Files\nodejs;%PATH%"
cd /d "%~dp0..\apps\web"
call npm run dev -- --host 127.0.0.1 --strictPort > "%~dp0..\logs\vite.log" 2>&1
