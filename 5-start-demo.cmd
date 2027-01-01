@echo off
rem Overnight DEMO run (Binance demo trading, virtual money only).
rem Stop with Ctrl+C. Open positions stay protected by exchange-side algo stops.
cd /d "%~dp0"
title chalaDesk DEMO (virtual money)
echo ============================================================
echo  chalaDesk DEMO TRADING - Binance demo, virtual funds only
echo  scan every 5 min / stop+target check every 20 s
echo  Ctrl+C stops NEW trades; open positions keep exchange stops
echo ============================================================
echo.
set "CONFIRM="
set /p CONFIRM=Type the confirmation phrase (I ACCEPT THE RISK): 
if /i not "%CONFIRM%"=="I ACCEPT THE RISK" (
  echo.
  echo Phrase mismatch - nothing started.
  pause
  exit /b 1
)
echo.
python -m chaladesk trade --environment testnet --confirm "%CONFIRM%"
echo.
echo demo run stopped.
pause
