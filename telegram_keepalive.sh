#!/usr/bin/env bash
# Keeps the Lumenis Telegram bot running. One copy only (flock); restarts it if it
# crashes, with a growing pause if it keeps failing quickly. Token comes from .env.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY=.venv/bin/python3; [ -x "$PY" ] || PY=python3
mkdir -p logs
exec 9>/tmp/o2_telegram_keepalive.lock
flock -n 9 || exit 0
set -a; [ -f .env ] && . ./.env; set +a
child=
trap 'echo "$(date -Is) keepalive stopping" >> logs/telegram_keepalive.log; [ -n "$child" ] && kill -TERM "$child" 2>/dev/null && wait "$child" 2>/dev/null; exit 0' TERM INT HUP
pause=10
while true; do
  start=$(date +%s)
  echo "$(date -Is) starting telegram_lumenis_bot" >> logs/telegram_keepalive.log
  "$PY" -u telegram_lumenis_bot.py >> logs/telegram.log 2>&1 < /dev/null 9>&- &
  child=$!
  wait "$child"
  code=$?
  child=
  echo "$(date -Is) telegram_lumenis_bot exited ($code)" >> logs/telegram_keepalive.log
  if [ $(( $(date +%s) - start )) -gt 300 ]; then pause=10; else pause=$(( pause * 2 > 600 ? 600 : pause * 2 )); fi
  sleep "$pause"
done
