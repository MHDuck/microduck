@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Update-MicroDuck.ps1" -Quick
set "update_exit=%ERRORLEVEL%"
echo.
pause
exit /b %update_exit%
