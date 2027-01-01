@echo off
rem Step 2: prove network, symbols and the NVIDIA key all work
cd /d "%~dp0"
title chalaDesk doctor
python -m chaladesk doctor
echo.
echo If a model shows 403, run:  python -m chaladesk doctor --probe
echo.
pause
