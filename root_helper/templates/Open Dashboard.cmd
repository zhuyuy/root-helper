@echo off
setlocal
if exist "%~dp0.runtime\Scripts\python.exe" (
    "%~dp0.runtime\Scripts\python.exe" -I -m root_helper --home "%~dp0." serve --background --open
) else (
    root-helper --home "%~dp0." serve --background --open
)
set "dashboard_exit=%errorlevel%"
if not "%dashboard_exit%"=="0" pause
exit /b %dashboard_exit%
