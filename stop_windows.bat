@echo off
chcp 65001 >nul
echo ===============================================
echo  Family Budget Bot - остановка
echo ===============================================
echo.

wsl -d Ubuntu -- bash -lc ~/family-budget-bot/stop.sh

echo.
pause
