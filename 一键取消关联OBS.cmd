@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "OBS壁纸屏保.exe" goto :run_exe
if not exist "obs_link.py" goto :missing
python -X utf8 "obs_link.py" --unlink
goto :after
:run_exe
"OBS壁纸屏保.exe" --unlink
:after
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
:missing
echo 没有找到 OBS壁纸屏保.exe 或 obs_link.py。
set "RC=1"
echo.
pause
exit /b 1
