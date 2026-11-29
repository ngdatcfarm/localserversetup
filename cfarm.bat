@echo off
rem ==========================================
rem CFarm - Single Button Start/Stop Script
rem ==========================================
rem Usage:
rem   Run without args to START everything
rem   Run with "stop" argument to STOP all

setlocal enabledelayedexpansion

set "APP_DIR=E:\cfarm"
set "PYTHONPATH=%APP_DIR%"
set "LOG_DIR=%APP_DIR%\logs"
set "GUARDIAN_SCRIPT=%APP_DIR%\scripts\guardian.py"

if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"

echo.
echo =========================================
echo  CFarm Server Manager
echo =========================================
echo.

if "%~1"=="stop" goto STOP_SERVICES
if "%~1"=="restart" goto RESTART_SERVICES
if "%~1"=="status" goto SHOW_STATUS

:START_SERVICES
echo [1/4] Checking Docker...
docker info >nul 2>&1
if errorlevel 1 (
    echo   WARNING: Docker not running. Starting Docker Desktop...
    start "" "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    echo   Waiting 10s for Docker to start...
    timeout /t 10 /nobreak >nul
    docker info >nul 2>&1
    if errorlevel 1 (
        echo   ERROR: Docker failed to start. Please start manually.
        pause
        exit /b 1
    )
)

echo [2/4] Starting Docker containers (if not running)...
docker-compose up -d 2>nul
if errorlevel 1 (
    echo   WARNING: docker-compose not found or failed. Continuing anyway...
) else (
    echo   Waiting for database to be ready...
    set /a "_db_try=0"
    :WAIT_DB
    set /a "_db_try+=1"
    if !_db_try! gtr 40 (
        echo   WARNING: DB not ready after 40 attempts, continuing anyway...
        goto DB_DONE
    )
    docker exec cfarm-db pg_isready -U cfarm >nul 2>&1
    if errorlevel 1 (
        timeout /t 3 /nobreak >nul
        goto WAIT_DB
    )
    echo   Database is ready!
    :DB_DONE
)

echo [3/4] Stopping existing services on ports 8002, 8003, 2000...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8002 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8003 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :2000 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
timeout /t 2 /nobreak >nul

echo [4/4] Starting Guardian (process supervisor)...
echo.
call "%APP_DIR%\scripts\start_guardian.bat"
timeout /t 5 /nobreak >nul

echo.
echo =========================================
echo  All services started!
echo =========================================
echo.
echo   Main App:    http://localhost:8002
echo   Branding:   http://localhost:8003
echo   Tunnel:      https://doihong.io.vn
echo.
echo   To STOP all: %~nx0 stop
echo   To CHECK:    %~nx0 status
echo.
pause
goto :EOF

:STOP_SERVICES
echo Stopping all services...
echo.

echo [1/5] Stopping Guardian...
python "%APP_DIR%\scripts\guardian_control.py" stop >nul 2>&1
timeout /t 3 /nobreak >nul

echo [2/5] Force stopping any remaining processes...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8002 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8003 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :2000 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8443 ^| findstr LISTENING') do taskkill /PID %%a /F >nul 2>&1
REM Cloudflared giết theo tên. KHÔNG giết python.exe hàng loạt (quá rộng) -
REM python của cfarm được nhắm chính xác ở bước [3/5]-[4/5] bên dưới.
taskkill /F /IM cloudflared.exe >nul 2>&1

echo [3/5] Stopping watchdog (python running guardian_watchdog.py)...
REM WMIC đã bị gỡ khỏi Win11 build 26200 (lệnh cũ chết âm thầm) -> PowerShell CIM.
REM Tên process trên máy này là python3.12.exe / pythonw3.12.exe nên lọc 'python*'.
REM Chỉ kill process có CommandLine chứa guardian_watchdog.py - không đụng pythonw lạ (B7 fix).
REM for /f lồng powershell bị broken quoting của cmd (pipe/caret) -> xuất PID
REM ra file tạm rồi lặp trên file (đã test trên build 26200).
set "_wd_killed=0"
set "_WD_PIDFILE=%TEMP%\cfarm_wd_pids.txt"
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*guardian_watchdog.py*' } | ForEach-Object { $_.ProcessId }" > "%_WD_PIDFILE%" 2>nul
for /f "tokens=*" %%p in ('type "%_WD_PIDFILE%" 2^>nul') do (
    echo   Killing watchdog PID %%p
    taskkill /F /PID %%p >nul 2>&1
    set /a "_wd_killed+=1"
)
del "%_WD_PIDFILE%" >nul 2>&1
if !_wd_killed!==0 (
    echo   No watchdog process found
)

echo [4/5] Force stopping any python process that still references cfarm...
REM Belt-and-braces: kill any orphan python/pythonw whose CommandLine touches
REM cfarm paths. Prevents the next start_guardian from seeing a stale
REM port-bound process and looping.
set "_CF_PIDFILE=%TEMP%\cfarm_py_pids.txt"
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*cfarm*' } | ForEach-Object { $_.ProcessId }" > "%_CF_PIDFILE%" 2>nul
for /f "tokens=*" %%p in ('type "%_CF_PIDFILE%" 2^>nul') do taskkill /F /PID %%p >nul 2>&1
del "%_CF_PIDFILE%" >nul 2>&1

echo [5/5] Stopping Docker containers...
docker-compose down 2>nul

echo.
echo =========================================
echo  All services stopped!
echo =========================================
echo.
pause
goto :EOF

:RESTART_SERVICES
echo Restarting all services...
call :STOP_SERVICES >nul 2>&1
timeout /t 3 /nobreak >nul
goto :START_SERVICES

:SHOW_STATUS
echo.
python "%APP_DIR%\scripts\guardian_control.py" status
echo.
echo Press any key to exit...
pause >nul
goto :EOF