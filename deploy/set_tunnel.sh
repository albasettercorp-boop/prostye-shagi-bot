#!/usr/bin/env bash
# Бот на российском сервере выходит в Telegram через ваш зарубежный сервер (зашифрованный SSH-туннель).
# Ничего покупать не нужно. Запуск на сервере бота от root:
#   wget -qO set_tunnel.sh raw.githubusercontent.com/albasettercorp-boop/prostye-shagi-bot/main/deploy/set_tunnel.sh && bash set_tunnel.sh
# Что делает:
#   1) создаёт отдельный ключ для туннеля;
#   2) один раз (по паролю зарубежного сервера) кладёт ключ туда с жёстким ограничением:
#      этим ключом можно ТОЛЬКО открыть соединение до api.telegram.org:443 — ни команд, ни входа в консоль;
#   3) поднимает туннель как службу tg-tunnel (сама переподключается при обрыве и после перезагрузки);
#   4) проверяет, что Telegram открывается, и только тогда включает туннель в боте и перезапускает его.
set -uo pipefail
ENV=/opt/razdatchik_bot/.env
SVC=razdatchik-bot
TUN=tg-tunnel
KEY=/root/.ssh/tg_tunnel
LPORT=1080
DEF_HOST=94.156.115.206

[ "$(id -u)" = "0" ] || { echo "Запустите от root"; exit 1; }
[ -f "$ENV" ] || { echo "Нет файла $ENV — сначала установите бота"; exit 1; }

read -rp "IP зарубежного сервера [Enter = $DEF_HOST]: " R_HOST; R_HOST=$(echo "${R_HOST:-$DEF_HOST}" | tr -d '[:space:]')
read -rp "Пользователь на нём [Enter = root]: " R_USER; R_USER=$(echo "${R_USER:-root}" | tr -d '[:space:]')
read -rp "SSH-порт [Enter = 22]: " R_PORT; R_PORT=$(echo "${R_PORT:-22}" | tr -d '[:space:]')
[[ "$R_PORT" =~ ^[0-9]+$ ]] || { echo "❌ Порт должен быть числом"; exit 1; }
DEST="$R_USER@$R_HOST"
OPTS=(-p "$R_PORT" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)

echo "==> Ключ для туннеля"
mkdir -p /root/.ssh && chmod 700 /root/.ssh
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "tg-tunnel@$(hostname)" -f "$KEY"
PUB=$(cat "$KEY.pub")
LINE="restrict,port-forwarding,permitopen=\"api.telegram.org:443\",command=\"/bin/false\" $PUB"

key_ok() {  # 255 — не пустили; любой другой код — вход по ключу прошёл (команда принудительно /bin/false)
  ssh "${OPTS[@]}" -i "$KEY" -o BatchMode=yes -o IdentitiesOnly=yes "$DEST" true </dev/null >/dev/null 2>&1
  [ $? -ne 255 ]
}

if key_ok; then
  echo "   ключ уже добавлен на $R_HOST"
else
  echo "==> Сейчас один раз спросит пароль от зарубежного сервера ($DEST). Символы не видны — это нормально."
  ssh "${OPTS[@]}" -o PubkeyAuthentication=no -o PreferredAuthentications=password,keyboard-interactive "$DEST" \
    "umask 077; mkdir -p ~/.ssh; grep -qF '$PUB' ~/.ssh/authorized_keys 2>/dev/null || echo '$LINE' >> ~/.ssh/authorized_keys"
  if ! key_ok; then
    echo "❌ Не удалось добавить ключ на $R_HOST (пароль не подошёл или вход по паролю там выключен)."
    echo "   Бот и .env не трогал. Напишите Claude — подскажу, как добавить ключ по-другому."
    exit 2
  fi
  echo "✅ Ключ добавлен"
fi

echo "==> Служба туннеля $TUN"
cat > /etc/systemd/system/$TUN.service <<EOF
[Unit]
Description=SSH-туннель до api.telegram.org через $R_HOST (для $SVC)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/ssh -N -D 127.0.0.1:$LPORT -i $KEY -p $R_PORT -o IdentitiesOnly=yes -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new $DEST
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now $TUN >/dev/null 2>&1
systemctl restart $TUN

echo "==> Проверяю Telegram через туннель…"
code=""
for i in $(seq 1 10); do
  sleep 2
  code=$(curl --noproxy '' -sS -m 20 -o /dev/null -w '%{http_code}' -x socks5h://127.0.0.1:$LPORT https://api.telegram.org/ 2>/dev/null || true)
  [[ "$code" =~ ^[23] ]] && break
done
if ! [[ "$code" =~ ^[23] ]]; then
  echo "❌ Через туннель Telegram не открывается (ответ: ${code:-нет}). Бот и .env не трогал. Журнал туннеля:"
  journalctl -u $TUN -n 15 --no-pager
  exit 3
fi
echo "✅ Telegram открывается через $R_HOST"

cp -p "$ENV" "$ENV.bak-$(date +%Y%m%d-%H%M%S)"
sed -i '/^[[:space:]]*TG_PROXY=/d' "$ENV"
[ -n "$(tail -c1 "$ENV")" ] && echo >> "$ENV"
echo "TG_PROXY=socks5://127.0.0.1:$LPORT" >> "$ENV"
echo "==> Туннель включён в боте, перезапускаю бота…"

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
exit 4
