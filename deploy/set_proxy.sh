#!/usr/bin/env bash
# Подключить бота к Telegram через прокси (когда сервер не достаёт до api.telegram.org напрямую).
# Запуск на сервере от root:
#   wget -qO set_proxy.sh raw.githubusercontent.com/albasettercorp-boop/prostye-shagi-bot/main/deploy/set_proxy.sh && bash set_proxy.sh
# Скрипт спросит IP, порт, логин и пароль прокси (пароль не отображается),
# проверит, что через прокси Telegram открывается, и только тогда впишет TG_PROXY в .env и перезапустит бота.
#   bash /opt/razdatchik_bot/deploy/set_proxy.sh zapas — сохранить ЗАПАСНОЙ прокси (TG_PROXY_BACKUP), бот не перезапускается.
#   Если основной перестанет пускать в Telegram, сторож (watchdog.sh) сам переключит бота на запасной и напишет вам.
set -uo pipefail
VAR=TG_PROXY; [ "${1:-}" = "zapas" ] && VAR=TG_PROXY_BACKUP
ENV=/opt/razdatchik_bot/.env
SVC=razdatchik-bot
TEST_URL=https://api.telegram.org/

[ "$(id -u)" = "0" ] || { echo "Запустите от root"; exit 1; }
[ -f "$ENV" ] || { echo "Нет файла $ENV — сначала установите бота"; exit 1; }

echo "Данные прокси возьмите в личном кабинете продавца прокси (раздел «Мои прокси»)."
echo "Можно вставить строку целиком: IP:порт или IP:порт:логин:пароль"
read -rp "IP прокси: " P_IP
P_IP=$(echo "$P_IP" | tr -d '[:space:]')
P_PORT=""; P_USER=""; P_PASS=""
if [[ "$P_IP" == *:* ]]; then
  IFS=':' read -r _ip _port _user _pass <<< "$P_IP"
  P_IP="$_ip"; P_PORT="$_port"; P_USER="${_user:-}"; P_PASS="${_pass:-}"
  echo "   IP: $P_IP, порт: $P_PORT"
fi
[ -n "$P_PORT" ] || read -rp "Порт (цифры после двоеточия в адресе прокси): " P_PORT
[ -n "$P_USER" ] || read -rp "Логин: " P_USER
[ -n "$P_PASS" ] || { read -rsp "Пароль (символы не видны, это нормально): " P_PASS; echo; }
P_IP=$(echo "$P_IP" | tr -d '[:space:]'); P_PORT=$(echo "$P_PORT" | tr -d '[:space:]')
P_USER=$(echo "$P_USER" | tr -d '[:space:]'); P_PASS=$(printf '%s' "$P_PASS" | tr -d '\r\n')
[[ "$P_PORT" =~ ^[0-9]+$ ]] || { echo "❌ Порт должен быть числом"; exit 1; }

enc() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "$1"; }
CRED="$(enc "$P_USER"):$(enc "$P_PASS")@$P_IP:$P_PORT"

try() {  # $1 — схема для curl, печатает HTTP-код
  curl --noproxy '' -sS -m 25 -o /dev/null -w '%{http_code}' -x "$1://$CRED" "$TEST_URL" 2>/dev/null || true
}

SCHEME=""
echo "==> Проверяю Telegram через прокси (SOCKS5)…"
code=$(try socks5h); echo "   ответ: ${code:-нет}"
if [[ "$code" =~ ^[23] ]]; then SCHEME=socks5
else
  echo "==> Пробую тот же порт как HTTP-прокси…"
  code=$(try http); echo "   ответ: ${code:-нет}"
  [[ "$code" =~ ^[23] ]] && SCHEME=http
fi
if [ -z "$SCHEME" ]; then
  echo "❌ Через этот прокси Telegram не открывается. .env не менял, бот не трогал."
  echo "   Проверьте IP/порт/логин/пароль (порт SOCKS5 и порт HTTPS у продавца разные) и что страна прокси не Россия."
  exit 2
fi
echo "✅ Telegram открывается через прокси ($SCHEME)."

cp -p "$ENV" "$ENV.bak-$(date +%Y%m%d-%H%M%S)"
sed -i "/^[[:space:]]*$VAR=/d" "$ENV"
[ -n "$(tail -c1 "$ENV")" ] && echo >> "$ENV"
echo "$VAR=$SCHEME://$CRED" >> "$ENV"
if [ "$VAR" = TG_PROXY_BACKUP ]; then
  echo "✅ Запасной прокси сохранён. Бота не перезапускаю — он работает через основной."
  echo "   Если основной закроют, сторож за 2–4 минуты переключит бота на запасной и напишет вам в Telegram."
  exit 0
fi
echo "==> Прокси записан в $ENV, перезапускаю бота…"

T=$(date '+%Y-%m-%d %H:%M:%S')
systemctl restart "$SVC"
for i in $(seq 1 30); do
  sleep 2
  if journalctl -u "$SVC" --since "$T" --no-pager 2>/dev/null | grep -q "HTTP-сервер на"; then
    sleep 8
    if ! systemctl is-active --quiet "$SVC"; then break; fi
    echo "✅ Бот подключился к Telegram и работает. Проверьте: напишите боту /start plan2027"
    exit 0
  fi
done
echo "❌ Бот не подтвердил запуск за 60 секунд. Последние строки журнала:"
journalctl -u "$SVC" -n 15 --no-pager
exit 3
