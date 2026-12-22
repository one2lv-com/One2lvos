#!/data/data/com.termux/files/usr/bin/bash
# One2lvOS real terminal for Termux. Run INSIDE Termux (not in the reactor APK).
#   bash setup_terminal.sh          install + create token
#   bash setup_terminal.sh start    start the server (background, loopback only)
#   bash setup_terminal.sh stop     stop it
#   bash setup_terminal.sh status
# The server is lumenis_reactor_core/pty_terminal.py: a real PTY over a websocket on 127.0.0.1:8765, token required.
# Its shell is `proot-distro login ubuntu`, i.e. a real Ubuntu in Termux.
# NOT tested on a phone by the author. Read it before you run it.
set -eu
HOME_DIR="${HOME:-/data/data/com.termux/files/home}"
DIR="$HOME_DIR/.one2lv_terminal"
ENVF="$DIR/terminal.env"
PIDF="$DIR/server.pid"
LOGF="$DIR/server.log"
PORT="${ONE2LV_TERMINAL_PORT:-8765}"
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"

case "${1:-install}" in
install)
  mkdir -p "$DIR"; chmod 700 "$DIR"
  pkg update -y
  pkg install -y python proot-distro termux-api openssl
  # Ubuntu: skip if you already have one. Check what you have with: proot-distro list
  if ! proot-distro list 2>/dev/null | grep -qi 'ubuntu.*installed'; then
    proot-distro install ubuntu
  fi
  echo "--- Ubuntu inside proot-distro says:"
  proot-distro login ubuntu -- sh -c '. /etc/os-release; echo "$PRETTY_NAME"' || true
  echo "(You expected Ubuntu 24.04. If it says something else, run 'proot-distro list' and install the 24.04 alias your proot-distro offers, then set ONE2LV_TERMINAL_SHELL in $ENVF.)"
  pip install --upgrade websockets
  SRC="${PTY_SRC:-$SELF_DIR/../lumenis_reactor_core/pty_terminal.py}"
  [ -f "$SRC" ] || { echo "Cannot find pty_terminal.py. Put it next to this script's repo or set PTY_SRC=/path/to/pty_terminal.py"; exit 1; }
  cp "$SRC" "$DIR/pty_terminal.py"
  cp "$0" "$DIR/ctl.sh"; chmod 700 "$DIR/ctl.sh"       # the app's optional Termux button calls: bash ~/.one2lv_terminal/ctl.sh start
  if [ ! -f "$ENVF" ]; then
    TOKEN="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"
    umask 077
    {
      echo "ONE2LV_TERMINAL_TOKEN=$TOKEN"
      echo "ONE2LV_TERMINAL_PORT=$PORT"
      echo "ONE2LV_TERMINAL_HOST=127.0.0.1"
      echo "ONE2LV_TERMINAL_SHELL=proot-distro login ubuntu"
    } > "$ENVF"
    echo "Your terminal token (also saved in $ENVF, mode 600):"
    echo "  $TOKEN"
    echo "Type it into the terminal page. Anyone with it AND access to 127.0.0.1:$PORT on this phone gets a shell."
  fi
  echo "Install done. Start with: bash $0 start"
  echo "Keep Termux alive: swipe-notification 'Acquire wakelock' in Termux, or run: termux-wake-lock"
  echo "Also disable battery optimisation for Termux in Android settings, or Android will kill the server."
  ;;
start)
  [ -f "$ENVF" ] || { echo "run install first"; exit 1; }
  if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "already running (pid $(cat "$PIDF"))"; exit 0; fi
  command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock || true
  set -a; . "$ENVF"; set +a
  nohup python "$DIR/pty_terminal.py" >"$LOGF" 2>&1 &
  echo $! > "$PIDF"
  sleep 1
  if kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "running on ws://127.0.0.1:$PORT (pid $(cat "$PIDF"))"; else echo "failed, see $LOGF"; tail -5 "$LOGF"; exit 1; fi
  ;;
stop)
  if [ -f "$PIDF" ]; then kill "$(cat "$PIDF")" 2>/dev/null || true; rm -f "$PIDF"; fi
  command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock || true
  echo stopped
  ;;
status)
  if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then echo "running (pid $(cat "$PIDF"))"; else echo "not running"; fi
  ;;
*) echo "usage: $0 [install|start|stop|status]"; exit 1;;
esac
