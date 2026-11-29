@echo off
rem Starts the AutoFleet dashboard using the project virtual environment.
cd /d "%~dp0"
.venv\Scripts\python.exe app.py
pause
