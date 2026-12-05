#!/bin/bash
# Запускает cloudflared quick tunnel и сам следит за его URL: при каждом
# новом/пересозданном туннеле обновляет .env и перезапускает бота, чтобы
# ссылка на Mini App/отчёт никогда не оставалась протухшей без ручного
# вмешательства.
#
# usage: tunnel_watch.sh <local_port> <ENV_VAR_NAME>
set -o pipefail

PORT="$1"
VARNAME="$2"
ENV_FILE="$HOME/money_control/.env"
CLOUDFLARED="$HOME/.local/bin/cloudflared"

"$CLOUDFLARED" tunnel --url "http://127.0.0.1:${PORT}" 2>&1 | while IFS= read -r line; do
    echo "$line"
    url=$(echo "$line" | grep -oE 'https://[a-zA-Z0-9.-]+\.trycloudflare\.com')
    if [ -n "$url" ]; then
        current=$(grep "^${VARNAME}=" "$ENV_FILE" | cut -d= -f2-)
        if [ "$current" != "${url}/" ]; then
            sed -i "s#^${VARNAME}=.*#${VARNAME}=${url}/#" "$ENV_FILE"
            echo "tunnel_watch: ${VARNAME} -> ${url}/ (restarting money-control-bot)"
            systemctl --user restart money-control-bot
        fi
    fi
done

exit "${PIPESTATUS[0]}"
