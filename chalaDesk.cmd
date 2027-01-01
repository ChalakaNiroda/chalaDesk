@echo off
rem Thin wrapper so you can type: chalaDesk doctor
rem Works from any directory; always runs against this folder.
setlocal
cd /d "%~dp0"
python -m chaladesk %*
endlocal
