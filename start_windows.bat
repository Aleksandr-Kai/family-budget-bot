@echo off
chcp 65001 >nul
echo ===============================================
echo  Family Budget Bot - запуск
echo ===============================================
echo.
echo Бот запускается. Открой его в Telegram и отправь /start.
echo Первый, кто это сделает, становится администратором.
echo.
echo Чтобы остановить бота - закрой это окно или нажми Ctrl+C.
echo.

wsl -d Ubuntu -- bash -lc "cd ~/family-budget-bot && .venv/bin/python3 bot.py"

pause
