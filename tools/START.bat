@echo off
setlocal EnableExtensions
set "HERE=%~dp0"
set "APP=%HERE%relayvsr_launcher.py"
set "PYDIR="
for %%D in ("%HERE%." "%HERE%.." "%HERE%..\.." "%HERE%..\..\.." "%HERE%..\..\..\..") do (
if not defined PYDIR if exist "%%~fD\python_embeded\python.exe" set "PYDIR=%%~fD\python_embeded"
)
if not defined PYDIR (
where python >nul 2>nul
if errorlevel 1 goto nopy
for /f "delims=" %%P in ('where python') do if not defined PYDIR set "PYDIR=%%~dpP"
)
if "%PYDIR:~-1%"=="\" set "PYDIR=%PYDIR:~0,-1%"
set "PYC=%PYDIR%\python.exe"
set "PYW=%PYDIR%\pythonw.exe"
if not exist "%PYC%" goto nopy
"%PYC%" -c "import tkinter;r=tkinter.Tk();r.withdraw();r.destroy()" >nul 2>nul
if errorlevel 1 goto notk
if not exist "%PYW%" set "PYW=%PYC%"
start "" "%PYW%" "%APP%"
exit /b 0
:notk
echo [X] This Python has no working tkinter: %PYC%
echo     Run tools\install_tkinter_embedded.bat first.
pause
exit /b 1
:nopy
echo [X] Python not found.
pause
exit /b 1