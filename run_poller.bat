@echo off
title KP-HR ZKTeco Poller
cd /d "%~dp0"

:loop
echo [%date% %time%] Starting poller...
venv\Scripts\python.exe zk_poller.py
echo [%date% %time%] Poller stopped. Restarting in 10 seconds...
timeout /t 10 /nobreak
goto loop
