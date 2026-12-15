@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
if exist "%ROOT%\.venv\Scripts\pythonw.exe" (
    start "" "%ROOT%\.venv\Scripts\pythonw.exe" -m freefall.cli win --cwd "%ROOT%"
) else (
    echo [Freefall Windows] .venv not found. Please run pip install -e ".[dev]" inside .venv first.
    pause
)
