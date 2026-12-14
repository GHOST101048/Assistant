@echo off
REM Remove the voice assistant from this PC. Steps + Thai messages: ..\uninstall.ps1
setlocal
for %%I in ("%~dp0..") do set "APPDIR=%%~fI"
powershell -NoProfile -ExecutionPolicy Bypass -File "%APPDIR%\uninstall.ps1"
if errorlevel 1 (
  pause
  exit /b 1
)
pause
REM a running .bat can not delete its own folder: a separate hidden window does it after this one closes
REM (tried 3 times, in case a file is still held for a moment)
cd /d "%TEMP%"
start "" /min cmd /c "ping -n 3 127.0.0.1 >nul & if exist "%APPDIR%" rd /s /q "%APPDIR%" & ping -n 3 127.0.0.1 >nul & if exist "%APPDIR%" rd /s /q "%APPDIR%" & ping -n 3 127.0.0.1 >nul & if exist "%APPDIR%" rd /s /q "%APPDIR%""
exit /b 0
