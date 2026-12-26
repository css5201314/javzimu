@echo off
setlocal
cd /d "%~dp0"
title JAV Subtitle Downloader - CLI

set "PYCMD="
py -3 -c "import sys" >nul 2>nul && set "PYCMD=py -3"
if defined PYCMD goto run
python -c "import sys" >nul 2>nul && set "PYCMD=python"
if defined PYCMD goto run

echo.
echo  [ERROR] Python was not found. Please install Python 3.8 or newer:
echo      https://www.python.org/downloads/
echo.
pause
exit /b 1

:run
echo ============================================================
echo   Batch download subtitles listed in codes.txt
echo   (edit codes.txt first, then run this script again)
echo ============================================================
echo.
%PYCMD% "%~dp0zimu.py" -f "%~dp0codes.txt" -o "%~dp0downloads"
echo.
pause
exit /b 0
