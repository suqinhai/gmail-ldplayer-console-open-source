@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File ".\scripts\setup_windows.ps1" -InstallLDPlayer
if errorlevel 1 pause
