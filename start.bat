@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Operator Clipper is not installed yet. Double-click install.bat first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m clipper start %*
if errorlevel 1 (
  echo.
  echo Operator Clipper stopped with an error. See the messages above.
  pause
)
