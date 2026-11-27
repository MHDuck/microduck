@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "board=radxa@radxa.local"
if not "%~1"=="" set "board=%~1"
set "result=1"
where.exe scp.exe >nul 2>&1
if errorlevel 1 (
    echo Windows OpenSSH Client ^(scp.exe^) is required.
    goto finish
)
pushd "%~dp0" || goto finish
if not exist "logs\" mkdir "logs"
if not exist "logs\" goto leave
scp.exe -o ConnectTimeout=8 "%board%:log/walk-testlog-*.jsonl" "logs/."
if errorlevel 1 (
    echo Download failed. Check the SSH address and that the Walk recording has been saved.
    goto leave
)
echo Logs saved in "%CD%\logs".
set "result=0"
:leave
popd
:finish
if "%~1"=="" pause
exit /b %result%
