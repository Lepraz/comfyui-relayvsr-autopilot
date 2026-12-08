@echo off
setlocal EnableExtensions
title RelayVSR web launcher - build 4
set "HERE=%~dp0"
set "APP=%HERE%relayvsr_launcher_web.py"

if not exist "%APP%" (
echo [X] Not found: %APP%
pause
exit /b 1
)

findstr /c:"RELAYVSR_BUILD = 4" "%APP%" >nul 2>nul
if errorlevel 1 goto oldfile

set "PY="
for %%D in ("%HERE%." "%HERE%.." "%HERE%..\.." "%HERE%..\..\.." "%HERE%..\..\..\..") do (
if not defined PY if exist "%%~fD\python_embeded\python.exe" set "PY=%%~fD\python_embeded\python.exe"
)
if not defined PY (
where python >nul 2>nul
if errorlevel 1 goto nopy
for /f "delims=" %%P in ('where python') do if not defined PY set "PY=%%P"
)

echo Python : %PY%
echo Script : %APP%
echo Checking syntax...
"%PY%" -m py_compile "%APP%"
if errorlevel 1 goto broken
echo Syntax OK. Starting...
echo.
"%PY%" "%APP%"
echo.
echo Server stopped.
pause
exit /b 0

:oldfile
echo [X] This relayvsr_launcher_web.py is not build 4.
echo     Replace the whole file with the new version, then run this bat again.
echo     File: %APP%
pause
exit /b 1

:broken
echo.
echo [X] The file was damaged while saving - see the line number above.
echo     Re-copy the whole file and save it as UTF-8 without BOM.
pause
exit /b 1

:nopy
echo [X] Python not found.
pause
exit /b 1