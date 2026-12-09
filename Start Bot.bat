@echo off
setlocal
cd /d "%~dp0"

if exist "%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe" set "PATH=%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static;%PATH%"
where ffmpeg >nul 2>nul
if errorlevel 1 (
    echo ERROR: FFmpeg was not found in PATH.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    if exist "..\Custom-Harness\.venv\Scripts\python.exe" (
        "..\Custom-Harness\.venv\Scripts\python.exe" -m venv .venv
    ) else (
        py -3.11 -m venv .venv
    )
)
if errorlevel 1 goto error

if not exist ".venv\.deps_installed" (
    call ".venv\Scripts\python.exe" -m pip install --upgrade pip
    if errorlevel 1 goto error
    call ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto error
    echo installed>".venv\.deps_installed"
)

call ".venv\Scripts\python.exe" harness.py
if errorlevel 1 pause
goto end

:error
echo Setup failed. Review the message above.
pause

:end
endlocal
