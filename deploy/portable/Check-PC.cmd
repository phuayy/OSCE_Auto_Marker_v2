@echo off
rem OSCE AI Marker - list what this PC still needs. Changes nothing and needs
rem no administrator rights; send the result to whoever manages the PC.
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Prepare-PC.ps1" -CheckOnly
pause
