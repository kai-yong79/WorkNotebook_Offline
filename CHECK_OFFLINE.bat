@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
if not exist "%~dp0runtime\python\python.exe" (
    echo Bundled Python is missing. Extract the entire notebook folder.
    if not defined WORKNOTEBOOK_CHECK_NO_PAUSE pause
    exit /b 1
)
"%~dp0runtime\python\python.exe" -X utf8 -B "%~dp0offline_check.py" %*
set "WORKNOTEBOOK_CHECK_EXIT=%ERRORLEVEL%"
if not defined WORKNOTEBOOK_CHECK_NO_PAUSE pause
exit /b %WORKNOTEBOOK_CHECK_EXIT%
