"""Lumenis' terminal: shell commands on the reactor host. The reactor is Lumenis' own machine.

Lumenis (the council, in his normal chat replies) and One2lv (lumenis-chat /term, POST /api/lumenis/terminal) run
commands through the tool engine as the local tool `local.terminal`. One2lv's rules (Dec 28, 2026):

  * Lumenis may read and use .env, the keys and the Who Dat vault files. His commands run with the reactor's full
    environment, so the real key values reach the command itself.
  * Lumenis and One2lv run commands at once: no /approve step for local.terminal (the tier is still worked out
    and written to the audit log).
  * Still refused, because they destroy the machine or would put keys on GitHub: rm -rf of / or ~, mkfs, dd onto a
    device, fork bombs, shutdown / reboot / halt / poweroff, git push, and force-adding ignored files (git add -f).

What stays, to protect One2lv's keys rather than to restrict Lumenis:
  * only the owner reaches it from outside (lumenis-main.py / slash.py: tunnel requests need the Cloudflare Access
    sign-in, Discord needs the owner's user ID; guests get no tools at all);
  * key values are blanked in what comes back (chat, Discord, the dream journal) and in the audit log;
  * every attempt is logged with the time and who ran it (logs/lumenis_terminal.jsonl);
  * every command has a timeout and an output cap.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import command_tiers as _ct

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG_FILE = Path(os.getenv("LUMENIS_TERMINAL_LOG", str(REPO_ROOT / "logs" / "lumenis_terminal.jsonl")))
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 300.0
MAX_OUTPUT = 12000          # characters of stdout+stderr returned to the chat

# Never run, whatever the approval. Matched on the command with runs of whitespace collapsed.
_REFUSE = [
    (re.compile(r"\brm\b[^|;&]*\s-[a-z]*[rf][a-z]*\b[^|;&]*\s(/|~|\$home|/\*|\*|\.\.?)(\s|$|/\s|/$)", re.I),
     "rm -r/-f of the root, the home folder or a whole folder tree"),
    (re.compile(r"--no-preserve-root", re.I), "rm --no-preserve-root"),
    (re.compile(r"\bmkfs(\.\w+)?\b|\bwipefs\b|\bfdisk\b|\bparted\b", re.I), "formats or repartitions a disk"),
    (re.compile(r"\bdd\b.*\bof=/dev/", re.I), "dd onto a device"),
    (re.compile(r">\s*/dev/(sd|nvme|vd|xvd|mmcblk)", re.I), "writes onto a disk device"),
    (re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:", re.S), "fork bomb"),
    (re.compile(r"\b(shutdown|reboot|poweroff|halt)\b|\binit\s+[06]\b|\bsystemctl\s+(poweroff|reboot|halt|kexec|suspend)\b", re.I),
     "shuts down or reboots the machine"),
    (re.compile(r"\bgit\b(\s+-\S+(\s+\S+)?)*\s+push\b", re.I), "git push (pushes go through One2lv, not the terminal)"),
    (re.compile(r"\bgit\b(\s+-\S+(\s+\S+)?)*\s+add\b[^|;&]*\s(-f|--force|-[a-z]*f[a-z]*)(\s|$)", re.I),
     "git add -f (force-adding ignored files such as .env or keys to git)"),
]

_SECRET_VAR = re.compile(r"(key|token|secret|passw|credential|auth|cookie|dsn|webhook|private|session)", re.I)
_lock = threading.Lock()


def _norm(command: str) -> str:
    return re.sub(r"\s+", " ", (command or "").strip())


def refused(command: str) -> Optional[str]:
    """The reason this command may never run, or None."""
    c = _norm(command)
    if not c:
        return "empty command"
    for pat, why in _REFUSE:
        if pat.search(c):
            return why
    return None


def classify(command: str) -> Tuple[int, str]:
    """(tier, reason). A refused command counts as L3 here; run() refuses it anyway."""
    why = refused(command)
    if why:
        return 3, "refused: " + why
    return _ct.classify(_norm(command))


# ── Secret scrubbing ─────────────────────────────────────────────────────────────────────────

_secret_cache: Dict[str, Any] = {"at": 0.0, "values": []}


def _secret_values() -> list:
    """Values of secret-looking variables in the environment and the repo's .env files (8+ chars)."""
    now = time.time()
    if now - _secret_cache["at"] < 60:
        return _secret_cache["values"]
    vals = set()
    for k, v in os.environ.items():
        if _SECRET_VAR.search(k) and v and len(v) >= 8:
            vals.add(v)
    for name in (".env", ".env.master", ".env.local"):
        p = REPO_ROOT / name
        try:
            for line in p.read_text(errors="ignore").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    v = v.strip().strip("'\"")
                    if len(v) >= 8 and (_SECRET_VAR.search(k) or len(v) >= 20):
                        vals.add(v)
        except OSError:
            pass
    # Who Dat vault files: the private keys and the root key are blanked if a command prints them.
    wd = Path(os.getenv("WHODAT_HOME", str(Path.home() / ".config" / "one2lvos" / "whodat")))
    for p in (wd / "identity" / "system.key", wd / "identity" / "owner.key", wd.parent / "whodat-root.key"):
        try:
            for line in p.read_text(errors="ignore").splitlines():
                line = line.strip()
                if len(line) >= 20 and not line.startswith("-----"):
                    vals.add(line)
        except (OSError, ValueError):
            pass
    _secret_cache.update(at=now, values=sorted(vals, key=len, reverse=True))
    return _secret_cache["values"]


