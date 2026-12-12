@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] Python virtual environment not found at .venv\Scripts\python.exe
    echo Please create it and install dependencies:
    echo   python -m venv .venv
    echo   .venv\Scripts\pip.exe install -r requirements.txt
    pause
    exit /b 1
)

".venv\Scripts\python.exe" main.py %*
set EXIT_CODE=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %EXIT_CODE%
