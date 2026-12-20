@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
set "PY="
python --version >nul 2>nul
if not errorlevel 1 set "PY=python"
if not defined PY if exist "C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY (
  echo Python not found. Please install Python 3 first.
  pause
  exit /b 1
)
:run
"%PY%" hubd.py restart --open
if errorlevel 1 (
  echo.
  pause
) else (
  timeout /t 6 >nul
)
