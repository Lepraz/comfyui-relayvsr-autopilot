@echo off
setlocal EnableExtensions
title Install tkinter into embedded Python

rem ============================================================
rem  install_tkinter_embedded.bat  -  tkinter for embedded Python
rem  RULES: keep this file pure ASCII, save as ANSI with CRLF,
rem         never put "chcp" inside it, no national letters.
rem
rem  Usage:
rem    install_tkinter_embedded.bat
rem    install_tkinter_embedded.bat DONOR_PATH
rem    install_tkinter_embedded.bat --embed EMBED_PATH [DONOR_PATH]
rem    install_tkinter_embedded.bat --make-kit DONOR_PATH
rem
rem  DONOR = normal Python install, SAME X.Y version + SAME bitness.
rem ============================================================

set "MODE=install"
set "ARG="
set "EMBED_ARG="
set "KITROOT=%~dp0tkinter_kit"
set "HAS_ROBO="
where robocopy >nul 2>nul && set "HAS_ROBO=1"

:parse_args
if "%~1"=="" goto args_done
if /i "%~1"=="--make-kit" (
set "MODE=kit"
shift
goto parse_args
)
if /i "%~1"=="--embed" (
set "EMBED_ARG=%~2"
shift
shift
goto parse_args
)
if /i "%~1"=="--help" goto usage
if /i "%~1"=="-h" goto usage
if /i "%~1"=="/?" goto usage
set "ARG=%~1"
shift
goto parse_args
:args_done

rem ---------- 1. locate embedded python ----------
set "EMBED=%EMBED_ARG%"
if not defined EMBED if exist "%~dp0python_embeded\python.exe" set "EMBED=%~dp0python_embeded"
if not defined EMBED if exist "%~dp0..\python_embeded\python.exe" set "EMBED=%~dp0..\python_embeded"
if not defined EMBED if exist "%~dp0..\..\python_embeded\python.exe" set "EMBED=%~dp0..\..\python_embeded"
if not defined EMBED if exist "%~dp0..\..\..\python_embeded\python.exe" set "EMBED=%~dp0..\..\..\python_embeded"
if not defined EMBED if exist "%~dp0..\..\..\..\python_embeded\python.exe" set "EMBED=%~dp0..\..\..\..\python_embeded"
if not defined EMBED if exist "%CD%\python_embeded\python.exe" set "EMBED=%CD%\python_embeded"
if defined EMBED goto embed_norm
if /i not "%MODE%"=="kit" set /p "EMBED=Path to python_embeded folder: "
if defined EMBED goto embed_norm
if /i "%MODE%"=="kit" goto kit_noembed
goto fail_noembed

:embed_norm
set "EMBED=%EMBED:"=%"
if "%EMBED:~-1%"=="\" set "EMBED=%EMBED:~0,-1%"
for %%I in ("%EMBED%") do set "EMBED=%%~fI"
if not exist "%EMBED%\python.exe" goto fail_noembed
call :pyinfo "%EMBED%"
if not defined PYVER goto fail_ver
set "VER=%PYVER%"
set "ARCH=%PYARCH%"
call :dotver %VER%
set "VDOT=%DOTVER%"
echo [OK] Embedded : %EMBED%
echo [OK] Version  : %VDOT%  %ARCH%-bit  tag %VER%
goto donor_pick

:kit_noembed
if not defined ARG goto fail_kit_donor
set "VER="
set "ARCH="
set "VDOT="
echo [i] No embedded python - building kit from donor only.

rem ---------- 2. locate donor ----------
:donor_pick
set "SRC=%ARG%"
if not defined SRC if defined VER if exist "%KITROOT%\%VER%\_tkinter.pyd" set "SRC=%KITROOT%\%VER%"
if not defined SRC if defined VDOT call :search_temp
if not defined SRC if defined VER if exist "%LOCALAPPDATA%\Programs\Python\Python%VER%\python.exe" set "SRC=%LOCALAPPDATA%\Programs\Python\Python%VER%"
if not defined SRC if defined VER if exist "%ProgramFiles%\Python%VER%\python.exe" set "SRC=%ProgramFiles%\Python%VER%"
if not defined SRC if defined VER if exist "C:\Python%VER%\python.exe" set "SRC=C:\Python%VER%"
if not defined SRC if defined VDOT call :search_launcher
if not defined SRC if defined VDOT call :search_registry
if not defined SRC goto fail_nodonor
set "SRC=%SRC:"=%"
if "%SRC:~-1%"=="\" set "SRC=%SRC:~0,-1%"
for %%I in ("%SRC%") do set "SRC=%%~fI"
if not exist "%SRC%\" goto fail_donor_files
echo [OK] Donor    : %SRC%

