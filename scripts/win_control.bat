@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "STACK_PS1=%SCRIPT_DIR%win_stack.ps1"

if not "%~1"=="" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "%STACK_PS1%" %*
    exit /b %errorlevel%
)

:menu
echo.
echo ============================================================
echo   wchat-hermes-plugins - Windows One-Click Control Panel
echo ============================================================
echo   [1] Start ALL      (Bridge Core + Hermes Gateway)
echo   [2] Stop ALL       (Hermes Gateway + Bridge Core)
echo   [3] Restart ALL    (Stop then Start both services)
echo   ----------------------------------------------------------
echo   [4] Start Bridge Core only      (127.0.0.1:18790)
echo   [5] Stop Bridge Core only
echo   [6] Restart Bridge Core only
echo   ----------------------------------------------------------
echo   [7] Start Hermes Gateway only
echo   [8] Stop Hermes Gateway only
echo   [9] Restart Hermes Gateway only
echo   ----------------------------------------------------------
echo   [S] Status (all services)
echo   [D] Doctor (environment check)
echo   [0] Exit
echo ============================================================
set "choice="
set /p "choice=Select action: "

if /i "%choice%"=="1" call :run start all & goto :menu
if /i "%choice%"=="2" call :run stop all & goto :menu
if /i "%choice%"=="3" call :run restart all & goto :menu
if /i "%choice%"=="4" call :run start bridge & goto :menu
if /i "%choice%"=="5" call :run stop bridge & goto :menu
if /i "%choice%"=="6" call :run restart bridge & goto :menu
if /i "%choice%"=="7" call :run start hermes & goto :menu
if /i "%choice%"=="8" call :run stop hermes & goto :menu
if /i "%choice%"=="9" call :run restart hermes & goto :menu
if /i "%choice%"=="S" call :run status all & goto :menu
if /i "%choice%"=="D" call :run doctor & goto :menu
if /i "%choice%"=="0" exit /b 0

echo Invalid selection: %choice%
goto :menu

:run
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%STACK_PS1%" %*
echo.
pause
exit /b %errorlevel%
