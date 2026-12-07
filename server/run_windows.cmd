@echo off
rem Lumine 2 inference server on native Windows: no WSL, no Visual Studio, no CUDA toolkit
rem (PyTorch brings the CUDA runtime; Triton builds its one C stub with its bundled TinyCC).
rem
rem Usage: run_windows.cmd [server arguments]
rem Environment (all optional, set by the one-click launcher; see sash\offload.py for more):
rem   LUMINE_HOME     package root; switches to the package layout runtime\python, data\, models\
rem   LUMINE_PYTHON   interpreter to run the server with
rem   LUMINE_DATA     folder for caches and logs   MODEL_PATH  model checkpoint folder
rem   MAX_LEN, SASH_FREE_MARGIN_GB                 passed through to the engine
setlocal
set "APP_DIR=%~dp0"
if not defined LUMINE_HOME if exist "%APP_DIR%..\\runtime\\python\\python.exe" set "LUMINE_HOME=%APP_DIR%.."
if not defined LUMINE_DATA if defined LUMINE_HOME set "LUMINE_DATA=%LUMINE_HOME%\data"
if not defined LUMINE_DATA set "LUMINE_DATA=%APP_DIR%.install-cache"
if not defined LUMINE_PYTHON if defined LUMINE_HOME set "LUMINE_PYTHON=%LUMINE_HOME%\runtime\python\python.exe"
if not defined LUMINE_PYTHON if exist "%APP_DIR%.venv-windows\Scripts\python.exe" set "LUMINE_PYTHON=%APP_DIR%.venv-windows\Scripts\python.exe"
if not defined LUMINE_PYTHON set "LUMINE_PYTHON=%APP_DIR%.venv\Scripts\python.exe"
if defined LUMINE_HOME if exist "%LUMINE_HOME%\launcher\runtime_manifest.json" (
  if not exist "%LUMINE_DATA%\python-deps\runtime-ready.json" (
    echo Run Lumine2.exe and prepare the inference environment first.
    exit /b 2
  )
  set "LUMINE_RUNTIME_DEPS=%LUMINE_DATA%\python-deps"
  set "PYTHONNOUSERSITE=1"
)
if not defined MODEL_PATH if defined LUMINE_HOME set "MODEL_PATH=%LUMINE_HOME%\models\Lumine2"
if not defined MODEL_PATH set "MODEL_PATH=%APP_DIR%.install-cache\models\Lumine2"
if not defined MAX_LEN set "MAX_LEN=32768"
set "PYTHONPATH=%APP_DIR%"
set "TRITON_CACHE_DIR=%LUMINE_DATA%\triton"
set "TORCH_EXTENSIONS_DIR=%LUMINE_DATA%\torch-extensions"
set "HF_HOME=%LUMINE_DATA%\huggingface"
if not exist "%LUMINE_DATA%\tmp" mkdir "%LUMINE_DATA%\tmp"
set "TEMP=%LUMINE_DATA%\tmp"
set "TMP=%LUMINE_DATA%\tmp"
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"
rem Use loopback unless the caller explicitly selects a LAN listen address.
"%LUMINE_PYTHON%" -m sash.server --host 127.0.0.1 --port 8000 --idle-reset-secs 3600 %*
