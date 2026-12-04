#!/usr/bin/env bash
# Автообновление бота «Простые шаги»: раз в 3 минуты (таймер razdatchik-update.timer) проверяет ветку main
# на GitHub; если там новая версия — ставит её, перезапускает бота и проверяет полный старт.
# Не поднялся — возвращает прошлую версию. Об итоге пишет админам в Telegram.
# .env, data/, платные файлы (files/*/paid_*) и видео-уроки (files/*/*.mp4) не трогает.
set -uo pipefail
source /opt/razdatchik_bot/deploy/lib.sh
REPO=albasettercorp-boop/prostye-shagi-bot

exec 9>"$STATE/lock"
flock -n 9 || exit 0

SHA=$(curl -fsS -m 20 -H 'Accept: application/vnd.github.sha' "https://api.github.com/repos/$REPO/commits/main" 2>/dev/null) || exit 0
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || exit 0
[ "$SHA" = "$(cat "$STATE/deployed_sha" 2>/dev/null)" ] && exit 0
[ "$SHA" = "$(cat "$STATE/failed_sha" 2>/dev/null)" ] && exit 0
S=${SHA:0:7}
log "Новая версия $S — обновляю"

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
if ! curl -fsSL -m 180 "https://codeload.github.com/$REPO/tar.gz/$SHA" | tar -xz -C "$TMP" --strip-components=1 \
   || [ ! -f "$TMP/app/main.py" ]; then
  log "Не удалось скачать $S — попробую в следующий раз"; exit 0
fi

tar -C "$APP" -czf "$STATE/prev.tgz" --exclude=./.venv --exclude=./data --exclude=./.env --exclude='./files/*/paid_*' --exclude='./files/*/*.mp4' . 2>/dev/null
REQ_OLD=$(sha256sum "$APP/requirements.txt" 2>/dev/null | cut -c1-64)
rsync -a --exclude '.env' --exclude '.venv/' --exclude 'data/' --exclude '__pycache__/' \
      --exclude '.pytest_cache/' --exclude 'status.md' "$TMP/" "$APP/"
if [ "$(sha256sum "$APP/requirements.txt" | cut -c1-64)" != "$REQ_OLD" ]; then
  "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt" || log "pip install завершился с ошибкой"
fi
chown -R "$APP_USER:$APP_USER" "$APP"; chmod 600 "$APP/.env"
chmod +x "$APP"/deploy/*.sh
for u in razdatchik-bot.service razdatchik-update.service razdatchik-update.timer razdatchik-watchdog.service razdatchik-watchdog.timer; do
  [ -f "$APP/deploy/$u" ] && ! cmp -s "$APP/deploy/$u" "/etc/systemd/system/$u" && install -m 644 "$APP/deploy/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload

ok=0
if runuser -u "$APP_USER" -- env ENV_FILE="$APP/.env" bash -c "cd $APP && .venv/bin/python -m app.main --check" >/dev/null 2>&1; then
  restart_and_wait && ok=1
fi
if [ "$ok" = 1 ]; then
  echo "$SHA" > "$STATE/deployed_sha"
  log "✅ Обновлено до $S, бот работает"
  tg_notify "🔄 Бот обновлён до версии $S и работает."
  exit 0
fi

log "❌ Версия $S не запустилась — возвращаю прошлую"
# Если причина — нет связи с Telegram (а не сама версия), не помечаем её плохой: поставится, когда связь вернётся.
if tg_reach "$(envval TG_PROXY)"; then echo "$SHA" > "$STATE/failed_sha"; else log "Telegram недоступен — повторю обновление позже"; fi
tar -C "$APP" -xzf "$STATE/prev.tgz"
chown -R "$APP_USER:$APP_USER" "$APP"; chmod 600 "$APP/.env"
if restart_and_wait; then
  tg_notify "⚠️ Обновление $S не запустилось — вернул прошлую версию, бот работает."
else
  tg_notify "❌ Обновление $S не запустилось, и прошлая версия тоже не поднялась. Нужна проверка."
fi
exit 1
