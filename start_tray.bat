@echo off
setlocal
title LAN Multi-Room Audio Sync - Tray Launcher
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" goto :check_deps

set "PYTHON_CMD="
where python >nul 2>nul
if errorlevel 1 goto :try_py
python -c "import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) else 1)" >nul 2>nul
if errorlevel 1 goto :try_py
set "PYTHON_CMD=python"
goto :make_venv

:try_py
where py >nul 2>nul
if errorlevel 1 goto :py_missing
py -3.12 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.12" & goto :make_venv
py -3.11 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.11" & goto :make_venv
py -3.13 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.13" & goto :make_venv
py -3.10 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.10" & goto :make_venv

:py_missing
echo [LOI] Khong tim thay Python 3.10 - 3.13.
pause
exit /b 1

:make_venv
echo Dang tao moi truong ao .venv...
%PYTHON_CMD% -m venv .venv
if errorlevel 1 goto :fail

:check_deps
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, websockets, pyaudiowpatch, numpy, segno, pystray, PIL" >nul 2>nul
if not errorlevel 1 goto :launch_tray
echo Dang cai dat thu vien thieu tu requirements.txt...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :fail
echo ok-v2> ".venv\.deps_v2_installed"

:launch_tray
start "" ".venv\Scripts\pythonw.exe" "tray_app.py"
exit /b 0

:fail
echo [LOI] Khoi dong that bai.
pause
exit /b 1
