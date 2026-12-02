@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 兼容旧入口。日常使用请双击 Lumine2.exe。
start "" "%~dp0Lumine2.exe"
