@echo off
setlocal
cd /d "%~dp0"

REM Check prerequisites
set "missing="

python --version >nul 2>&1
if %errorlevel% neq 0 (
    set "missing=%missing% python"
)


ffmpeg -version >nul 2>&1
if %errorlevel% neq 0 (
    set "missing=%missing% ffmpeg"
)

if defined missing (
    echo Missing required tools:%missing%
    echo Please install them.
    exit /b 1
)

REM Set up venv if it does not exist
if not exist "venv\Scripts\python.exe" (
    echo Setting up virtual environment...
    python -m venv venv
)

echo Installing dependencies in virtual environment...
"%~dp0venv\Scripts\python.exe" -m pip install -q -r requirements.txt

if "%PORT%"=="" set PORT=8899

REM Multi-port support: set PORT=8899,8900 to run on multiple ports

echo.
echo   ReClip is running at http://localhost:%PORT%
echo.
"%~dp0venv\Scripts\python.exe" app.py

