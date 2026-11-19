@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
if not exist ".venv\Scripts\python.exe" (
    py -3.12 -m venv .venv
    if errorlevel 1 goto :failed
    .venv\Scripts\python.exe -m pip install -r requirements.txt
    if errorlevel 1 goto :failed
)
.venv\Scripts\python.exe run_app.py %*
if errorlevel 1 goto :failed
exit /b 0
:failed
echo.
echo Startup failed. Install Python 3.12 and check the error above.
pause
exit /b 1
