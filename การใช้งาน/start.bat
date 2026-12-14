@echo off
REM Start the voice assistant. Not installed yet -> install first, then start.
cd /d "%~dp0.."
if not exist .venv\Scripts\pythonw.exe (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\install.ps1"
  if errorlevel 1 (
    pause
    exit /b 1
  )
)
start "" .venv\Scripts\pythonw.exe launcher.py
