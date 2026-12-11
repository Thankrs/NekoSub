@echo off
chcp 65001 >nul
setlocal EnableExtensions
set "PYTHONUTF8=1"

cd /d "%~dp0"

echo ============================================================
echo   Gemini Subtitle Extractor ^& AI Translator - Launcher
echo ============================================================

set "PY_CMD="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
if %errorlevel%==0 (
    set "PY_CMD=py -3"
) else (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
    if %errorlevel%==0 (
        set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3.10+ not found.
    echo Please install Python 3.10+ from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment .venv ...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
)

echo [2/3] Checking Python dependencies ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo [INFO] Retrying pip install with verbose output ...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo [INFO] ffmpeg not found in PATH; the app will scan WinGet/Scoop paths on startup.
    echo        If missing, run: winget install Gyan.FFmpeg
)

if /i "%~1"=="--check" (
    echo [OK] Pre-flight check passed.
    exit /b 0
)

echo [3/3] Starting server and opening http://127.0.0.1:8000 ...
start "" cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
if errorlevel 1 (
    echo [ERROR] Server exited with an error.
    pause
)

endlocal
