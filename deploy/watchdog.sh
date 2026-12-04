#!/usr/bin/env bash
# Сторож бота «Простые шаги» (таймер razdatchik-watchdog.timer, раз в 2 минуты):
#  1) туннель до Telegram жив? нет — переподключает;
#  2) бот запущен и отвечает по HTTP (приём оплат Robokassa)? нет — перезапускает;
#  3) бот сам отмечает связь с Telegram раз в минуту (data/heartbeat); отметка старше 6 минут — перезапуск.
# После любого исправления пишет админам в Telegram. Во время автообновления ничего не делает.
set -uo pipefail
source /opt/razdatchik_bot/deploy/lib.sh

exec 9>"$STATE/lock"
flock -n 9 || exit 0
NOW=$(date +%s)
LAST=$(cat "$STATE/watchdog_last_fix" 2>/dev/null || echo 0)
[ $((NOW - LAST)) -lt 300 ] && exit 0      # после исправления даём 5 минут подняться
PORT=$(envval HTTP_PORT); PORT=${PORT:-8080}
fixed=""

if [ -f /etc/systemd/system/tg-tunnel.service ] && [[ "$(envval TG_PROXY)" == socks5://127.0.0.1:* ]]; then
  tg_ok() { [[ "$(curl --noproxy '' -sS -m 20 -o /dev/null -w '%{http_code}' -x socks5h://127.0.0.1:1080 https://api.telegram.org/ 2>/dev/null)" =~ ^[23] ]]; }
  if ! tg_ok && ! { sleep 10; tg_ok; }; then
    systemctl restart tg-tunnel; sleep 8
    if tg_ok; then fixed+="туннель до Telegram был недоступен — переподключил. "
    else fixed+="туннель до Telegram недоступен даже после переподключения (немецкий сервер выключен или не оплачен?). "; fi
  fi
fi

# Основной прокси перестал пускать в Telegram, а запасной (TG_PROXY_BACKUP) пускает — меняем их местами.
MAIN=$(envval TG_PROXY); BACKUP=$(envval TG_PROXY_BACKUP)
if [ -n "$MAIN" ] && [ -n "$BACKUP" ] && [[ "$MAIN" != socks5://127.0.0.1:* ]] \
   && ! tg_reach "$MAIN" && ! { sleep 10; tg_reach "$MAIN"; }; then
  if tg_reach "$BACKUP"; then
    cp -p "$APP/.env" "$APP/.env.bak-$(date +%Y%m%d-%H%M%S)"
    setenv TG_PROXY "$BACKUP"; setenv TG_PROXY_BACKUP "$MAIN"
    chmod 600 "$APP/.env"; chown "$APP_USER:$APP_USER" "$APP/.env"
    if restart_and_wait; then fixed+="основной прокси перестал пускать в Telegram — переключил бота на запасной, работает. Замените сломанный: bash $APP/deploy/set_proxy.sh zapas. "
    else fixed+="основной прокси закрыт, переключил на запасной, но бот не поднялся — нужна проверка. "; fi
  else
    fixed+="Telegram недоступен ни через основной, ни через запасной прокси. "
  fi
fi

active_since=$(date -d "$(systemctl show -p ActiveEnterTimestamp --value "$SVC")" +%s 2>/dev/null || echo "$NOW")
hb=$(cat "$APP/data/heartbeat" 2>/dev/null || echo 0)
reason=""
if ! systemctl is-active --quiet "$SVC"; then reason="бот не был запущен"
elif ! curl -fsS -m 10 "http://127.0.0.1:$PORT/health" 2>/dev/null | grep -q ok; then reason="бот не отвечал на сайте (приём оплат)"
elif [ $((NOW - active_since)) -gt 420 ] && [ $((NOW - hb)) -gt 360 ]; then reason="бот потерял связь с Telegram"
fi
if [ -n "$reason" ]; then
  if restart_and_wait; then fixed+="$reason — перезапустил, работает. "
  else fixed+="$reason — перезапуск не помог, нужна проверка. "; fi
fi

if [ -n "$fixed" ]; then
  echo "$NOW" > "$STATE/watchdog_last_fix"
  log "Сторож: $fixed"
  tg_notify "🛠 Сторож бота: $fixed"
fi
