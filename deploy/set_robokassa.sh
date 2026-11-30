#!/usr/bin/env bash
# Включить боевой режим Robokassa (настоящие оплаты). Запуск на сервере от root:
#   bash /opt/razdatchik_bot/deploy/set_robokassa.sh          — спросит боевые пароли №1 и №2 и включит боевой режим
#   bash /opt/razdatchik_bot/deploy/set_robokassa.sh test     — вернуть тестовый режим (деньги не списываются)
# Пароли не печатаются на экране и не попадают в журнал; пишутся только в /opt/razdatchik_bot/.env.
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

if [ "${1:-}" = "test" ]; then
  setvar RK_IS_TEST 1
  echo "==> Возвращаю ТЕСТОВЫЙ режим и перезапускаю бота…"
  if restart_and_wait; then echo "✅ Тестовый режим включён — оплаты не списывают деньги."; exit 0; fi
  echo "❌ Бот не поднялся:"; journalctl -u "$SVC" -n 20 --no-pager; exit 3
fi

[ -n "$(envval RK_MERCHANT_LOGIN)" ] || { echo "❌ В .env пустой RK_MERCHANT_LOGIN (идентификатор магазина)"; exit 1; }
echo "Боевые пароли — в кабинете Robokassa: магазин → Технические настройки → «Пароль #1» и «Пароль #2»."
echo "Это НЕ тестовые пароли. Символы при вводе не видны — это нормально."
read_pw() {
  local v
  while true; do
    read -rsp "$1: " v; echo
    v=$(printf '%s' "$v" | tr -d '\r\n')
    if [ -z "$v" ]; then echo "   пусто — введите ещё раз"; continue; fi
    if [[ "$v" =~ [[:space:]\'\"\\] ]]; then echo "   в пароле пробел или кавычка — смените пароль в кабинете на буквы и цифры"; continue; fi
    printf '%s' "$v"; return
  done
}
P1=$(read_pw "Пароль #1")
P2=$(read_pw "Пароль #2")
if [ "$P1" = "$P2" ]; then echo "❌ Пароли #1 и #2 совпадают — в Robokassa они должны быть разными. Ничего не менял."; exit 1; fi
if [ "$P1" = "$(envval RK_TEST_PASSWORD1)" ] || [ "$P2" = "$(envval RK_TEST_PASSWORD2)" ]; then
  echo "❌ Это тестовые пароли. Нужны боевые (верхний блок технических настроек). Ничего не менял."; exit 1
fi

setvar RK_PASSWORD1 "'$P1'"
setvar RK_PASSWORD2 "'$P2'"
setvar RK_IS_TEST 0
chmod 600 "$ENV"; chown "$APP_USER:$APP_USER" "$ENV"
unset P1 P2

echo "==> Проверяю настройки…"
if ! runuser -u "$APP_USER" -- env ENV_FILE="$ENV" bash -c "cd $APP && .venv/bin/python -m app.main --check"; then
  echo "❌ Настройки не прошли проверку (см. выше). Возвращаю тестовый режим."
  setvar RK_IS_TEST 1; restart_and_wait; exit 2
fi
echo "==> Включаю БОЕВОЙ режим и перезапускаю бота…"
if restart_and_wait; then
  echo "✅ Боевой режим включён: оплаты настоящие. Бот прислал тебе «Бот запущен. БОЕВОЙ режим Robokassa»."
  echo "   Вернуть тестовый: bash $APP/deploy/set_robokassa.sh test"
  exit 0
fi
echo "❌ Бот не поднялся — возвращаю тестовый режим:"
journalctl -u "$SVC" -n 20 --no-pager
setvar RK_IS_TEST 1; restart_and_wait
exit 3
