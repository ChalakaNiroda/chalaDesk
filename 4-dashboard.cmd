@echo off
rem Step 4: read-only dashboard. Leave this window open too.
cd /d "%~dp0"
title paperdesk dashboard
echo Open http://127.0.0.1:8787 in your browser.
echo.
python -m paperdesk dashboard
echo.
echo dashboard stopped.
pause
