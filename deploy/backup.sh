#!/bin/sh
# Ежедневная копия базы бота (кладётся в /etc/cron.daily/razdatchik-backup). Хранит 14 копий.
set -e
cd /opt/razdatchik_bot
mkdir -p data/backups
/opt/razdatchik_bot/.venv/bin/python - << 'PY'
import sqlite3, datetime
src = sqlite3.connect("data/bot.sqlite3")
dst = sqlite3.connect(f"data/backups/bot-{datetime.date.today():%Y-%m-%d}.sqlite3")
src.backup(dst); dst.close(); src.close()
PY
ls -1t data/backups/bot-*.sqlite3 | tail -n +15 | xargs -r rm -f
chown -R razdatchik:razdatchik data/backups
