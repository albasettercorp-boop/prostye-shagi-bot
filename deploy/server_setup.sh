#!/usr/bin/env bash
# Установка/обновление бота «Простые шаги» на VPS (Ubuntu 22.04/24.04). Запуск от root:
#   bash server_setup.sh <домен> [папка_с_кодом]
# Пример:
#   bash /tmp/razdatchik_bot_src/deploy/server_setup.sh pay.example.ru /tmp/razdatchik_bot_src
#
# Скрипт идемпотентный: повторный запуск = обновление кода. Существующие .env и data/ не трогает.
# Ничего чужого не останавливает: если порты 80/443 заняты другим веб-сервером — остановится и скажет.
set -euo pipefail

DOMAIN="${1:-}"
SRC="${2:-$(cd "$(dirname "$0")/.." && pwd)}"
APP_DIR=/opt/razdatchik_bot
APP_USER=razdatchik
SERVICE=razdatchik-bot

say() { printf '\n==> %s\n' "$*"; }
die() { printf '\n[ОШИБКА] %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Запустите от root (sudo bash $0 ...)"
[ -n "$DOMAIN" ] || die "Укажите домен: bash $0 pay.example.ru"
[ -f "$SRC/app/main.py" ] || die "Не нашёл код в $SRC"
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || echo "[!] Скрипт проверялся для Ubuntu, у вас: ${PRETTY_NAME:-?}"

say "Проверка DNS: $DOMAIN должен указывать на этот сервер"
MYIP=$(curl -4 -s --max-time 5 https://ifconfig.me || true)
DNSIP=$(getent ahostsv4 "$DOMAIN" | awk 'NR==1{print $1}' || true)
echo "IP сервера: ${MYIP:-не определён}; A-запись $DOMAIN: ${DNSIP:-нет}"
if [ -z "$DNSIP" ] || { [ -n "$MYIP" ] && [ "$MYIP" != "$DNSIP" ]; }; then
  echo "[!] A-запись домена не указывает на этот сервер. HTTPS-сертификат не выпустится, пока DNS не обновится."
fi

say "Пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q curl rsync ca-certificates debian-keyring debian-archive-keyring apt-transport-https gnupg

say "Python 3.11+"
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    PY=$(command -v "$c"); break
  fi
done
if [ -z "$PY" ]; then
  apt-get install -y -q python3.11 python3.11-venv || die "Не удалось поставить python3.11 (Ubuntu 22.04: пакет в universe)"
  PY=$(command -v python3.11)
fi
PYVER=$("$PY" -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
apt-get install -y -q "python${PYVER}-venv" || true
echo "Использую $PY ($PYVER)"

say "Пользователь и код в $APP_DIR"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR/data"
rsync -a --exclude '.env' --exclude '.venv/' --exclude 'data/' --exclude '__pycache__/' \
      --exclude '.pytest_cache/' --exclude 'status.md' "$SRC/" "$APP_DIR/"
[ -d "$APP_DIR/.venv" ] || "$PY" -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

if [ ! -f "$APP_DIR/.env" ]; then
  say "Создаю .env из .env.example (секреты нужно вписать вручную)"
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  SECRET=$("$APP_DIR/.venv/bin/python" -c 'import secrets; print(secrets.token_hex(32))')
  sed -i "s|^PUBLIC_BASE_URL=.*|PUBLIC_BASE_URL=https://$DOMAIN|" "$APP_DIR/.env"
  sed -i "s|^OFFER_URL=.*|OFFER_URL=https://$DOMAIN/offer.html|" "$APP_DIR/.env"
  sed -i "s|^PRIVACY_URL=.*|PRIVACY_URL=https://$DOMAIN/privacy.html|" "$APP_DIR/.env"
  sed -i "s|^LINK_SECRET=.*|LINK_SECRET=$SECRET|" "$APP_DIR/.env"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"
chmod 600 "$APP_DIR/.env"

say "Caddy (HTTPS)"
BUSY=$(ss -ltnpH '( sport = :80 or sport = :443 )' 2>/dev/null | grep -v caddy || true)
if [ -n "$BUSY" ]; then
  echo "$BUSY"
  die "Порты 80/443 занимает другой веб-сервер (см. выше). Я его не трогаю. Либо остановите его, либо добавьте в его конфиг проксирование $DOMAIN -> 127.0.0.1:8080 и запустите скрипт снова с SKIP_CADDY=1."
fi
if [ "${SKIP_CADDY:-0}" != "1" ]; then
  if ! command -v caddy >/dev/null; then
    # официальная инструкция: https://caddyserver.com/docs/install#debian-ubuntu-raspbian
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' > /etc/apt/sources.list.d/caddy-stable.list
    chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -q
    apt-get install -y -q caddy
  fi
  mkdir -p /etc/caddy/sites
  sed "s|__DOMAIN__|$DOMAIN|" "$APP_DIR/deploy/Caddyfile.site" > /etc/caddy/sites/razdatchik.caddy
  # Если Let's Encrypt недоступен с сервера, можно положить готовый сертификат в /etc/caddy/certs/ —
  # тогда Caddy берёт его, а не выпускает новый.
  if [ -f /etc/caddy/certs/fullchain.pem ] && [ -f /etc/caddy/certs/privkey.pem ]; then
    sed -i "s|^\(\s*\)encode gzip|\1tls /etc/caddy/certs/fullchain.pem /etc/caddy/certs/privkey.pem\n\1encode gzip|" /etc/caddy/sites/razdatchik.caddy
  fi
  if grep -q '/usr/share/caddy' /etc/caddy/Caddyfile 2>/dev/null; then
    cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%s)"
    printf 'import sites/*.caddy\n' > /etc/caddy/Caddyfile   # заменяем только стандартную заглушку пакета
  elif ! grep -q 'import sites/\*.caddy' /etc/caddy/Caddyfile 2>/dev/null; then
    printf '\nimport sites/*.caddy\n' >> /etc/caddy/Caddyfile
  fi
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
  systemctl enable caddy >/dev/null
  systemctl reload caddy || systemctl restart caddy
fi
if command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then
  ufw allow 80/tcp >/dev/null; ufw allow 443/tcp >/dev/null
fi

say "systemd-сервис $SERVICE"
install -m 644 "$APP_DIR/deploy/razdatchik-bot.service" "/etc/systemd/system/$SERVICE.service"
install -m 755 "$APP_DIR/deploy/backup.sh" /etc/cron.daily/razdatchik-backup
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null

say "Проверка конфигурации"
if runuser -u "$APP_USER" -- env ENV_FILE="$APP_DIR/.env" bash -c "cd $APP_DIR && .venv/bin/python -m app.main --check"; then
  systemctl restart "$SERVICE"
  sleep 3
  systemctl --no-pager --lines=15 status "$SERVICE" || true
  echo
  echo "Готово. Журнал: journalctl -u $SERVICE -f"
else
  echo
  echo "Сервис НЕ запущен: заполните $APP_DIR/.env (nano $APP_DIR/.env), затем: systemctl restart $SERVICE"
fi

cat <<EOF

Адреса для кабинета Robokassa (Технические настройки магазина), метод POST:
  Result URL:  https://$DOMAIN/robokassa/result
  Success URL: https://$DOMAIN/robokassa/success
  Fail URL:    https://$DOMAIN/robokassa/fail
Проверка сервера: curl https://$DOMAIN/health   (ответ: ok)
EOF
