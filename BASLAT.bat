@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" call KUR.bat
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" yerel.py baslat %*
exit /b %errorlevel%
