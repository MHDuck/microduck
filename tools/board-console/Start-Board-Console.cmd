@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start-Board-Console.ps1"
if errorlevel 1 (
    echo.
    echo Setup or startup failed. See the error above and logs in:
    echo "%LOCALAPPDATA%\MicroDuckBoardConsoleMaster"
    pause
    exit /b 1
)
