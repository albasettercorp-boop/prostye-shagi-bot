#!/usr/bin/env bash
# Один раз включает автообновление и сторожа (от root):
#   wget -qO install_autoupdate.sh raw.githubusercontent.com/albasettercorp-boop/prostye-shagi-bot/main/deploy/install_autoupdate.sh && bash install_autoupdate.sh
set -uo pipefail
APP=/opt/razdatchik_bot
REPO=albasettercorp-boop/prostye-shagi-bot
[ "$(id -u)" = "0" ] || { echo "Запустите от root"; exit 1; }
[ -f "$APP/.env" ] || { echo "Бот не установлен"; exit 1; }
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
echo "==> Скачиваю свежую версию"
curl -fsSL -m 180 "https://codeload.github.com/$REPO/tar.gz/main" | tar -xz -C "$TMP" --strip-components=1 || { echo "❌ Не скачалось"; exit 1; }
install -d "$APP/deploy"
cp "$TMP"/deploy/{lib.sh,auto_update.sh,watchdog.sh} "$APP/deploy/"
chmod +x "$APP"/deploy/*.sh
for u in razdatchik-update.service razdatchik-update.timer razdatchik-watchdog.service razdatchik-watchdog.timer; do
  install -m 644 "$TMP/deploy/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
echo "==> Ставлю свежую версию бота и проверяю запуск (до 2 минут)…"
rm -f /var/lib/razdatchik/deployed_sha /var/lib/razdatchik/failed_sha
if bash "$APP/deploy/auto_update.sh"; then
  systemctl enable --now razdatchik-update.timer razdatchik-watchdog.timer >/dev/null 2>&1
  echo "✅ Готово: бот на последней версии, автообновление (каждые 3 мин) и сторож (каждые 2 мин) включены."
  echo "   Дальше сервер обновляется и чинится сам — команды вводить не нужно."
else
  systemctl enable --now razdatchik-watchdog.timer >/dev/null 2>&1
  echo "❌ Свежая версия не запустилась, вернул прошлую. Сторож включён. Последние строки журнала:"
  journalctl -u razdatchik-bot -n 20 --no-pager
fi
