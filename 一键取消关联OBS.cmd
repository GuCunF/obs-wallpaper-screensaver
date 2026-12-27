@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist "obs_link.py" goto :missing
python -X utf8 "obs_link.py" --unlink
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%
:missing
echo obs_link.py not found.
pause
exit /b 1
