@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "FF_PYW=%ROOT%\.venv\Scripts\pythonw.exe"
set "FF_ROOT=%ROOT%"
if not exist "%FF_PYW%" (
    echo [Freefall Windows] .venv not found. Please run pip install -e ".[dev]" inside .venv first.
    pause
    exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:FF_PYW -ArgumentList ('-m freefall.cli win --cwd \"' + $env:FF_ROOT + '\"') -WorkingDirectory $env:FF_ROOT -Verb RunAs"
