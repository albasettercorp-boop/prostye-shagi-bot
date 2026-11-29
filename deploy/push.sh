#!/usr/bin/env bash
# Выкладка кода на VPS и запуск server_setup.sh. Запускать с компьютера, где есть SSH-доступ к серверу:
#   bash deploy/push.sh root@<IP_сервера> <домен>
# Пример:
#   bash deploy/push.sh root@203.0.113.10 pay.example.ru
# Секреты (.env), виртуальное окружение и база (data/) НЕ копируются.
# Запускать только после «да» Владимира.
set -euo pipefail
TARGET="${1:-}"; DOMAIN="${2:-}"
[ -n "$TARGET" ] && [ -n "$DOMAIN" ] || { echo "Использование: bash deploy/push.sh root@IP домен"; exit 1; }
cd "$(dirname "$0")/.."
rsync -az --exclude '.env' --exclude '.venv/' --exclude 'data/' --exclude '__pycache__/' \
      --exclude '.pytest_cache/' ./ "$TARGET:/tmp/razdatchik_bot_src/"
ssh "$TARGET" "bash /tmp/razdatchik_bot_src/deploy/server_setup.sh '$DOMAIN' /tmp/razdatchik_bot_src"
