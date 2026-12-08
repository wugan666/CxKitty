@echo off
setlocal EnableExtensions EnableDelayedExpansion

title Build CxKitty Python Bundle
cd /d "%~dp0"

echo.
echo  CxKitty Safe Python Bundle Builder
echo  Recipients need Python 3.10 or 3.11 and internet access on first run.
echo  Sessions, faces, logs, exports and browser artifacts are never copied.
echo.

for %%F in (config.py config.portable.yml dialog.py logger.py main.py requirements.txt runtime_progress.py utils.py webui.py LICENSE README.md) do (
    if not exist "%%F" (
        echo [ERROR] Missing package input: %%F
        pause
        exit /b 1
    )
)

if not exist "portable_assets\start_cxkitty.cmd" (
    echo [ERROR] Missing portable startup script.
    pause
    exit /b 1
)

for /f %%T in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "BUILD_TAG=%%T"
set "DIST_ROOT=%CD%\dist\staging-!BUILD_TAG!\CxKitty-Python"
if exist "!DIST_ROOT!" (
    echo [ERROR] !DIST_ROOT! already exists.
    echo Rename or remove that generated folder, then run this builder again.
    pause
    exit /b 2
)

mkdir "!DIST_ROOT!"
if errorlevel 1 (
    echo [ERROR] Failed to create staging directory.
    pause
    exit /b 1
)

for %%F in (config.py dialog.py logger.py main.py requirements.txt runtime_progress.py utils.py webui.py pyproject.toml poetry.lock LICENSE README.md) do (
    if exist "%%F" copy /y "%%F" "!DIST_ROOT!\%%F" >nul
)
copy /y "config.portable.yml" "!DIST_ROOT!\config.yml" >nul
copy /y "config.portable.yml" "!DIST_ROOT!\config.default.yml" >nul
copy /y "portable_assets\start_cxkitty.cmd" "!DIST_ROOT!\start_cxkitty.cmd" >nul
copy /y "portable_assets\使用说明.txt" "!DIST_ROOT!\使用说明.txt" >nul

robocopy "cxapi" "!DIST_ROOT!\cxapi" *.py /S /NFL /NDL /NJH /NJS /NC /NS >nul
robocopy "resolver" "!DIST_ROOT!\resolver" *.py /S /NFL /NDL /NJH /NJS /NC /NS >nul
if not exist "!DIST_ROOT!\webui" mkdir "!DIST_ROOT!\webui"
copy /y "webui\index.html" "!DIST_ROOT!\webui\index.html" >nul
copy /y "webui\app.js" "!DIST_ROOT!\webui\app.js" >nul
copy /y "webui\styles.css" "!DIST_ROOT!\webui\styles.css" >nul

for %%D in (session logs export faces) do if not exist "!DIST_ROOT!\%%D" mkdir "!DIST_ROOT!\%%D"

set "ZIP_PATH=%CD%\dist\CxKitty-Python-!BUILD_TAG!.zip"
powershell -NoProfile -Command "Compress-Archive -LiteralPath '!DIST_ROOT!' -DestinationPath '!ZIP_PATH!' -CompressionLevel Optimal"
if errorlevel 1 (
    echo [ERROR] ZIP creation failed.
    pause
    exit /b 1
)

echo.
echo [SUCCESS] Safe Python bundle created:
echo !ZIP_PATH!
echo.
echo Extract the ZIP and double-click start_cxkitty.cmd.
pause
exit /b 0
