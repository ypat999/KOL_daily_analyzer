@echo off
chcp 65001 >nul
setlocal

rem absolute paths - this bat can be placed in any folder
set "VENV_PY=D:\work\git\clip-vq\venv\Scripts\python.exe"
set "WORK_DIR=D:\work\quant\gpt时代的量化交易\code\data_feed"
set "SCRIPT=%WORK_DIR%\scheduler.py"

if not exist "%VENV_PY%" goto no_python
if not exist "%SCRIPT%" goto no_script

cd /d "%WORK_DIR%"
echo Using interpreter: %VENV_PY%
echo Script: %SCRIPT%
echo Starting scheduler ...
echo.
"%VENV_PY%" "%SCRIPT%"
set "RC=%ERRORLEVEL%"
echo.
echo Scheduler exited, exit code=%RC%
pause
exit /b %RC%

:no_python
echo [ERROR] venv python not found: %VENV_PY%
pause
exit /b 1

:no_script
echo [ERROR] scheduler.py not found: %SCRIPT%
pause
exit /b 1
