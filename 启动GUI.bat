@echo off
setlocal
cd /d "%~dp0"
title JAV Subtitle Downloader - GUI

set "PYCMD="

py -3 -c "import tkinter" >nul 2>nul && set "PYCMD=py -3"
if defined PYCMD goto run

python -c "import tkinter" >nul 2>nul && set "PYCMD=python"
if defined PYCMD goto run

if exist "C:/Python314/python.exe" (C:/Python314/python.exe -c "import tkinter" >nul 2>nul && set "PYCMD=C:/Python314/python.exe")
if defined PYCMD goto run

py -3 -c "import sys" >nul 2>nul && set "PYCMD=py -3"
if defined PYCMD goto run

python -c "import sys" >nul 2>nul && set "PYCMD=python"
if defined PYCMD goto run

echo.
echo  [ERROR] Python was not found on this computer.
echo.
echo  Please install Python 3.8 or newer from:
echo      https://www.python.org/downloads/
echo  During setup, tick "Add python.exe to PATH".
echo.
pause
exit /b 1

:run
echo  Using Python : %PYCMD%
echo  Starting GUI... close this window to stop the program.
echo.
%PYCMD% "%~dp0zimu_gui.py"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto failed
exit /b 0

:failed
echo.
echo  [ERROR] The program exited with code %RC%.
echo  Please screenshot the messages above when asking for help.
echo.
pause
exit /b %RC%
