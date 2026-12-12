@echo off
chcp 936 >nul
title C 盘清理器
cd /d "%~dp0"

set "PY=pythonw"
where pythonw >nul 2>nul
if errorlevel 1 set "PY=python"
where python >nul 2>nul
if errorlevel 1 goto nopython

netstat -ano | findstr "LISTENING" | findstr ":8777" >nul
if not errorlevel 1 goto openonly

echo   正在启动 C 盘清理器...
start "" "%PY%" "%~dp0app.py"
exit /b 0

:openonly
echo   服务已在运行，浏览器会直接打开页面
exit /b 0

:nopython
echo.
echo   [错误] 没有找到 Python
echo   请先安装 Python 3.11 或更高版本，安装时勾选 Add Python to PATH
echo.
pause
