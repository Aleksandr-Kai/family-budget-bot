#!/usr/bin/env bash
# Останавливает бота, запущенного через autostart.sh. Используется
# stop_windows.bat, можно вызвать и вручную: ./stop.sh
cd "$(dirname "$0")"

if [ -f bot.pid ] && kill -0 "$(cat bot.pid)" 2>/dev/null; then
    kill "$(cat bot.pid)"
    rm -f bot.pid
    echo "Бот остановлен."
else
    echo "Бот не запущен."
    rm -f bot.pid
fi
