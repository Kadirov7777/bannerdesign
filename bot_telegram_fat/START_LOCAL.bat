@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
  start "" "http://127.0.0.1:8790/admin"
  py -3 server.py
) else (
  start "" "http://127.0.0.1:8790/admin"
  python server.py
)
pause
