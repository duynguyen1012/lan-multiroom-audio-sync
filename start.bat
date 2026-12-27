@echo off
setlocal
title LAN Multi-Room Audio Sync
cd /d "%~dp0"

echo ========================================================
echo   LAN Multi-Room Audio Sync - Windows WASAPI Loopback
echo ========================================================
echo.

if exist ".venv\Scripts\python.exe" goto :venv_ready

set "PYTHON_CMD="

where python >nul 2>nul
if errorlevel 1 goto :try_py_launcher
python -c "import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) else 1)" >nul 2>nul
if errorlevel 1 goto :try_py_launcher
set "PYTHON_CMD=python"
goto :python_found

:try_py_launcher
where py >nul 2>nul
if errorlevel 1 goto :python_missing
py -3.12 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.12" & goto :python_found
py -3.11 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.11" & goto :python_found
py -3.13 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.13" & goto :python_found
py -3.10 -c "import sys; sys.exit(0)" >nul 2>nul
if not errorlevel 1 set "PYTHON_CMD=py -3.10" & goto :python_found

:python_missing
echo [LOI] Khong tim thay Python 3.10 - 3.13 tren may tinh.
echo Vui long cai Python 3.12 tai https://www.python.org/downloads/
echo Luu y: tich chon "Add python.exe to PATH" khi cai dat.
echo.
pause
exit /b 1

:python_found
echo [1/3] Su dung Python: %PYTHON_CMD%
echo [2/3] Dang tao moi truong ao .venv...
%PYTHON_CMD% -m venv .venv
if errorlevel 1 goto :venv_error
goto :check_deps

:venv_error
echo [LOI] Khong tao duoc moi truong ao .venv.
echo.
pause
exit /b 1

:venv_ready
echo [1/3] Moi truong ao .venv da san sang.
echo [2/3] Bo qua buoc tao moi truong ao.

:check_deps
if not exist ".venv\.deps_v2_installed" goto :install_deps
echo [3/3] Kiem tra nhanh thu vien...
".venv\Scripts\python.exe" -c "import fastapi, uvicorn, websockets, pyaudiowpatch, numpy, segno, pystray, PIL" >nul 2>nul
if not errorlevel 1 goto :deps_ok
echo Phat hien thieu thu vien, dang cai dat bo sung...
goto :install_deps_run

:install_deps
echo [3/3] Dang cai dat thu vien tu requirements.txt...
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul

:install_deps_run
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :deps_error
echo ok-v2> ".venv\.deps_v2_installed"
goto :deps_ok

:deps_error
echo [LOI] Cai dat thu vien that bai. Kiem tra ket noi Internet va thu lai.
echo.
pause
exit /b 1

:deps_ok
echo.
echo Dang khoi dong server tai http://0.0.0.0:8000 ...
echo Nhan Ctrl+C trong cua so nay de dung he thong.
echo.

if "%NO_BROWSER%"=="1" goto :run_server
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8000"

:run_server
".venv\Scripts\python.exe" server.py
if not errorlevel 1 goto :end_ok
echo.
echo [LOI] Server da dung do loi - co the cong 8000 dang bi ung dung khac su dung.
pause
exit /b 1

:end_ok
exit /b 0
