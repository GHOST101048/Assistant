@echo off
REM Install (first time only). Steps + Thai messages: ..\install.ps1 (this file stays ASCII:
REM cmd misreads Thai text inside .bat files).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\install.ps1"
pause
