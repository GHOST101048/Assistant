@echo off
REM Start the assistant by itself when Windows starts (a Startup shortcut). uninstall.bat removes it.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\install_startup.ps1"
pause
