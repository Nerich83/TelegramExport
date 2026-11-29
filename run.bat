@echo off
setlocal EnableExtensions
cd /d "%~dp0"

rem Launcher for tg_export. Double-click opens the interactive menu.
rem With arguments they are passed to tg_export.py:
rem   run.bat login
rem   run.bat chats
rem   run.bat export --chat @sysblok --format jsonl,xlsx
rem   run.bat state

set "PY=%~dp0.venv\Scripts\python.exe"
set "SCRIPT=%~dp0tg_export.py"

if not exist "%SCRIPT%" (
    echo Error: tg_export.py not found next to run.bat
    pause
    exit /b 1
)

if not exist "%PY%" (
    echo First run: creating virtual environment...
    where python >nul 2>nul
    if errorlevel 1 (
        echo Python 3.9+ not found in PATH. Install Python and run again.
        pause
        exit /b 1
    )
    python -m venv "%~dp0.venv"
    if errorlevel 1 (
        echo Failed to create .venv
        pause
        exit /b 1
    )
    echo Installing dependencies...
    "%PY%" -m pip install --disable-pip-version-check -q -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo Failed to install dependencies.
        pause
        exit /b 1
    )
)

if not exist "%~dp0.env" (
    echo Info: .env not found. Built-in Telegram Desktop keys will be used.
    echo To set your own keys, copy env.example to .env and fill TG_API_ID/TG_API_HASH.
    echo.
)

if "%~1"=="" goto run_menu
"%PY%" "%SCRIPT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%

:run_menu
"%PY%" "%SCRIPT%" menu
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
