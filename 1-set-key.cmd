@echo off
rem Step 1: put your free NVIDIA key in .env
cd /d "%~dp0"
if not exist .env copy .env.example .env >nul
echo Opening .env in Notepad.
echo Paste your key after NVIDIA_API_KEY= (no quotes, no spaces), then save and close.
echo Get a free key at https://build.nvidia.com
echo.
start "" notepad .env
