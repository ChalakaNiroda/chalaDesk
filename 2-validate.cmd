@echo off
rem Step 2: prove network, symbols and the NVIDIA key all work
cd /d "%~dp0"
title paperdesk doctor
python -m paperdesk doctor
echo.
echo If a model shows 403, run:  python -m paperdesk doctor --probe
echo.
pause
