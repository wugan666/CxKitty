@echo off
setlocal EnableExtensions EnableDelayedExpansion

title CxKitty Portable
cd /d "%~dp0"

set "WEBUI_HOST=127.0.0.1"
set "WEBUI_PORT=8765"
if not "%~1"=="" set "WEBUI_PORT=%~1"
set "WEBUI_URL=http://%WEBUI_HOST%:%WEBUI_PORT%"

if not exist "%~dp0webui.py" (
    echo [ERROR] webui.py is missing. Extract the complete ZIP first.
    pause
    exit /b 1
)
if not exist "%~dp0requirements.txt" (
    echo [ERROR] requirements.txt is missing.
    pause
    exit /b 1
)

powershell -NoProfile -Command "try { $r = Invoke-RestMethod -Uri '%WEBUI_URL%/api/health' -TimeoutSec 1; if ($r.ok) { exit 0 } } catch {}; exit 1" >nul 2>&1
if not errorlevel 1 (
    echo [INFO] CxKitty is already running. Opening the browser...
    start "" "%WEBUI_URL%"
    exit /b 0
)

echo.
echo  CxKitty Python Edition
echo  URL: %WEBUI_URL%
echo  Press Ctrl+C in this window to stop WebUI and managed workers.
echo.

if not exist "%~dp0.venv\Scripts\python.exe" (
    set "PYTHON_BOOT="
    py -3.11 -c "import sys" >nul 2>&1
    if not errorlevel 1 set "PYTHON_BOOT=py -3.11"
    if not defined PYTHON_BOOT (
        py -3.10 -c "import sys" >nul 2>&1
        if not errorlevel 1 set "PYTHON_BOOT=py -3.10"
    )
    if not defined PYTHON_BOOT (
        python -c "import sys" >nul 2>&1
        if not errorlevel 1 set "PYTHON_BOOT=python"
    )
    if not defined PYTHON_BOOT (
        echo [ERROR] Python 3.10 or 3.11 was not found.
        echo Install Python and enable "Add Python to PATH", then retry.
        pause
        exit /b 1
    )
    echo [SETUP] Creating isolated environment with !PYTHON_BOOT! ...
    !PYTHON_BOOT! -m venv "%~dp0.venv"
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
)

set "VENV_PYTHON=%~dp0.venv\Scripts\python.exe"
"%VENV_PYTHON%" -c "import yaml,requests,rich,bs4,Crypto,yarl,cv2,ddddocr,openai" >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Installing dependencies. The first run may take several minutes...
    "%VENV_PYTHON%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [ERROR] Dependency installation failed. Check the network and retry.
        pause
        exit /b 1
    )
)

"%VENV_PYTHON%" -u webui.py --host "%WEBUI_HOST%" --port "%WEBUI_PORT%" --open
set "EXIT_CODE=%ERRORLEVEL%"

echo.
if "%EXIT_CODE%"=="0" (
    echo CxKitty has stopped.
) else (
    echo [ERROR] CxKitty exited with code %EXIT_CODE%.
)
pause
exit /b %EXIT_CODE%
