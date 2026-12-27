@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if exist "OBS壁纸屏保.exe" goto :run_exe
set "APP="
for %%F in ("OBS壁纸屏保_v*.py") do set "APP=%%~fF"
if not defined APP goto :missing
python "%APP%" %*
if errorlevel 1 pause
goto :done
:run_exe
"OBS壁纸屏保.exe" %*
if errorlevel 1 pause
goto :done
:missing
echo 没有找到 OBS壁纸屏保.exe 或主程序脚本。
pause
exit /b 1
:done
endlocal
