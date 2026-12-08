@echo off
setlocal EnableExtensions EnableDelayedExpansion

title CxKitty Full Service
cd /d "%~dp0"

set "WEBUI_HOST=127.0.0.1"
set "WEBUI_PORT=8765"
if not "%~1"=="" set "WEBUI_PORT=%~1"
set "WEBUI_URL=http://%WEBUI_HOST%:%WEBUI_PORT%"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

echo.
echo  CxKitty Full Service
echo  URL: %WEBUI_URL%
echo  Components: Web UI + API + Account/Config + Job Scheduler
echo  Workers: started on demand after jobs are submitted in Web UI
echo  Press Ctrl+C in this window to stop all managed services
echo.

set "MISSING_FILE="
for %%F in (
    "webui.py"
    "main.py"
    "course_runner.py"
    "config.py"
    "config.yml"
    "webui\index.html"
    "webui\app.js"
    "webui\styles.css"
) do (
    if not exist "%~dp0%%~F" (
        echo [ERROR] Missing project file: %%~F
        set "MISSING_FILE=1"
    )
)
if defined MISSING_FILE (
    echo [ERROR] Project files are incomplete.
    echo.
    pause
    exit /b 1
)

rem Open the existing service instead of occupying the port twice.
powershell -NoProfile -Command "try { $r = Invoke-RestMethod -Uri '%WEBUI_URL%/api/health' -TimeoutSec 1; if ($r.ok) { exit 0 } } catch {}; exit 1" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] CxKitty is already running. Opening the browser...
    start "" "%WEBUI_URL%"
    exit /b 0
)

rem Check dependencies for both Web UI and course workers.
set "PYTHON_CHECK=import yaml, requests, rich, bs4, Crypto, yarl, cv2, numpy, dataclasses_json, jsonpath, openai, qrcode, lxml"

rem Prefer .venv, then Poetry, then the system Python.
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "%PYTHON_CHECK%" >nul 2>&1
    if not errorlevel 1 (
        echo [START] Using project environment: .venv
        "%~dp0.venv\Scripts\python.exe" -u webui.py --host "%WEBUI_HOST%" --port "%WEBUI_PORT%" --open
        set "WEBUI_EXIT_CODE=!ERRORLEVEL!"
        echo.
        if "!WEBUI_EXIT_CODE!"=="0" (
            echo CxKitty has stopped.
        ) else (
            echo [ERROR] CxKitty failed or stopped unexpectedly. Exit code: !WEBUI_EXIT_CODE!
            echo If a module is missing, run: poetry install
        )
        pause
        exit /b !WEBUI_EXIT_CODE!
    )
    echo [SKIP] .venv does not contain all project dependencies.
)

where poetry >nul 2>&1
if not errorlevel 1 (
    poetry run python -c "%PYTHON_CHECK%" >nul 2>&1
    if not errorlevel 1 (
        echo [START] Using Poetry environment
        poetry run python -u webui.py --host "%WEBUI_HOST%" --port "%WEBUI_PORT%" --open
        set "WEBUI_EXIT_CODE=!ERRORLEVEL!"
        echo.
        if "!WEBUI_EXIT_CODE!"=="0" (
            echo CxKitty has stopped.
        ) else (
            echo [ERROR] CxKitty failed or stopped unexpectedly. Exit code: !WEBUI_EXIT_CODE!
            echo If a module is missing, run: poetry install
        )
        pause
        exit /b !WEBUI_EXIT_CODE!
    )
    echo [SKIP] Poetry environment is missing or incomplete. Run: poetry install
)

where python >nul 2>&1
if not errorlevel 1 (
    python -c "%PYTHON_CHECK%" >nul 2>&1
    if not errorlevel 1 (
        echo [START] Using system Python
        python -u webui.py --host "%WEBUI_HOST%" --port "%WEBUI_PORT%" --open
        set "WEBUI_EXIT_CODE=!ERRORLEVEL!"
        echo.
        if "!WEBUI_EXIT_CODE!"=="0" (
            echo CxKitty has stopped.
        ) else (
            echo [ERROR] CxKitty failed or stopped unexpectedly. Exit code: !WEBUI_EXIT_CODE!
            echo If a module is missing, run: poetry install
        )
        pause
        exit /b !WEBUI_EXIT_CODE!
    )
    echo [SKIP] System Python does not contain all project dependencies.
)

echo [ERROR] No Python environment contains all project dependencies.
echo Run this command first: poetry install
echo.
pause
exit /b 1
