@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Run setup-windows.bat and setup-capture-windows.bat first.
  exit /b 1
)
echo LIVE POST MODE: POST requests WILL be sent to the REAL website.
echo Use ONLY synthetic values ^(e.g. asdf@asdf.com / 12341234^). Never real credentials.
.venv\Scripts\python.exe automatic_capture.py --allow-live-post %*
