@echo off
chcp 65001 >nul
cd /d "%~dp0"
title NovaForge 临时后端
python server.py
echo.
echo 服务已退出，按任意键关闭窗口
pause >nul
