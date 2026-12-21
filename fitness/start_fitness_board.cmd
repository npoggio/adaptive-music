@echo off
rem Double-click to open the fitness board. Close this window to stop it.
cd /d "%~dp0"
set PY=python
where py >nul 2>nul
if not errorlevel 1 set PY=py -3
if exist "..\.venv\Scripts\python.exe" set PY="..\.venv\Scripts\python.exe"
%PY% fitness.py %*
pause
