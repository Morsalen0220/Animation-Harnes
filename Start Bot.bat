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
    call :find_python
    if not defined BOOTSTRAP_PY (
        where winget >nul 2>nul
        if errorlevel 1 goto missing_winget
        echo Python 3.11 is missing. Installing it with WinGet...
        winget install --id Python.Python.3.11 --exact --scope user --accept-package-agreements --accept-source-agreements
        if errorlevel 1 goto error
        call :refresh_path
        call :find_python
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

:find_python
for %%V in (Python311 Python312 Python310) do (
    if not defined BOOTSTRAP_PY if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" (
        set "BOOTSTRAP_PY=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
    )
)
if not defined BOOTSTRAP_PY (
    for %%A in (-3.11 -3.12 -3.10 -3) do (
        if not defined BOOTSTRAP_PY (
            py %%A -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 13) else 1)" >nul 2>nul
            if not errorlevel 1 (
                for /f "delims=" %%P in ('py %%A -c "import sys; print(sys.executable)"') do set "BOOTSTRAP_PY=%%P"
            )
        )
    )
)
if not defined BOOTSTRAP_PY (
    python -c "import sys; raise SystemExit(0 if (3, 10) <= sys.version_info < (3, 13) else 1)" >nul 2>nul
    if not errorlevel 1 (
        for /f "delims=" %%P in ('python -c "import sys; print(sys.executable)"') do set "BOOTSTRAP_PY=%%P"
    )
)
if not defined BOOTSTRAP_PY if exist "..\Custom-Harness\.venv\Scripts\python.exe" (
    set "BOOTSTRAP_PY=%~dp0..\Custom-Harness\.venv\Scripts\python.exe"
)
exit /b 0

:refresh_path
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links" set "PATH=%LOCALAPPDATA%\Microsoft\WinGet\Links;%PATH%"
for /d %%D in ("%LOCALAPPDATA%\Microsoft\WinGet\Packages\Gyan.FFmpeg*") do (
    for /d %%B in ("%%~fD\ffmpeg-*\bin") do set "PATH=%%~fB;%PATH%"
)
if exist "%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static\ffmpeg.exe" set "PATH=%LOCALAPPDATA%\Programs\h2video-h2vid\resources\app.asar.unpacked\node_modules\ffmpeg-static;%PATH%"
exit /b 0

:missing_winget
echo ERROR: WinGet is unavailable. Install Python 3.11 ^(e.g. 3.11.9^) and FFmpeg, then run Start Bot.bat again.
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
