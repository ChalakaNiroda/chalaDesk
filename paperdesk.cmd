@echo off
rem Thin wrapper so you can type: paperdesk doctor
rem Works from any directory; always runs against this folder.
setlocal
cd /d "%~dp0"
python -m paperdesk %*
endlocal