rem ---------- 3. inspect donor layout ----------
set "DLLDIR="
if exist "%SRC%\_tkinter.pyd" set "DLLDIR=%SRC%"
if not defined DLLDIR if exist "%SRC%\DLLs\_tkinter.pyd" set "DLLDIR=%SRC%\DLLs"
if not defined DLLDIR if exist "%SRC%\libs\_tkinter.pyd" set "DLLDIR=%SRC%\libs"
if not defined DLLDIR if exist "%SRC%\lib\_tkinter.pyd" set "DLLDIR=%SRC%\lib"
if not defined DLLDIR goto fail_donor_files

set "TCLDLL="
for %%F in ("%DLLDIR%\tcl*.dll") do if not defined TCLDLL set "TCLDLL=%%~nxF"
set "TKDLL="
for %%F in ("%DLLDIR%\tk*.dll") do if not defined TKDLL set "TKDLL=%%~nxF"
if not defined TCLDLL goto fail_donor_files
if not defined TKDLL goto fail_donor_files

set "TKSRC=%SRC%\Lib\tkinter"
if not exist "%TKSRC%\__init__.py" set "TKSRC=%SRC%\tkinter"
if not exist "%TKSRC%\__init__.py" goto fail_donor_files

set "TCLTREE=%SRC%\tcl"
set "TCLSCRIPT="
set "TKSCRIPT="
for /d %%D in ("%TCLTREE%\tcl*") do if exist "%%D\init.tcl" if not defined TCLSCRIPT set "TCLSCRIPT=%%~nxD"
for /d %%D in ("%TCLTREE%\tk*") do if exist "%%D\tk.tcl" if not defined TKSCRIPT set "TKSCRIPT=%%~nxD"
if not defined TCLSCRIPT goto fail_donor_files
if not defined TKSCRIPT goto fail_donor_files

rem ---------- 4. version / bitness control ----------
set "DVER="
set "DARCH="
if not exist "%SRC%\python.exe" goto donor_ver_done
call :pyinfo "%SRC%"
set "DVER=%PYVER%"
set "DARCH=%PYARCH%"
:donor_ver_done
if defined DVER goto donor_ver_known
if defined VER goto donor_ver_ok
goto fail_donor_ver
:donor_ver_known
if not defined VER goto take_donor_ver
if not "%DVER%"=="%VER%" goto fail_mismatch
if not "%DARCH%"=="%ARCH%" goto fail_arch
goto donor_ver_ok
:take_donor_ver
set "VER=%DVER%"
set "ARCH=%DARCH%"
call :dotver %VER%
set "VDOT=%DOTVER%"
echo [OK] Kit for  : %VDOT% %ARCH%-bit
:donor_ver_ok

if /i "%MODE%"=="kit" goto make_kit

rem ---------- 5. install ----------
echo.
echo [..] Installing tkinter into embedded python ...
call :copytree "%TKSRC%" "%EMBED%\tkinter" || goto fail_copy
copy /y "%DLLDIR%\_tkinter.pyd" "%EMBED%\" >nul || goto fail_copy
copy /y "%DLLDIR%\%TCLDLL%" "%EMBED%\" >nul || goto fail_copy
copy /y "%DLLDIR%\%TKDLL%" "%EMBED%\" >nul || goto fail_copy
if exist "%DLLDIR%\zlib1.dll" copy /y "%DLLDIR%\zlib1.dll" "%EMBED%\" >nul
call :copytree "%TCLTREE%" "%EMBED%\tcl" || goto fail_copy

