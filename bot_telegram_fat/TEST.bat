@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel%==0 (
  py -3 server.py --self-test
) else (
  python server.py --self-test
)
pause
