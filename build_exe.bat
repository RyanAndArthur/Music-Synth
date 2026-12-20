@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" "%~dp0build.py" %*
) else (
    python "%~dp0build.py" %*
)
set "RESULT=%ERRORLEVEL%"
echo.
pause
endlocal & exit /b %RESULT%
