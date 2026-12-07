@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PY=
py -3 -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1 && set PY=py -3
if not defined PY python -c "import sys; raise SystemExit(0 if sys.version_info>=(3,11) else 1)" >nul 2>&1 && set PY=python
if not defined PY (
  echo.
  echo   Python 3.11 or newer was not found on this computer.
  echo   Install it from https://www.python.org/downloads/ and run this file again.
  echo.
  pause
  exit /b 1
)
%PY% -c "import starlette, uvicorn, httpx, websockets, pypinyin" >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Some Python packages are missing. Run this command in this folder first:
  echo     %PY% -m pip install -r requirements.txt
  echo.
  pause
  exit /b 1
)
echo   Running self-test, about one minute ...
%PY% tools\selftest.py 10 > selftest-result.txt 2>&1
type selftest-result.txt
echo.
pause