set "PTH="
for %%F in ("%EMBED%\python*._pth") do if not defined PTH set "PTH=%%~fF"
if defined PTH goto verify
echo [i] No python*._pth found - filling Lib and DLLs as well.
call :copytree "%TKSRC%" "%EMBED%\Lib\tkinter" || goto fail_copy
if not exist "%EMBED%\DLLs\" mkdir "%EMBED%\DLLs"
copy /y "%DLLDIR%\_tkinter.pyd" "%EMBED%\DLLs\" >nul
copy /y "%DLLDIR%\%TCLDLL%" "%EMBED%\DLLs\" >nul
copy /y "%DLLDIR%\%TKDLL%" "%EMBED%\DLLs\" >nul

rem ---------- 6. verification ----------
:verify
echo [..] Testing tkinter ...
set "TCL_LIBRARY="
set "TK_LIBRARY="
call :tk_test
if "%TKOK%"=="1" goto success
echo [i] Default lookup failed, trying explicit TCL_LIBRARY / TK_LIBRARY ...
set "TCL_LIBRARY=%EMBED%\tcl\%TCLSCRIPT%"
set "TK_LIBRARY=%EMBED%\tcl\%TKSCRIPT%"
call :tk_test
if not "%TKOK%"=="1" goto fail_verify
if not defined PTH goto warn_env
call :patch_pth
set "TCL_LIBRARY="
set "TK_LIBRARY="
call :tk_test
if "%TKOK%"=="1" goto success
:warn_env
echo [!] Tkinter works only with these environment variables:
echo       TCL_LIBRARY=%EMBED%\tcl\%TCLSCRIPT%
echo       TK_LIBRARY=%EMBED%\tcl\%TKSCRIPT%
echo     Add them to your launcher .bat or to user environment.
goto success

:success
echo.
echo [OK] tkinter is ready in %EMBED%
goto done

rem ---------- kit mode ----------
:make_kit
set "KIT=%KITROOT%\%VER%"
echo.
echo [..] Building kit: %KIT%
if not exist "%KIT%\" mkdir "%KIT%"
call :copytree "%TKSRC%" "%KIT%\tkinter" || goto fail_copy
copy /y "%DLLDIR%\_tkinter.pyd" "%KIT%\" >nul || goto fail_copy
copy /y "%DLLDIR%\%TCLDLL%" "%KIT%\" >nul || goto fail_copy
copy /y "%DLLDIR%\%TKDLL%" "%KIT%\" >nul || goto fail_copy
if exist "%DLLDIR%\zlib1.dll" copy /y "%DLLDIR%\zlib1.dll" "%KIT%\" >nul
call :copytree "%TCLTREE%" "%KIT%\tcl" || goto fail_copy
> "%KIT%\kit_info.txt" echo Python %VDOT% %ARCH%-bit tkinter kit
echo [OK] Kit ready: %KIT%
echo      Copy the whole "tkinter_kit" folder next to this .bat
echo      on the target PC and run the .bat there.
goto done

rem ---------- messages ----------
:usage
echo Usage:
echo   install_tkinter_embedded.bat
echo   install_tkinter_embedded.bat DONOR_PATH
echo   install_tkinter_embedded.bat --embed EMBED_PATH [DONOR_PATH]
echo   install_tkinter_embedded.bat --make-kit DONOR_PATH
exit /b 0

:done
echo.
pause
exit /b 0

:fail_noembed
echo [X] python.exe not found in embedded folder.
echo     Use:  install_tkinter_embedded.bat --embed "X:\path\python_embeded"
goto err

:fail_ver
echo [X] Cannot detect embedded python version.
goto err

:fail_kit_donor
echo [X] --make-kit needs a donor folder, for example:
echo     install_tkinter_embedded.bat --make-kit "C:\Python313"
goto err

:fail_nodonor
echo [X] No donor found for Python %VDOT%.
echo     1) install Python %VDOT% (%ARCH%-bit) from python.org, or
echo     2) pass folder:  install_tkinter_embedded.bat "C:\Python%VER%"
echo     3) or put a kit here: %KITROOT%\%VER%
goto err

