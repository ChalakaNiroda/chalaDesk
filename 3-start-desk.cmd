@echo off
rem Step 3: the engine. Leave this window open; Ctrl+C to stop.
cd /d "%~dp0"
title chalaDesk engine
python -m chaladesk run
echo.
echo engine stopped.
pause
