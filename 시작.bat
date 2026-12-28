@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ========================================
echo   부엉이은행을 시작합니다
echo ========================================

if exist ".venv\Scripts\python.exe" goto install

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
  where python >nul 2>nul && set "PY=python"
)
if not defined PY (
  echo Python을 찾을 수 없습니다. https://www.python.org 에서 Python 3.10 이상을 설치해 주세요.
  pause
  exit /b 1
)

echo 가상환경을 만드는 중입니다...
%PY% -m venv .venv
if errorlevel 1 (
  echo 가상환경을 만들지 못했습니다.
  pause
  exit /b 1
)

:install
echo 필요한 패키지를 설치하는 중입니다...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 (
  echo 패키지를 설치하지 못했습니다. 인터넷 연결을 확인해 주세요.
  pause
  exit /b 1
)

echo.
echo 잠시 뒤 브라우저에서 http://127.0.0.1:8100 이 열립니다.
echo 끝내려면 이 창을 닫거나 Ctrl+C를 누르세요.
echo.

start "" /b ".venv\Scripts\python.exe" -c "import socket,time,webbrowser; any(socket.socket().connect_ex(('127.0.0.1',8100))==0 or time.sleep(0.5) for _ in range(60)) and webbrowser.open('http://127.0.0.1:8100')"

".venv\Scripts\python.exe" -m uvicorn main:app --host 127.0.0.1 --port 8100
pause
