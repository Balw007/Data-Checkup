@echo off
title DataCheckup
cd /d "%~dp0"

rem Already running? Then just open it.
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/health | Out-Null; exit 0 } catch { exit 1 }"
if not errorlevel 1 (
  start "" http://localhost:8000
  exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
  echo Setting up for the first time. This needs the internet and takes a few minutes.
  py -3 -m venv .venv || python -m venv .venv
  if not exist ".venv\Scripts\python.exe" goto nopython
)
".venv\Scripts\python.exe" -c "import uvicorn, fastapi, pandas, pyarrow, openpyxl, multipart" >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt -c constraints.txt
  if errorlevel 1 goto failed
)

rem Open the browser as soon as the app answers.
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for ($i = 0; $i -lt 60; $i++) { try { Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/health | Out-Null; Start-Process http://localhost:8000; break } catch { Start-Sleep 1 } }"

echo DataCheckup is starting. Keep this window open. Close it to stop the app.
".venv\Scripts\python.exe" -m uvicorn server.main:app
if errorlevel 1 goto failed
exit /b 0

:nopython
echo Python was not found. Install Python 3.9 or newer from python.org, then run this again.
pause
exit /b 1

:failed
echo Something went wrong. Read the messages above.
pause
exit /b 1
