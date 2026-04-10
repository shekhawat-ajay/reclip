@echo off
setlocal
cd /d "%~dp0"

REM Check prerequisites
set "missing="

python --version >nul 2>&1
if %errorlevel% neq 0 (
    set "missing=%missing% python"
)

yt-dlp --version >nul 2>&1
if %errorlevel% neq 0 (
    set "missing=%missing% yt-dlp"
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

REM Set up venv and install Python deps
if not exist "venv\" (
    echo Setting up virtual environment...
    python -m venv venv
    call "venv\Scripts\activate.bat"
    pip install -q flask yt-dlp waitress
) else (
    call "venv\Scripts\activate.bat"
)

if "%PORT%"=="" set PORT=8899

REM Multi-port support: set PORT=8899,8900 to run on multiple ports

echo.
echo   ReClip is running at http://localhost:%PORT%
echo.
python app.py
