@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

call :refresh_path
where ffmpeg >nul 2>nul
if errorlevel 1 (
    where winget >nul 2>nul
    if errorlevel 1 goto missing_winget
    echo FFmpeg is missing. Installing it with WinGet...
    winget install --id Gyan.FFmpeg --exact --scope user --accept-package-agreements --accept-source-agreements
    if errorlevel 1 goto error
    call :refresh_path
    where ffmpeg >nul 2>nul
    if errorlevel 1 goto missing_ffmpeg
)

if not exist ".venv\Scripts\python.exe" (
    set "BOOTSTRAP_PY="
    if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "BOOTSTRAP_PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    if not defined BOOTSTRAP_PY if exist "..\Custom-Harness\.venv\Scripts\python.exe" set "BOOTSTRAP_PY=%~dp0..\Custom-Harness\.venv\Scripts\python.exe"
    if not defined BOOTSTRAP_PY (
        py -3.11 --version >nul 2>nul
        if errorlevel 1 (
            where winget >nul 2>nul
            if errorlevel 1 goto missing_winget
            echo Python 3.11 is missing. Installing it with WinGet...
            winget install --id Python.Python.3.11 --exact --scope user --accept-package-agreements --accept-source-agreements
            if errorlevel 1 goto error
        )
        if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "BOOTSTRAP_PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    )
    if defined BOOTSTRAP_PY (
        "!BOOTSTRAP_PY!" -m venv .venv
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
if not exist ".venv\.browser_installed" (
    echo Installing Playwright Chromium for HTML rendering...
    call ".venv\Scripts\python.exe" -m playwright install chromium
    if errorlevel 1 goto error
    echo installed>".venv\.browser_installed"
)

call ".venv\Scripts\python.exe" harness.py
if errorlevel 1 pause
goto end

:refresh_path
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links" set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
if exist "%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe" set "PATH=%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static;%PATH%"
exit /b 0

:missing_winget
echo ERROR: WinGet is unavailable. Install Python 3.11 and FFmpeg, then run Start Bot.bat again.
pause
exit /b 1

:missing_ffmpeg
echo ERROR: FFmpeg installation completed but ffmpeg.exe was not found on PATH.
pause
exit /b 1

:error
echo Setup failed. Review the message above.
pause

:end
endlocal
