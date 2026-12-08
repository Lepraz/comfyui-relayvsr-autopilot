@echo off
setlocal EnableExtensions
set "ROOT="
for %%D in ("%~dp0..\..\.." "%~dp0..\.." "%~dp0.." "%~dp0.") do (
if not defined ROOT if exist "%%~fD\main.py" set "ROOT=%%~fD"
)
if not defined ROOT set /p "ROOT=ComfyUI root folder (contains main.py): "
if not defined ROOT goto fail
set "ROOT=%ROOT:"=%"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
if not exist "%ROOT%\main.py" goto fail

where curl >nul 2>nul
if errorlevel 1 (echo [X] curl.exe not found in PATH. & goto fail)

set "DM=%ROOT%\models\diffusion_models"
set "VM=%ROOT%\models\vae"
if not exist "%DM%\" mkdir "%DM%"
if not exist "%VM%\" mkdir "%VM%"
set "HF=https://huggingface.co/Comfy-Org/RelayVSR/resolve/main"

echo Downloading RelayVSR weights into "%ROOT%\models" ...
call :get "%HF%/diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors" "%DM%\relayvsr_x2_lightx2v_int8_convrot.safetensors" || goto fail
call :get "%HF%/diffusion_models/relayvsr_x4_int8_convrot.safetensors" "%DM%\relayvsr_x4_int8_convrot.safetensors" || goto fail
call :get "%HF%/vae/relayvsr_flash_vae_x2_fp32.safetensors" "%VM%\relayvsr_flash_vae_x2_fp32.safetensors" || goto fail
call :get "%HF%/vae/relayvsr_flash_vae_x4_fp32.safetensors" "%VM%\relayvsr_flash_vae_x4_fp32.safetensors" || goto fail
echo.
echo [OK] All weights downloaded. Restart ComfyUI now.
pause
exit /b 0

:get
echo [..] %~nx2
if exist "%~2" for %%F in ("%~2") do if %%~zF LSS 1048576 del /q "%~2"
curl -L --fail --retry 3 --retry-delay 2 -C - -o "%~2" "%~1"
if errorlevel 1 (echo [X] Download failed: %~nx2 & exit /b 1)
for %%F in ("%~2") do echo      saved %%~zF bytes
exit /b 0

:fail
echo [X] Aborted. Check the ComfyUI root path and your internet connection.
pause
exit /b 1