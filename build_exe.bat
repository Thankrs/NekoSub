@echo off
setlocal EnableExtensions

cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv not found. Please run start.bat once to create .venv first.
    pause
    exit /b 1
)

echo [1/2] Installing / verifying build dependencies ...
".venv\Scripts\python.exe" -m pip install -r requirements.txt --quiet
if errorlevel 1 (
    echo [ERROR] Failed to install requirements.
    pause
    exit /b 1
)

echo [2/2] Building desktop EXE with PyInstaller ...
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean nekosub.spec
if errorlevel 1 (
    echo [ERROR] PyInstaller build failed.
    pause
    exit /b 1
)

echo [OK] PyInstaller build complete. Check the dist\ folder.
endlocal
