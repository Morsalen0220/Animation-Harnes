@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PID_FILE=logs\harness.pid"
if not exist "%PID_FILE%" (
    echo Animation Harness is not running ^(no PID lock file found^).
    pause
    exit /b 0
)

set /p HARNESS_PID=<"%PID_FILE%"
if not defined HARNESS_PID (
    del /f /q "%PID_FILE%" >nul 2>nul
    echo Cleaned empty PID lock file.
    pause
    exit /b 0
)

tasklist /FI "PID eq %HARNESS_PID%" /FO CSV /NH | findstr /I "\"%HARNESS_PID%\"" >nul 2>nul
if errorlevel 1 (
    del /f /q "%PID_FILE%" >nul 2>nul
    echo Removed stale PID lock ^(%HARNESS_PID%^).
) else (
    echo Stopping Animation Harness ^(PID %HARNESS_PID%^)...
    taskkill /PID %HARNESS_PID% /T /F >nul 2>nul
    del /f /q "%PID_FILE%" >nul 2>nul
    echo Animation Harness stopped.
)
pause
endlocal
