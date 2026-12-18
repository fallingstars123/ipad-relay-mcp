@echo off
rem ipad-route: automatic compute routing from PowerShell or cmd. See route.py for usage.
setlocal
set "PY=%LOCALAPPDATA%\aShellRelay\venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONIOENCODING=utf-8"
"%PY%" -B "%~dp0route.py" %*
