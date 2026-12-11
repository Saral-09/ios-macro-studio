@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Creating Python virtual environment...
  py -3 -m venv .venv
  if errorlevel 1 goto :failed
)
echo Installing the required packages into this project's .venv...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :failed
echo.
".venv\Scripts\python.exe" -c "import vncdotool; print('vncdotool import: OK')"
if errorlevel 1 goto :failed
echo Dependency setup is complete. Restart Macro Studio.
pause
exit /b 0
:failed
echo.
echo Installation failed. Copy the error output and send it for troubleshooting.
pause
exit /b 1
