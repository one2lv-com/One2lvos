"""Offline tests for Lumenis' terminal (lumenis_terminal.py) and its tool-engine gate (local.terminal)."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="term_test_")
os.environ["TOOL_ENGINE_DIR"] = TMP
os.environ["LUMENIS_TERMINAL_LOG"] = os.path.join(TMP, "term.jsonl")
os.environ["FAKE_TEST_API_KEY"] = "supersecretvalue1234567890"

from lumenis_reactor_core import lumenis_terminal as lt  # noqa: E402
from lumenis_reactor_core import tool_engine as te  # noqa: E402

results = []


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


# refusals that stay (destroy the machine, or would put keys on GitHub)
for cmd in ["rm -rf /", "rm -rf ~", "sudo rm -fr /*", "rm -r --no-preserve-root /", "mkfs.ext4 /dev/sda1",
            "dd if=/dev/zero of=/dev/sda", ":(){ :|:& };:", "shutdown -h now", "sudo reboot", "systemctl poweroff",
            "git push origin main", "git -C . push", "git add -f .env", "git add --force keys/x.pem"]:
    check(f"refused: {cmd}", lt.refused(cmd), lt.refused(cmd))

# One2lv's rules (Dec 28 2026): .env, keys, Who Dat vault files and env dumps are allowed
for cmd in ["cat .env", "cat .env.master", "less ~/.ssh/id_rsa", "cat /proc/1/environ", "env", "printenv GITHUB_TOKEN",
            "ls; env", "grep TOKEN x", "cat ~/.config/one2lvos/whodat-root.key", "python3 -m whodat secret list",
            "git add tests/x.py", "git status"]:
    check(f"allowed: {cmd}", lt.refused(cmd) is None, lt.refused(cmd))

# tiers are still worked out (for the audit log)
for cmd, tier in [("ls -la", 0), ("git status", 0), ("pip install requests", 2), ("ps aux | grep python", 3),
                  ("rm build/tmp.txt", 3), ("python3 -c 'print(1)'", 3)]:
    t, why = lt.classify(cmd)
    check(f"tier L{tier}: {cmd}", lt.refused(cmd) is None and t == tier, f"got L{t} {why}")

# run: real output, full env, secrets scrubbed in the output, timeout, cap
r = lt.run("echo hello && pwd", caller="one2lv")
check("run echo", r["exit_code"] == 0 and "hello" in r["stdout"] and str(ROOT) in r["stdout"], r)
r = lt.run("echo $FAKE_TEST_API_KEY", caller="one2lv")
check("secret env var reaches the shell but is blanked in output",
      "supersecretvalue" not in r["stdout"] and "[REDACTED]" in r["stdout"], r["stdout"])
r = lt.run('[ "$FAKE_TEST_API_KEY" = supersecretvalue1234567890 ] && echo REAL', caller="one2lv")
check("command sees the real key value", r["stdout"].strip() == "REAL", r)
r = lt.run("echo supersecretvalue1234567890 nvapi-ABCDEFGHIJKLMNOPQRSTUV", caller="one2lv")
check("secret values scrubbed from output", "supersecretvalue" not in r["stdout"] and "nvapi-ABCDEF" not in r["stdout"],
      r["stdout"])
envf = ROOT / ".env"
if envf.exists():
    r = lt.run("cat .env | head -50", caller="lumenis")
    vals = [l.split("=", 1)[1].strip().strip("'\"") for l in envf.read_text(errors="ignore").splitlines()[:50]
            if "=" in l and not l.lstrip().startswith("#")]
    vals = [v for v in vals if len(v) >= 20]
    check("cat .env runs, values blanked", r["exit_code"] == 0 and not any(v in r["stdout"] for v in vals), r["stdout"][:200])
r = lt.run("sleep 5", caller="one2lv", timeout=1)
check("timeout", r["timed_out"] and r["exit_code"] is None, r)
r = lt.run("head -c 50000 /dev/zero | tr '\\0' a", caller="one2lv")
check("output cap", r["truncated"] and len(r["stdout"]) < 10000, len(r["stdout"]))
r = lt.run("pwd", caller="one2lv", cwd="lumenis_reactor_core")
check("cwd inside repo", r["stdout"].strip().endswith("lumenis_reactor_core"), r)
r = lt.run("pwd", caller="one2lv", cwd="/tmp")
check("cwd outside repo allowed", r["stdout"].strip() == "/tmp", r)
try:
    lt.run("git push origin main")
    check("run refuses git push", False)
except PermissionError:
    check("run refuses git push", True)

# tool engine gate: council and owner run at once, nothing held
out = run(te.dispatch("local.terminal", {"command": "ls tests"}, caller="council"))
check("council L0 runs", out["ok"] and "test_lumenis_terminal.py" in out["result"]["stdout"]
      and out["result"]["caller"] == "lumenis", out)
out = run(te.dispatch("local.terminal", {"command": "echo a | tr a-z A-Z"}, caller="council"))
check("council L3 runs without approval", out["ok"] and not out.get("held_for_approval") and out["tier"] == "L3"
      and "A" in out["result"]["stdout"], out)
out = run(te.dispatch("local.terminal", {"command": "pip --version"}, caller="council"))
check("council runs without approval (pip)", out["ok"] and not out.get("held_for_approval"), out)
out = run(te.dispatch("local.terminal", {"command": "cat .env.example | head -3"}, caller="council"))
check("council reads env files", out["ok"], out)
out = run(te.dispatch("local.terminal", {"command": "git push origin main"}, caller="council"))
check("council git push refused, not held", out.get("refused") and not out.get("held_for_approval"), out)
out = run(te.dispatch("local.terminal", {"command": "echo owner | tr a-z A-Z"}, caller="owner"))
check("owner runs L3 command", out["ok"] and "OWNER" in out["result"]["stdout"], out)
out = run(te.dispatch("local.terminal", {"command": "echo a | cat"}, caller="autonomis"))
check("autonomis still held at L3", out.get("held_for_approval"), out)
aid = out.get("approval_id")
d = run(te.decide_approval(aid, True, by_owner=False))
check("non-owner cannot approve", d.get("status") == 403, d)
d = run(te.decide_approval(aid, False, by_owner=True))
check("owner can deny", d.get("decision") == "denied", d)

# outside callers: the tunnel without the owner's Access sign-in is a guest (lumenis-main handle_chat forces guest)
from lumenis_reactor_core import slash as _slash  # noqa: E402
check("tunnel, no sign-in: not owner", not _slash.owner_from_ws({"cf-connecting-ip": "1.2.3.4"}, {}))
check("tunnel, Access sign-in: owner", _slash.owner_from_ws({"cf-connecting-ip": "1.2.3.4",
                                                             "cf-access-authenticated-user-email": "o@x"}, {}))
check("discord_owner via tunnel: not owner", not _slash.owner_from_ws({"cf-connecting-ip": "1.2.3.4"},
                                                                      {"identity": "discord_owner"}))
check("guest flag: not owner", not _slash.owner_from_ws({}, {"guest": True}))
out = run(_slash.handle("/term echo hi", owner=False, compass=None, channel="discord"))
check("/term refused for non-owner", "owner-only" in (out or ""), out)
out = run(_slash.handle("/term cat .env.example | head -2", owner=True, compass=None, channel="chat"))
check("/term runs for owner", (out or "").startswith("$ cat .env.example"), out)
src = (ROOT / "lumenis-main.py").read_text()
check("handle_chat forces guest without owner sign-in", "if not guest and not _slash.owner_from_ws(ws.headers, msg):" in src)

# Lumenis' own terminal calls in chat: the request is detected and its commands are planned
from lumenis_reactor_core import itt as _itt  # noqa: E402
check("terminal request detected", bool(_itt._TERMINAL_RE.search("please use your terminal to run git status")))
check("story is not a terminal request", not _itt._TERMINAL_RE.search("tell me a story about a starship"))
check("plan: words after run", _itt._explicit_commands(
    "Lumenis, please use your terminal to run git log --oneline -3 and tell me what it printed.") == ["git log --oneline -3"])
check("plan: backticks", _itt._explicit_commands("in your terminal run `ls tests | wc -l` then report") == ["ls tests | wc -l"])
check("plan: nothing spelled out", _itt._explicit_commands("check your terminal for me") == [])

# audit log: every attempt, timestamped, attributed, no secrets
log = [json.loads(x) for x in Path(os.environ["LUMENIS_TERMINAL_LOG"]).read_text().splitlines()]
check("audit has entries", len(log) >= 10, len(log))
check("audit timestamped + attributed", all(e.get("ts") and e.get("caller") for e in log))
check("audit records refusals", any(e["decision"] == "refused" for e in log))
check("audit has no secret values", "supersecretvalue" not in Path(os.environ["LUMENIS_TERMINAL_LOG"]).read_text())
check("chat format", lt.format_for_chat(run(te.dispatch("local.terminal", {"command": "echo fmt"}, caller="owner")))
      .startswith("$ echo fmt"))

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
