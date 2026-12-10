@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
where ffmpeg.exe >nul 2>&1 || goto :ffmpeg
where ffprobe.exe >nul 2>&1 || goto :ffmpeg

if exist ".venv\Scripts\python.exe" goto :dependencies
py -3.12 -c "import sys" >nul 2>&1
if errorlevel 1 goto :fallback
py -3.12 -m venv .venv
if errorlevel 1 goto :failed
goto :dependencies

:fallback
python -c "import sys; raise SystemExit(sys.version_info[:2] != (3, 12))" >nul 2>&1
if errorlevel 1 goto :python
python -m venv .venv
if errorlevel 1 goto :failed

:dependencies
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :failed
".venv\Scripts\python.exe" -m pip check
if errorlevel 1 goto :failed
echo Kurulum tamamlandı. BASLAT.bat ile başlat.
exit /b 0

:ffmpeg
echo FFmpeg ve FFprobe PATH üzerinde bulunmalı.
echo https://ffmpeg.org/download.html adresindeki Windows paketlerinden birini kur.
exit /b 1

:python
echo Python 3.12 bulunamadı. Python 3.12 kurup komut penceresini yeniden aç.
echo https://www.python.org/downloads/windows/
exit /b 1

:failed
echo Kurulum tamamlanamadı. Yukarıdaki hata iletisini kontrol et.
exit /b 1
