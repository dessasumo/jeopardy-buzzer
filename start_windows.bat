@echo off
rem Run from source on Windows (needs Python 3). Most people should download the app from Releases instead.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 buzzer.py) || (python buzzer.py)
pause
