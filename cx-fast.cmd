@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="
chcp 65001 >nul
title Chaoxing Helper (Native Plan A)

set "APP_DIR=%~dp0"
set "NATIVE_BIN=%APP_DIR%native\target\release\cx-native.exe"
if not exist "%NATIVE_BIN%" (
  echo [ERROR] Missing native binary: "%NATIVE_BIN%"
  echo [HINT] Run cargo build --release in native\, or use cx.cmd directly.
  pause
  exit /b 1
)

if not "%~1"=="" goto :cli
cd /d "%APP_DIR%"
"%NATIVE_BIN%" -c "%APP_DIR%config.ini" menu
set "result=%errorlevel%"
echo.
pause
exit /b %result%

:cli
"%NATIVE_BIN%" %*
exit /b %errorlevel%
