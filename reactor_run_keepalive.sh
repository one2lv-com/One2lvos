#!/usr/bin/env bash
# Keeps the Lumenis reactor (port 8000) running; restarts it if it exits.
cd "$(dirname "$(readlink -f "$0")")" || exit 1
PY=.venv/bin/python3; [ -x "$PY" ] || PY=python3
mkdir -p logs
exec 9>/tmp/o2_reactor_run.lock
flock -n 9 || exit 0
set -a; [ -f .env ] && . ./.env; set +a
child=
trap '[ -n "$child" ] && kill -TERM "$child" 2>/dev/null && wait "$child" 2>/dev/null; exit 0' TERM INT HUP
pause=5
while true; do
  start=$(date +%s)
  echo "$(date -Is) starting reactor" >> logs/reactor_keepalive.log
  "$PY" -m uvicorn lumenis-main:app --host 127.0.0.1 --port 8000 >> logs/reactor.log 2>&1 < /dev/null 9>&- &
  child=$!; wait "$child"; code=$?; child=
  echo "$(date -Is) reactor exited ($code)" >> logs/reactor_keepalive.log
  if [ $(( $(date +%s) - start )) -gt 300 ]; then pause=5; else pause=$(( pause * 2 > 300 ? 300 : pause * 2 )); fi
  sleep "$pause"
done
