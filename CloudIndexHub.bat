@echo off
cd /d "%~dp0"
"%~dp0.venv\Scripts\python.exe" "%~dp0desktop_app.py"
if errorlevel 1 (
    echo.
    echo Desktop app exited with an error. Press any key to close...
    pause >nul
)
