@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Install Python 3.10+ and add it to PATH.
  pause
  exit /b 1
)
if not exist "config.ini" (
  echo [ERROR] config.ini not found.
  pause
  exit /b 1
)
python main.py -c config.ini --exam-only
echo.
pause
