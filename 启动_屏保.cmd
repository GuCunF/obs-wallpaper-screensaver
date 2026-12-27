@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "APP="
for %%F in ("OBS*_v*.py") do set "APP=%%~fF"
if not defined APP goto :missing
python "%APP%" %*
if errorlevel 1 pause
goto :done
:missing
echo Main script not found.
pause
exit /b 1
:done
endlocal
