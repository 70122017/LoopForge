@echo off
set "PATH=C:\Users\Lenovo\AppData\Local\Programs\Python\Python311;C:\Users\Lenovo\AppData\Local\Programs\Python\Python311\Scripts;%PATH%"
cd /d "%~dp0.."
set "PYTHONPATH=%~dp0..\vendor-pkgs;%~dp0.."
python -m celery -A apps.worker.celery_app worker --loglevel=info --pool=solo --concurrency=1 > "%~dp0..\logs\worker.log" 2>&1
