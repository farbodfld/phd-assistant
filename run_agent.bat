@echo off
REM Keeps the PhD agent running all day.
REM Runs "phd serve", writes everything to data\logs\serve.log, and starts it again 60 seconds after it stops.
REM /stop in Telegram leaves data\logs\STOP: then this window closes instead of starting the agent again.
cd /d "%~dp0"
call .venv\Scripts\activate.bat
if not exist data\logs mkdir data\logs
if exist data\logs\STOP del data\logs\STOP
set PYTHONUNBUFFERED=1
set PYTHONIOENCODING=utf-8
:loop
echo ===== %date% %time% starting phd serve =====>> data\logs\serve.log
phd serve >> data\logs\serve.log 2>&1
if exist data\logs\STOP goto stopped
echo ===== %date% %time% phd serve stopped (code %errorlevel%), restarting in 60 seconds =====>> data\logs\serve.log
timeout /t 60 /nobreak > nul
goto loop
:stopped
del data\logs\STOP
echo ===== %date% %time% stopped from Telegram (/stop); run_agent.bat ends =====>> data\logs\serve.log
exit
