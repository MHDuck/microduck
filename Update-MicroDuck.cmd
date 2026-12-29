@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\factory-update\Update-MicroDuck.ps1" -AppTest
set "update_exit=%ERRORLEVEL%"
echo.
pause
exit /b %update_exit%
