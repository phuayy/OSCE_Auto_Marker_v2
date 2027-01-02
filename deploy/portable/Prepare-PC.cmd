@echo off
rem OSCE AI Marker - one-time PC preparation. An administrator runs this ONCE;
rem afterwards every user starts the app with Start.cmd, no admin needed.
rem Double-click: asks for administrator rights, then does every admin step.
rem Extra steps can be added from a command prompt, for example:
rem   Prepare-PC.cmd -Everything
rem   Prepare-PC.cmd -StartAtBoot -KeepAwake -NvidiaDriverInstaller D:\driver.exe
setlocal
net session >nul 2>&1
if errorlevel 1 (
  echo Asking for administrator rights...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%*' -Verb RunAs"
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Prepare-PC.ps1" %*
pause
