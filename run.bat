@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [ai_proxy] Creating virtualenv and installing dependencies...
  python -m venv .venv || goto :err
  ".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :err
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :err
)
".venv\Scripts\python.exe" -m ai_proxy %*
goto :eof
:err
echo [ai_proxy] Setup failed. Please install Python 3.10+ and retry.
exit /b 1
