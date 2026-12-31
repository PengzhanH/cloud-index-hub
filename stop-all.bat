@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-all.ps1"
timeout /t 2 /nobreak >nul
