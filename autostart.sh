#!/usr/bin/env bash
# Запускает бота в фоне и отсоединяется — используется автозапуском на
# Windows (autostart_windows.bat через Планировщик заданий) и может быть
# вызван вручную: ./autostart.sh
cd "$(dirname "$0")"
nohup .venv/bin/python3 bot.py >> bot.log 2>&1 &
