@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw "%~dp0bridge.py"
  exit /b 0
)
where python >nul 2>nul
if %errorlevel%==0 (
  start "" python "%~dp0bridge.py"
  exit /b 0
)
echo 未检测到 Python 3，请先安装 Python 3 后再运行本脚本。
pause
