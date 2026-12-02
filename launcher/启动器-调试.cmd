@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 调试模式：带控制台窗口运行启动器，报错会直接显示在这里。
if not exist "runtime\python\python.exe" (
  echo [错误] 找不到内置运行环境 runtime\python\python.exe
  echo 请确认压缩包已完整解压，并检查杀毒软件是否删除了文件。
  pause
  exit /b 1
)
echo 正在检查 Lumine2 的内置运行环境...
if not exist "%~dp0data\tmp" mkdir "%~dp0data\tmp"
set "TEMP=%~dp0data\tmp"
set "TMP=%~dp0data\tmp"
"runtime\python\python.exe" -B "launcher\launcher.pyw"
echo.
echo 检查完成。桌面窗口的启动日志位于 data\logs\desktop.log。
pause
