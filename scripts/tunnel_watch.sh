#!/bin/bash
# Запускает cloudflared quick tunnel и сам следит за его URL: при каждом
# новом/пересозданном туннеле обновляет .env и перезапускает бота, чтобы
# ссылка на Mini App/отчёт никогда не оставалась протухшей без ручного
# вмешательства.
#
# usage: tunnel_watch.sh <local_port> <ENV_VAR_NAME> [project_dir] [restart_cmd]
#   project_dir - папка проекта с .env (по умолчанию - на уровень выше этого
#                 скрипта, т.е. предполагается обычное расположение
#                 project/scripts/tunnel_watch.sh; на проде это ~/money_control,
#                 трогать не нужно).
#   restart_cmd - команда перезапуска бота после обновления .env (по
#                 умолчанию - systemctl --user restart money-control-bot,
#                 как настроено на проде; для установки без systemd передайте
#                 что-то вроде "./stop.sh && ./autostart.sh").
set -o pipefail

PORT="$1"
VARNAME="$2"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="${3:-$(dirname "$SCRIPT_DIR")}"
RESTART_CMD="${4:-systemctl --user restart money-control-bot}"
ENV_FILE="$PROJECT_DIR/.env"

if [ -x "$HOME/.local/bin/cloudflared" ]; then
    CLOUDFLARED="$HOME/.local/bin/cloudflared"
else
    CLOUDFLARED="cloudflared"
fi

"$CLOUDFLARED" tunnel --url "http://127.0.0.1:${PORT}" 2>&1 | while IFS= read -r line; do
    echo "$line"
    url=$(echo "$line" | grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com')
    if [ -n "$url" ]; then
        current=$(grep "^${VARNAME}=" "$ENV_FILE" | cut -d= -f2-)
        if [ "$current" != "${url}/" ]; then
            sed -i "s#^${VARNAME}=.*#${VARNAME}=${url}/#" "$ENV_FILE"
            echo "tunnel_watch: ${VARNAME} -> ${url}/ (restart: ${RESTART_CMD})"
            (cd "$PROJECT_DIR" && eval "$RESTART_CMD")
        fi
    fi
done

exit "${PIPESTATUS[0]}"
