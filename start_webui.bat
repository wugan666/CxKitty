@echo off
rem Legacy entry point. All startup logic lives in start_webui.cmd.
call "%~dp0start_webui.cmd" %*
exit /b %ERRORLEVEL%
