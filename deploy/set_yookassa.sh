#!/usr/bin/env bash
# Принимать оплату через ЮKassa. Запуск на сервере от root:
#   bash /opt/razdatchik_bot/deploy/set_yookassa.sh            — спросит shopId и секретный ключ и включит ЮKassa
#   bash /opt/razdatchik_bot/deploy/set_yookassa.sh robokassa  — вернуть оплату через Robokassa
# Ключ не печатается на экране и не попадает в журнал; пишется только в /opt/razdatchik_bot/.env.
# Ключ live_… — настоящие оплаты; test_… — тестовый магазин ЮKassa (деньги не списываются).
set -uo pipefail
source /opt/razdatchik_bot/deploy/lib.sh
ENV="$APP/.env"
[ "$(id -u)" = "0" ] || { echo "Запустите от root"; exit 1; }
[ -f "$ENV" ] || { echo "Нет $ENV"; exit 1; }

setvar() {  # setvar ИМЯ значение — заменить строку в .env (или добавить)
  sed -i "/^[[:space:]]*$1=/d" "$ENV"
  [ -n "$(tail -c1 "$ENV")" ] && echo >> "$ENV"
  printf '%s=%s\n' "$1" "$2" >> "$ENV"
}

cp -p "$ENV" "$ENV.bak-$(date +%Y%m%d-%H%M%S)"
OLD_PROVIDER=$(envval PAYMENT_PROVIDER); OLD_PROVIDER=${OLD_PROVIDER:-robokassa}

if [ "${1:-}" = "robokassa" ]; then
  setvar PAYMENT_PROVIDER robokassa
  echo "==> Возвращаю оплату через Robokassa и перезапускаю бота…"
  if restart_and_wait; then echo "✅ Оплата снова через Robokassa."; exit 0; fi
  echo "❌ Бот не поднялся:"; journalctl -u "$SVC" -n 20 --no-pager; exit 3
fi

echo "Данные — в кабинете ЮKassa (yookassa.ru): «Интеграция» → «Ключи API»."
echo "shopId — число вверху страницы. Секретный ключ начинается с live_ (если ключа нет — «Выпустить ключ»)."
while true; do
  read -rp "shopId: " SHOP; SHOP=$(printf '%s' "$SHOP" | tr -d ' \r\n')
  [[ "$SHOP" =~ ^[0-9]+$ ]] && break; echo "   shopId — только цифры, введите ещё раз"
done
while true; do
  read -rsp "Секретный ключ (символы не видны — это нормально): " KEY; echo
  KEY=$(printf '%s' "$KEY" | tr -d ' \r\n')
  [[ "$KEY" =~ ^(live|test)_[A-Za-z0-9_-]+$ ]] && break; echo "   ключ должен начинаться с live_ или test_, введите ещё раз"
done

echo "==> Проверяю ключ в ЮKassa…"
# ключ передаём через stdin, а не в аргументах команды (их видно в списке процессов)
CODE=$(printf 'user = "%s:%s"\n' "$SHOP" "$KEY" | curl -s -o /dev/null -w '%{http_code}' -K - https://api.yookassa.ru/v3/me)
if [ "$CODE" != "200" ]; then
  echo "❌ ЮKassa не приняла shopId и ключ (ответ $CODE). Проверьте их в кабинете. Ничего не менял."; exit 1
fi

setvar YK_SHOP_ID "$SHOP"
setvar YK_SECRET_KEY "'$KEY'"
setvar PAYMENT_PROVIDER yookassa
chmod 600 "$ENV"; chown "$APP_USER:$APP_USER" "$ENV"
unset KEY

echo "==> Проверяю настройки…"
if ! runuser -u "$APP_USER" -- env ENV_FILE="$ENV" bash -c "cd $APP && .venv/bin/python -m app.main --check"; then
  echo "❌ Настройки не прошли проверку (см. выше). Возвращаю прежнюю кассу ($OLD_PROVIDER)."
  setvar PAYMENT_PROVIDER "$OLD_PROVIDER"; restart_and_wait; exit 2
fi
echo "==> Включаю ЮKassa и перезапускаю бота…"
if restart_and_wait; then
  BASE=$(envval PUBLIC_BASE_URL)
  echo "✅ Оплата теперь через ЮKassa. Бот прислал тебе «Бот запущен. … ЮKassa»."
  echo "   Последний шаг в кабинете ЮKassa: «Интеграция» → «HTTP-уведомления»:"
  echo "   URL: $BASE/yookassa/notify   и галочка «payment.succeeded»."
  echo "   Вернуть Robokassa: bash $APP/deploy/set_yookassa.sh robokassa"
  exit 0
fi
echo "❌ Бот не поднялся — возвращаю прежнюю кассу ($OLD_PROVIDER):"
journalctl -u "$SVC" -n 20 --no-pager
setvar PAYMENT_PROVIDER "$OLD_PROVIDER"; restart_and_wait
exit 3
