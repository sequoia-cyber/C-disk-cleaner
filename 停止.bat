@echo off
chcp 936 >nul
title 停止 C 盘清理器
for /f "tokens=5" %%a in ('netstat -ano ^| findstr "LISTENING" ^| findstr ":8777"') do (
    taskkill /PID %%a /F >nul 2>nul
)
echo   已停止服务
ping -n 3 127.0.0.1 >nul
