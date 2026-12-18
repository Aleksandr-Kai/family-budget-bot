#!/usr/bin/env bash
# Запускает бота в фоне и отсоединяется, запоминая PID в bot.pid (чтобы его
# можно было потом остановить через stop.sh). Используется автозапуском на
# Windows (autostart_windows.bat) и start_windows.bat, можно вызвать и
# вручную: ./autostart.sh
cd "$(dirname "$0")"

if [ -f bot.pid ] && kill -0 "$(cat bot.pid)" 2>/dev/null; then
    echo "Бот уже запущен (PID $(cat bot.pid))."
    exit 0
fi

nohup .venv/bin/python3 bot.py >> bot.log 2>&1 &
echo $! > bot.pid
echo "Бот запущен (PID $!)."
