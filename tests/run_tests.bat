@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "tests\run_tests.py" %*
) else (
  python "tests\run_tests.py" %*
)
set RC=%ERRORLEVEL%
echo.
if "%1"=="" pause
exit /b %RC%