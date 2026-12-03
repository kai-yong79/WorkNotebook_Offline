@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
if not exist "%~dp0runtime\python\python.exe" (
    echo Bundled Python is missing. Extract the entire notebook folder and try again.
    pause
    exit /b 1
)
"%~dp0runtime\python\python.exe" -X utf8 -B "%~dp0launch.py" %*
if errorlevel 1 pause
