@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ROOT=%~dp0"
set "WV=Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
call :check_runtime
if not errorlevel 1 goto run
echo This application requires Microsoft Edge WebView2 Runtime.
choice /C YN /N /M "Install WebView2 from the bundled Microsoft offline installer? [Y/N] "
if errorlevel 2 exit /b 1
if not exist "%ROOT%WebView2\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" goto missing
start "" /wait "%ROOT%WebView2\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" /silent /install
call :check_runtime
if errorlevel 1 goto missing

:run
if not exist "%ROOT%ChaoxingDesktop-Graphite-Full.exe" goto missing_exe
pushd "%ROOT%" || exit /b 1
start "" "%ROOT%ChaoxingDesktop-Graphite-Full.exe"
set "rc=%errorlevel%"
popd
exit /b %rc%

:missing_exe
echo Missing executable: "%ROOT%ChaoxingDesktop-Graphite-Full.exe"
pause
exit /b 1

:missing
echo WebView2 Runtime is not available. Please run WebView2\MicrosoftEdgeWebView2RuntimeInstallerX64.exe and try again.
pause
exit /b 1

:check_runtime
for %%H in (HKCU HKLM) do (
  for /f "tokens=3" %%V in ('reg query "%%H\%WV%" /v pv /reg:32 2^>nul ^| findstr /i REG_SZ') do (
    if not "%%V"=="0.0.0.0" exit /b 0
  )
)
exit /b 1
