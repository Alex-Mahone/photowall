@echo off
chcp 65001 >nul
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  set "PY=python"
)
"%PY%" "tests\run_tests.py" %*
if errorlevel 1 (
  echo.
  echo [未通过] 有新增失败，先修再提交。完整原因见 tests\report\report.html
  exit /b 1
)
echo.
echo [通过] 没有新增失败，可以提交。
exit /b 0