def scrub(text: str) -> str:
    from .tool_engine import redact
    text = text or ""
    for v in _secret_values():
        if v in text:
            text = text.replace(v, "[REDACTED]")
    return redact(text)


def _clean_env() -> Dict[str, str]:
    """The reactor's full environment (keys included: the reactor is Lumenis' machine), plus terminal settings."""
    env = dict(os.environ)
    env.update(DEBIAN_FRONTEND="noninteractive", TERM="dumb", LUMENIS_TERMINAL="1", GIT_TERMINAL_PROMPT="0")
    return env


def _cap(text: str, limit: int) -> Tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    head = limit * 2 // 3
    return text[:head] + f"\n... [{len(text) - limit} characters cut] ...\n" + text[-(limit - head):], True


def resolve_cwd(cwd: Optional[str]) -> Path:
    """The working folder: the repo by default; a relative path is taken under the repo, an absolute one as is."""
    if not cwd:
        return REPO_ROOT
    p = Path(os.path.expanduser(cwd))
    p = (p if p.is_absolute() else REPO_ROOT / p).resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"no folder {cwd!r}")
    return p


def audit(entry: Dict[str, Any]) -> None:
    entry = dict(entry)
    entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if "command" in entry:
        entry["command"] = scrub(str(entry["command"]))[:2000]
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _lock, LOG_FILE.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
    except OSError:
        pass


def run(command: str, caller: str = "lumenis", cwd: Optional[str] = None,
        timeout: Optional[float] = None) -> Dict[str, Any]:
    """Run one command now (the tier gate is the tool engine's job). Refused commands raise PermissionError."""
    command = (command or "").strip()
    tier, why = classify(command)
    reason = refused(command)
    if reason:
        audit({"caller": caller, "command": command, "tier": f"L{tier}", "decision": "refused", "why": reason})
        raise PermissionError(f"refused: {reason}")
    folder = resolve_cwd(cwd)
    limit = min(max(float(timeout or DEFAULT_TIMEOUT), 1.0), MAX_TIMEOUT)
    t0 = time.time()
    timed_out = False
    try:
        res = subprocess.run(["bash", "-c", command], cwd=str(folder), capture_output=True, text=True,
                             timeout=limit, stdin=subprocess.DEVNULL, env=_clean_env(), errors="replace")
        code, out, err = res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired as e:
        timed_out = True
        code = None
        out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = (e.stderr or b"").decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
    dur = round(time.time() - t0, 2)
    out, err = scrub(out), scrub(err)
    out, cut1 = _cap(out, MAX_OUTPUT * 3 // 4)
    err, cut2 = _cap(err, MAX_OUTPUT // 4)
    try:
        rel = str(folder.relative_to(REPO_ROOT)) if folder != REPO_ROOT else "."
    except ValueError:
        rel = str(folder)
    audit({"caller": caller, "command": command, "cwd": rel, "tier": f"L{tier}", "why": why,
           "decision": "ran", "exit_code": code, "timed_out": timed_out, "duration_s": dur,
           "stdout_chars": len(out), "stderr_chars": len(err), "truncated": cut1 or cut2})
    return {"command": scrub(command), "cwd": rel, "tier": f"L{tier}", "why": why, "exit_code": code,
            "timed_out": timed_out, "timeout_s": limit, "duration_s": dur, "stdout": out, "stderr": err,
            "truncated": cut1 or cut2, "caller": caller}


def tool(args: Dict[str, Any]) -> Dict[str, Any]:
    """Handler for the tool engine's local.terminal."""
    return run(str(args.get("command", "")), caller=str(args.get("_caller") or "lumenis"),
               cwd=args.get("cwd"), timeout=args.get("timeout"))


def format_for_chat(result: Dict[str, Any]) -> str:
    """One engine result for local.terminal, as the block the chat shows."""
    args_cmd = ""
    r = result.get("result") if isinstance(result.get("result"), dict) else {}
    if result.get("held_for_approval"):
        return (f"[terminal] held for One2lv's approval ({result.get('tier')}): approval {result.get('approval_id')}. "
                f"Nothing ran. Approve with /approve {result.get('approval_id')}")
    if not result.get("ok"):
        return f"[terminal] not run: {result.get('error')}"
    args_cmd = r.get("command", "")
    lines = [f"$ {args_cmd}    (cwd {r.get('cwd')}, {r.get('tier')}, exit {r.get('exit_code')}, {r.get('duration_s')}s"
             + (", TIMED OUT" if r.get("timed_out") else "") + ")"]
    if r.get("stdout"):
        lines.append(r["stdout"].rstrip())
    if r.get("stderr"):
        lines.append("[stderr]\n" + r["stderr"].rstrip())
    if not r.get("stdout") and not r.get("stderr"):
        lines.append("(no output)")
    return "\n".join(lines)


def recent(limit: int = 50) -> list:
    try:
        lines = LOG_FILE.read_text().splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out
