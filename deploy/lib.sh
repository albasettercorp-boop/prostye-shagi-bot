# Общие функции для auto_update.sh и watchdog.sh (подключается через source).
APP=/opt/razdatchik_bot
SVC=razdatchik-bot
APP_USER=razdatchik
STATE=/var/lib/razdatchik
mkdir -p "$STATE"

envval() {  # значение переменной из .env (последнее), без кавычек и пробелов по краям
  grep -E "^[[:space:]]*$1=" "$APP/.env" 2>/dev/null | tail -1 | cut -d= -f2- | sed -e 's/^[[:space:]"'"'"']*//' -e 's/[[:space:]"'"'"']*$//' | tr -d '\r'
}

log() { echo "$(date '+%F %T') $*" >> "$STATE/events.log"; echo "$*"; }

tg_notify() {  # сообщение админам бота в Telegram (через туннель/прокси из TG_PROXY, если он задан)
  local token admins proxy a
  token=$(envval BOT_TOKEN); admins=$(envval ADMIN_IDS | tr ',;' '  ')
  proxy=$(envval TG_PROXY); proxy=${proxy/socks5:\/\//socks5h://}
  [ -n "$token" ] || return 0
  for a in $admins; do
    curl --noproxy '' -sS -m 20 ${proxy:+-x "$proxy"} -o /dev/null \
      --data-urlencode "chat_id=$a" --data-urlencode "text=$1" \
      "https://api.telegram.org/bot$token/sendMessage" 2>/dev/null || true
  done
}

tg_reach() {  # tg_reach "<прокси или пусто>" — 0, если через него открывается api.telegram.org
  local p=${1/socks5:\/\//socks5h://}
  [[ "$(curl --noproxy '' -sS -m 20 ${p:+-x "$p"} -o /dev/null -w '%{http_code}' https://api.telegram.org/ 2>/dev/null)" =~ ^[23] ]]
}

setenv() {  # setenv ИМЯ значение — заменить строку в .env (или добавить)
  sed -i "/^[[:space:]]*$1=/d" "$APP/.env"
  [ -n "$(tail -c1 "$APP/.env")" ] && echo >> "$APP/.env"
  printf '%s=%s\n' "$1" "$2" >> "$APP/.env"
}

restart_and_wait() {  # 0 — бот полностью поднялся (Telegram + HTTP) и не упал в течение 8 с
  local T i
  T=$(date '+%Y-%m-%d %H:%M:%S')
  systemctl restart "$SVC"
  for i in $(seq 1 45); do
    sleep 2
    if journalctl -u "$SVC" --since "$T" --no-pager 2>/dev/null | grep -q "HTTP-сервер на"; then
      sleep 8
      systemctl is-active --quiet "$SVC" && ! journalctl -u "$SVC" --since "$T" --no-pager | grep -q "Failed with result"
      return
    fi
    journalctl -u "$SVC" --since "$T" --no-pager 2>/dev/null | grep -q "Failed with result" && return 1
  done
  return 1
}
