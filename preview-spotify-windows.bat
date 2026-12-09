@echo off
setlocal
cd /d "%~dp0"
set "runDir="
for /d /r "recordings" %%D in (login-attempt-1791943133586) do (
  if exist "%%D\step-000.png" if exist "%%D\step-002.png" set "runDir=%%D"
)
if not defined runDir (
  echo Could not find the Spotify recording with step-000.png and step-002.png.
  exit /b 1
)
> "%runDir%\preview-0-to-2.html" echo ^<!doctype html^>^<meta charset="utf-8"^>^<title^>Spotify recording - manual preview^</title^>^<style^>body{margin:0}img{display:block;width:100%%;height:auto}^</style^>^<a href="step-002.png" aria-label="Open recorded step 2"^>^<img src="step-000.png" alt="Recorded step 0"^>^</a^>
if errorlevel 1 exit /b 1
start "" "%runDir%\preview-0-to-2.html"
