@echo off
rem OSCE AI Marker - start the app. Close this window to stop it.
rem Start.cmd /server opens no browser and never waits for a key: the way the
rem "start when Windows starts" task (Prepare-PC.ps1 -StartAtBoot) runs it.
setlocal
set "SERVER="
if /i "%~1"=="/server" set "SERVER=1"
set "BUNDLE=%~dp0"
set "BUNDLE=%BUNDLE:~0,-1%"
set "PY=%BUNDLE%\app\.venv\Scripts\python.exe"

if not exist "%PY%" (
  echo Not installed yet. Double-click Install.cmd first.
  if not defined SERVER pause
  exit /b 1
)

rem The bundled ffmpeg, wherever this folder now lives. Environment variables
rem win over app\.env, so moving the folder never leaves a stale path behind.
set "PATH=%BUNDLE%\tools\ffmpeg\bin;%PATH%"
set "FFMPEG_BIN=%BUNDLE%\tools\ffmpeg\bin\ffmpeg.exe"
set "FFPROBE_BIN=%BUNDLE%\tools\ffmpeg\bin\ffprobe.exe"
rem Speech models live in this folder, so every Windows account on this PC
rem (and the start-at-boot task) shares one download instead of 3 GB each.
if not defined HF_HOME set "HF_HOME=%BUNDLE%\models"
rem One process serves both the web page and the API, on this PC only.
set "SERVE_FRONTEND=true"
rem No NVIDIA driver on this PC: transcribe on the CPU (slower, but it works).
where nvidia-smi >nul 2>nul || set "WHISPERX_DEVICE=cpu"

cd /d "%BUNDLE%\app"
echo Starting OSCE AI Marker. The browser opens at http://127.0.0.1:8787 in a few seconds.
if not defined SERVER start "" /b cmd /c "timeout /t 12 /nobreak >nul & start http://127.0.0.1:8787/"
"%PY%" scripts\run_api.py
if not defined SERVER pause
