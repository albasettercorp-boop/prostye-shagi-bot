#!/usr/bin/env bash
# Проверка и починка бота «Простые шаги» на сервере (от root):
#   wget -qO doctor.sh raw.githubusercontent.com/albasettercorp-boop/prostye-shagi-bot/main/deploy/doctor.sh && bash doctor.sh
# 1) освобождает порт бота (8080), если его занял посторонний процесс (например, старый сайт);
# 2) перезапускает бота и ждёт, пока он ПОЛНОСТЬЮ поднимется (Telegram + HTTP для Robokassa);
# 3) печатает итог: ✅ или ❌ с журналом.
set -uo pipefail
SVC=razdatchik-bot
ENV=/opt/razdatchik_bot/.env
PORT=$(grep -E '^[[:space:]]*HTTP_PORT=' "$ENV" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '[:space:]"')
PORT=${PORT:-8080}
[ "$(id -u)" = "0" ] || { echo "Запустите от root"; exit 1; }

echo "==> Останавливаю бота"
systemctl stop "$SVC"
sleep 1

echo "==> Кто занимает порт $PORT:"
pids=$(ss -ltnpH "( sport = :$PORT )" | grep -oP 'pid=\K[0-9]+' | sort -u || true)
if [ -z "$pids" ]; then
  echo "   никто — порт свободен"
fi
for pid in $pids; do
  name=$(ps -o comm= -p "$pid" 2>/dev/null | tr -d ' ' || true)
  unit=$(ps -o unit= -p "$pid" 2>/dev/null | tr -d ' ' || true)
  cmd=$(ps -o args= -p "$pid" 2>/dev/null | cut -c1-150 || true)
  [ -z "$name" ] && continue
  echo "   PID $pid: $name, служба: ${unit:--}"
  echo "   команда: $cmd"
  if [ "$name" = "docker-proxy" ] && command -v docker >/dev/null; then
    for c in $(docker ps --format '{{.ID}} {{.Ports}}' | grep -E ":$PORT->" | awk '{print $1}'); do
      echo "   останавливаю docker-контейнер $c"
      docker update --restart=no "$c" >/dev/null 2>&1 || true
      docker stop "$c" >/dev/null 2>&1 || true
    done
  elif [ -n "$unit" ] && [ "$unit" != "-" ] && [[ "$unit" == *.service ]] && [ "$unit" != "$SVC.service" ]; then
    echo "   останавливаю и отключаю службу $unit"
    systemctl stop "$unit" || true
    systemctl disable "$unit" >/dev/null 2>&1 || true
  else
    echo "   завершаю процесс $pid"
    kill "$pid" 2>/dev/null || true
    sleep 2
    kill -9 "$pid" 2>/dev/null || true
  fi
done
sleep 1
if ss -ltnH "( sport = :$PORT )" | grep -q .; then
  echo "❌ Порт $PORT всё ещё занят:"; ss -ltnp "( sport = :$PORT )"; exit 2
fi

echo "==> Запускаю бота и жду полного старта (до 90 с)…"
T=$(date '+%Y-%m-%d %H:%M:%S')
systemctl start "$SVC"
for i in $(seq 1 45); do
  sleep 2
  log=$(journalctl -u "$SVC" --since "$T" --no-pager 2>/dev/null)
  if echo "$log" | grep -q "HTTP-сервер на"; then
    sleep 8   # убедиться, что не упал сразу после старта
    if systemctl is-active --quiet "$SVC" && ! journalctl -u "$SVC" --since "$T" --no-pager | grep -q "Failed with result"; then
      echo "✅ Бот полностью запущен: Telegram на связи, приём оплат Robokassa работает."
      echo "   Проверьте: напишите боту /start plan2027"
      exit 0
    fi
  fi
  if echo "$log" | grep -q "Failed with result"; then break; fi
done
echo "❌ Бот не поднялся. Последние строки журнала:"
journalctl -u "$SVC" -n 25 --no-pager
exit 3
