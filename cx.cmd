@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 65001 >nul
title Chaoxing Helper

set "APP_DIR=%~dp0"
set "PY_BIN=%APP_DIR%runtime\python.exe"
if not exist "%PY_BIN%" (
  echo [ERROR] Missing runtime: "%PY_BIN%"
  pause
  exit /b 1
)

set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

if not "%~1"=="" goto :cli
cd /d "%APP_DIR%"
"%PY_BIN%" -u -B "%APP_DIR%main.py" -c "%APP_DIR%config.ini" menu
set "result=%errorlevel%"
echo.
pause
exit /b %result%

:cli
"%PY_BIN%" -u -B "%APP_DIR%main.py" %*
exit /b %errorlevel%
