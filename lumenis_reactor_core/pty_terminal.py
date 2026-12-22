"""Real PTY terminal: one forked shell per session, bytes in and out over a websocket.

Used two ways:
  * inside the reactor, as /ws/pty (see lumenis-main.py): off unless ONE2LV_TERMINAL=1 AND
    ONE2LV_TERMINAL_TOKEN is set; owner-only (same channel rule as the other owner routes) plus the token.
  * standalone, `python -m lumenis_reactor_core.pty_terminal` (Termux): binds 127.0.0.1 only and
    requires the same token. ONE2LV_TERMINAL_SHELL picks the shell command
    (e.g. `proot-distro login ubuntu`); default is $SHELL or /bin/bash.

Wire protocol (JSON text frames):
  client -> server  {"type":"auth","token":"..."}  must be the first frame
                    {"type":"input","data":"..."}  {"type":"resize","cols":80,"rows":24}
  server -> client  {"type":"ready","host":"...","shell":"..."}  {"type":"output","data":"..."}
                    {"type":"exit","code":0}  {"type":"error","data":"..."}
Nothing here is simulated: the output is whatever the child process writes to its terminal.
"""
import asyncio
import fcntl
import hmac
import json
import os
import pty
import shlex
import signal
import socket
import struct
import termios

AUTH_TIMEOUT_S = 10


def enabled() -> bool:
    return os.environ.get("ONE2LV_TERMINAL", "").strip() == "1" and bool(os.environ.get("ONE2LV_TERMINAL_TOKEN", "").strip())


def status() -> dict:
    on = os.environ.get("ONE2LV_TERMINAL", "").strip() == "1"
    tok = bool(os.environ.get("ONE2LV_TERMINAL_TOKEN", "").strip())
    return {"flag_on": on, "token_set": tok, "enabled": on and tok, "host": socket.gethostname(),
            "shell": _shell_argv()[0]}


def token_ok(given) -> bool:
    want = os.environ.get("ONE2LV_TERMINAL_TOKEN", "").strip()
    return bool(want) and isinstance(given, str) and hmac.compare_digest(given.encode(), want.encode())


def _shell_argv():
    custom = os.environ.get("ONE2LV_TERMINAL_SHELL", "").strip()
    if custom:
        return shlex.split(custom)
    return [os.environ.get("SHELL") or "/bin/bash", "-l"] if os.path.exists(os.environ.get("SHELL", "/bin/bash")) else ["/bin/sh"]


class PtySession:
    def __init__(self, cols=80, rows=24):
        argv = _shell_argv()
        self.argv = argv
        pid, fd = pty.fork()
        if pid == 0:                       # child
            env = dict(os.environ, TERM="xterm-256color")
            for k in ("ONE2LV_TERMINAL_TOKEN", "NVIDIA_API_KEY", "LLM_API_KEY", "ASTRA_DB_APPLICATION_TOKEN",
                      "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "GITHUB_TOKEN", "DISCORD_BOT_TOKEN"):
                env.pop(k, None)           # the shell does not inherit the reactor's secrets
            try:
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        self.pid, self.fd = pid, fd
        self.resize(cols, rows)
        os.set_blocking(fd, False)

    def resize(self, cols, rows):
        try:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", int(rows), int(cols), 0, 0))
        except Exception:
            pass

    def write(self, data: str):
        os.write(self.fd, data.encode())

    def close(self):
        try:
            os.kill(self.pid, signal.SIGHUP)
        except Exception:
            pass
        try:
            os.close(self.fd)
        except Exception:
            pass
        try:
            os.waitpid(self.pid, os.WNOHANG)
        except Exception:
            pass

    def exit_code(self):
        try:
            p, st = os.waitpid(self.pid, os.WNOHANG)
            if p:
                return os.waitstatus_to_exitcode(st)
        except ChildProcessError:
            return 0
        return None


async def serve_session(recv, send, require_auth=True):
    """recv() -> str|None, send(str). Runs auth, then pumps a PTY until either side ends."""
    if require_auth:
        try:
            first = await asyncio.wait_for(recv(), AUTH_TIMEOUT_S)
            msg = json.loads(first or "{}")
        except Exception:
            await send(json.dumps({"type": "error", "data": "auth required"}))
            return False
        if msg.get("type") != "auth" or not token_ok(msg.get("token")):
            await send(json.dumps({"type": "error", "data": "bad token"}))
            return False
    sess = PtySession()
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def on_readable():
        try:
            chunk = os.read(sess.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b""
        q.put_nowait(chunk)

    loop.add_reader(sess.fd, on_readable)
    await send(json.dumps({"type": "ready", "host": socket.gethostname(), "shell": " ".join(sess.argv)}))
    dec = __import__("codecs").getincrementaldecoder("utf-8")(errors="replace")

    async def pump_out():
        while True:
            chunk = await q.get()
            if not chunk:
                return
            await send(json.dumps({"type": "output", "data": dec.decode(chunk)}))

    async def pump_in():
        while True:
            raw = await recv()
            if raw is None:
                return
            try:
                m = json.loads(raw)
            except Exception:
                continue
            if m.get("type") == "input" and isinstance(m.get("data"), str):
                sess.write(m["data"])
            elif m.get("type") == "resize":
                sess.resize(m.get("cols", 80), m.get("rows", 24))

    t_out, t_in = asyncio.ensure_future(pump_out()), asyncio.ensure_future(pump_in())
    try:
        await asyncio.wait({t_out, t_in}, return_when=asyncio.FIRST_COMPLETED)
        code = None
        for _ in range(20):
            code = sess.exit_code()
            if code is not None:
                break
            await asyncio.sleep(0.05)
        try:
            await send(json.dumps({"type": "exit", "code": code}))
        except Exception:
            pass
    finally:
        for t in (t_out, t_in):
            t.cancel()
        try:
            loop.remove_reader(sess.fd)
        except Exception:
            pass
        sess.close()
    return True


async def _standalone(host, port):
    import websockets

    async def handler(ws):
        async def recv():
            try:
                return await ws.recv()
            except Exception:
                return None
        await serve_session(recv, ws.send, require_auth=True)

    async with websockets.serve(handler, host, port, max_size=1 << 20):
        print(f"pty terminal listening on ws://{host}:{port} (token required)", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    if not os.environ.get("ONE2LV_TERMINAL_TOKEN", "").strip():
        raise SystemExit("ONE2LV_TERMINAL_TOKEN is not set: refusing to start without a token")
    h = os.environ.get("ONE2LV_TERMINAL_HOST", "127.0.0.1")
    if h not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit("refusing to bind anything but loopback")
    asyncio.run(_standalone(h, int(os.environ.get("ONE2LV_TERMINAL_PORT", "8765"))))
