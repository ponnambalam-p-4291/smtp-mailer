@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 webapp\server.py --open %*
  goto :end
)

where python >nul 2>nul
if %errorlevel%==0 (
  python webapp\server.py --open %*
  goto :end
)

echo Python 3 is required to run SMTP Mailer Web UI.
echo Install it from https://www.python.org/downloads/ and try again.
pause
exit /b 1

:end
if %errorlevel% neq 0 pause
