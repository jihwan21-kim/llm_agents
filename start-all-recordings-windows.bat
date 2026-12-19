@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run setup-windows.bat first.
  exit /b 1
)
echo Close all existing proxies on port 8080 before starting.
echo Loading the newest run of every site under recordings\
.venv\Scripts\python.exe run_capture_proxy.py --all-recordings
if errorlevel 1 (
  echo Replay failed. Check the messages above.
  pause
  exit /b 1
)
