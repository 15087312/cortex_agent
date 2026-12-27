@echo off
REM Cortex Agent - Windows 一键启动（Qt 桌面客户端）
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0.."

set "PYTHON="
set "PYTHON_ARGS="
if exist ".venv311\Scripts\python.exe" set "PYTHON=%CD%\.venv311\Scripts\python.exe"
if not defined PYTHON if exist ".venv\Scripts\python.exe" set "PYTHON=%CD%\.venv\Scripts\python.exe"
if not defined PYTHON if exist "venv\Scripts\python.exe" set "PYTHON=%CD%\venv\Scripts\python.exe"
if not defined PYTHON (
    where python >nul 2>&1
    if not errorlevel 1 set "PYTHON=python"
)
if not defined PYTHON (
    where py >nul 2>&1
    if not errorlevel 1 (
        set "PYTHON=py"
        set "PYTHON_ARGS=-3"
    )
)
if not defined PYTHON (
    echo [ERR] 未找到 python，请先安装并加入 PATH 或创建 .venv311
    pause
    exit /b 1
)

echo        Python: "!PYTHON!" !PYTHON_ARGS!

REM 如需测试跳过视觉模型加载，可在启动前手动设置 VISION_BACKEND=mock
if defined VISION_BACKEND echo        VISION_BACKEND=!VISION_BACKEND!

REM ---- 健康检查（优先 curl.exe，缺失时回退 PowerShell）----
set "HAS_CURL=0"
where curl.exe >nul 2>&1
if not errorlevel 1 set "HAS_CURL=1"

REM ---- 检查/启动后端 API :8080 ----
call :check_backend
if not errorlevel 1 goto backend_already

echo [..] 启动后端 API 服务 ^(端口 8080^)...
start "cortex-backend" /min "!PYTHON!" !PYTHON_ARGS! -m uvicorn api.main:app --host 127.0.0.1 --port 8080 --log-level warning
echo       ^（首次启动需加载感知/视觉/embedding，可能需 1~2 分钟）
set /a tries=0
:wait_backend
set /a tries+=1
if !tries! GEQ 120 goto backend_timeout
timeout /t 1 /nobreak >nul
call :check_backend
if errorlevel 1 goto wait_backend
echo [OK] 后端已启动 ^(!tries!s^)
goto backend_ok

:backend_already
echo [OK] 后端服务已在运行
goto backend_ok

:backend_timeout
echo [ERR] 后端启动超时 ^(120s^)。若视觉模型加载过慢，可在 ~\.cortex\settings.json 设 VISION_BACKEND=mock
pause
exit /b 1

:backend_ok
REM ---- 启动前端代理 :8765 ----
echo [..] 启动前端服务 ^(server.py^)...
start "cortex-front" /min "!PYTHON!" !PYTHON_ARGS! "%~dp0server.py"
timeout /t 1 /nobreak >nul

REM ---- 启动 Qt 桌面客户端 ----
echo [..] 打开窗口...
"!PYTHON!" !PYTHON_ARGS! "%~dp0main.py"

endlocal
exit /b 0

:check_backend
if "%HAS_CURL%"=="1" (
    curl.exe -sf http://127.0.0.1:8080/health >nul 2>&1
    exit /b !errorlevel!
)
powershell -NoProfile -NonInteractive -Command "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 http://127.0.0.1:8080/health; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1" >nul 2>&1
exit /b !errorlevel!
