#!/usr/bin/env bash
# Установка бота «Простые шаги» на сервер одной командой (от root):
#   wget raw.githubusercontent.com/albasettercorp-boop/prostye-shagi-bot/main/install.sh
#   bash install.sh
# Что делает:
#   1) показывает, что сейчас занимает порты 80/443, и останавливает старый сайт;
#   2) скачивает свежий код бота с GitHub;
#   3) запускает deploy/server_setup.sh (Python, Caddy с HTTPS, systemd, ежедневная копия базы).
# Секреты (токен бота, пароли Robokassa) скрипт не знает — их вписывают в /opt/razdatchik_bot/.env вручную.
set -euo pipefail
DOMAIN="${DOMAIN:-semyavkadre.ru}"
REPO_TGZ="https://github.com/albasettercorp-boop/prostye-shagi-bot/archive/refs/heads/main.tar.gz"
LOG=/root/install_prostye_shagi.log
exec > >(tee -a "$LOG") 2>&1
echo "==== $(date) установка «Простые шаги» для $DOMAIN"

echo "==> Что сейчас слушает порты 80/443:"
ss -ltnpH '( sport = :80 or sport = :443 )' || true

echo "==> Останавливаю старый сайт (всё, что занимает 80/443 и 8080 — порт бота, кроме Caddy и самого бота)"
for pid in $(ss -ltnpH '( sport = :80 or sport = :443 or sport = :8080 )' | grep -oP 'pid=\K[0-9]+' | sort -u || true); do
  # процесс мог уже завершиться вместе с остановленным сервисом — тогда пропускаем
  name=$(ps -o comm= -p "$pid" 2>/dev/null | tr -d ' ' || true)
  unit=$(ps -o unit= -p "$pid" 2>/dev/null | tr -d ' ' || true)
  [ -z "$name" ] && continue
  echo "   PID $pid: $name ($unit)"
  [ "$name" = "caddy" ] && continue
  [ "$unit" = "razdatchik-bot.service" ] && continue
  if [ "$name" = "docker-proxy" ] && command -v docker >/dev/null; then
    for c in $(docker ps --format '{{.ID}} {{.Ports}}' | grep -E ':(80|443)->' | awk '{print $1}'); do
      echo "   останавливаю docker-контейнер $c"
      docker update --restart=no "$c" >/dev/null || true
      docker stop "$c" >/dev/null || true
    done
    continue
  fi
  if [ -n "$unit" ] && [ "$unit" != "-" ] && [[ "$unit" == *.service ]]; then
    echo "   systemctl stop/disable $unit"
    systemctl stop "$unit" || true
    systemctl disable "$unit" >/dev/null 2>&1 || true
  else
    echo "   kill $pid"
    kill "$pid" || true
  fi
done

# Если старый сайт обслуживал сам Caddy — убираем его блок, чтобы не было двух сайтов на одном домене
if [ -f /etc/caddy/Caddyfile ] && grep -q "$DOMAIN" /etc/caddy/Caddyfile; then
  cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.old-site.$(date +%s)"
  printf 'import sites/*.caddy\n' > /etc/caddy/Caddyfile
  echo "==> Старый конфиг Caddy сохранён рядом (Caddyfile.old-site.*) и заменён"
fi

echo "==> Скачиваю код бота"
cd /root
rm -rf prostye-shagi-bot-main bot.tgz
apt-get install -y -q wget >/dev/null 2>&1 || true
wget -q -O bot.tgz "$REPO_TGZ"
tar xzf bot.tgz

bash /root/prostye-shagi-bot-main/deploy/server_setup.sh "$DOMAIN" /root/prostye-shagi-bot-main || true

ENVF=/opt/razdatchik_bot/.env
if [ -f "$ENVF" ]; then
  sed -i "s|^RK_MERCHANT_LOGIN=.*|RK_MERCHANT_LOGIN=semyavkadre|" "$ENVF"
  sed -i "s|^CONSENT_MODE=.*|CONSENT_MODE=click|" "$ENVF"
fi

echo
echo "==== Итог"
echo "Порты 80/443 сейчас:"; ss -ltnpH '( sport = :80 or sport = :443 )' || true
echo "Сервис бота: $(systemctl is-active razdatchik-bot 2>/dev/null || true)"
echo "Дальше: впишите токен бота и ваш Telegram ID:  nano $ENVF   затем  systemctl restart razdatchik-bot"
echo "Журнал установки: $LOG"
