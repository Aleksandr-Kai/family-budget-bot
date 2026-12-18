@echo off
chcp 65001 >nul
echo ===============================================
echo  Family Budget Bot - запуск
echo ===============================================
echo.

wsl -d Ubuntu -- bash -lc ~/family-budget-bot/autostart.sh

echo.
echo Если выше написано "Бот запущен" - откройте его в Telegram и отправьте
echo /start. Первый, кто это сделает, становится администратором.
echo.
echo Бот работает в фоне - это окно можно закрыть, бот не остановится.
echo Чтобы остановить бота - запустите stop_windows.bat.
echo.
pause
