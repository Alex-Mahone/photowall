@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" "tests\run_tests.py" --open %*
) else (
  python "tests\run_tests.py" --open %*
)
set RC=%ERRORLEVEL%
echo.
if "%1"=="" pause
exit /b %RC%