:fail_donor_files
echo [X] Donor folder is incomplete: %SRC%
echo     Need _tkinter.pyd, tcl*.dll, tk*.dll, tkinter package, tcl tree.
goto err

:fail_donor_ver
echo [X] Cannot detect donor version (no python.exe in %SRC%).
goto err

:fail_mismatch
call :dotver %DVER%
echo [X] Version mismatch: embedded %VDOT% vs donor %DOTVER%.
echo     _tkinter.pyd from another Python version will not load.
goto err

:fail_arch
echo [X] Bitness mismatch: embedded %ARCH%-bit vs donor %DARCH%-bit.
goto err

:fail_copy
echo [X] Copy failed. Close ComfyUI/python, check permissions,
echo     or run this .bat as administrator.
goto err

:fail_verify
echo [X] tkinter test failed. Output:
if exist "%TKLOG%" type "%TKLOG%"
goto err

:err
echo.
pause
exit /b 1

rem ================= subroutines =================
:pyinfo
set "PYVER="
set "PYARCH="
if not exist "%~1\python.exe" goto :eof
pushd "%~1"
for /f "usebackq tokens=1,2" %%A in (`.\python.exe -c "import sys,struct;print(sys.version_info[0]*100+sys.version_info[1],struct.calcsize('P')*8)" 2^>nul`) do (
set "PYVER=%%A"
set "PYARCH=%%B"
)
popd
goto :eof

:dotver
set /a "DV_MAJ=%~1/100"
set /a "DV_MIN=%~1-DV_MAJ*100"
set "DOTVER=%DV_MAJ%.%DV_MIN%"
goto :eof

:copytree
if not defined HAS_ROBO goto copytree_xcopy
robocopy "%~1" "%~2" /e /xd __pycache__ /nfl /ndl /njh /njs /np /r:1 /w:1 >nul
if errorlevel 8 exit /b 1
exit /b 0
:copytree_xcopy
xcopy "%~1" "%~2\" /e /i /y /q >nul
if errorlevel 1 exit /b 1
exit /b 0

:tk_test
set "TKOK=0"
set "TKLOG=%TEMP%\tkinter_check.log"
"%EMBED%\python.exe" -c "import tkinter; r=tkinter.Tk(); r.withdraw(); r.destroy(); print('tkinter', tkinter.TkVersion, 'works')" > "%TKLOG%" 2>&1
if errorlevel 1 goto :eof
set "TKOK=1"
goto :eof

:patch_pth
findstr /c:"TCL_LIBRARY" "%PTH%" >nul 2>nul
if not errorlevel 1 goto :eof
copy /y "%PTH%" "%PTH%.bak" >nul
>> "%PTH%" echo.
>> "%PTH%" echo import os, sys; _d = os.path.dirname(sys.executable) if sys.executable else sys.prefix; os.environ.setdefault('TCL_LIBRARY', os.path.join(_d, 'tcl', '%TCLSCRIPT%')); os.environ.setdefault('TK_LIBRARY', os.path.join(_d, 'tcl', '%TKSCRIPT%'))
echo [OK] Patched %PTH% (backup %PTH%.bak)
goto :eof

:search_temp
for /d %%D in ("C:\TEMP\Python-tmp%VDOT%.*" "C:\TEMP\Phyton-tmp%VDOT%.*") do (
if not defined SRC if exist "%%D\python.exe" set "SRC=%%D"
)
goto :eof

:search_launcher
where py >nul 2>nul
if errorlevel 1 goto :eof
for /f "usebackq delims=" %%D in (`py -%VDOT% -c "import os,sys;print(os.path.dirname(sys.executable))" 2^>nul`) do (
if not defined SRC if exist "%%D\DLLs\_tkinter.pyd" set "SRC=%%D"
)
goto :eof

:search_registry
for %%K in (HKCU HKLM) do (
for /f "usebackq tokens=2,*" %%A in (`reg query "%%K\Software\Python\PythonCore\%VDOT%\InstallPath" /ve 2^>nul`) do (
if not defined SRC if exist "%%B\python.exe" set "SRC=%%B"
)
)
goto :eof