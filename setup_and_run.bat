@echo off
setlocal
cd /d "%~dp0"
echo ==========================================
echo          iOS Macro Studio setup
echo ==========================================
where py >nul 2>nul
if errorlevel 1 (
  echo Python launcher 'py' was not found.
  echo Install Python 3.10 or newer from https://www.python.org/downloads/windows/
  echo Make sure to enable the Python launcher during installation.
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  py -3 -m venv .venv
  if errorlevel 1 goto failed
)
echo Installing / updating required packages...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
echo.
echo Starting dashboard at http://127.0.0.1:5055
echo Ensure TrollVNC is reachable on port 5901 (Wi-Fi or USB iproxy).
echo.
".venv\Scripts\python.exe" server.py
pause
exit /b 0
:failed
echo.
echo Setup failed. Check the error above and make sure you have internet access.
pause
exit /b 1
