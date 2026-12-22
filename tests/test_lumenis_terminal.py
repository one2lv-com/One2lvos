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


# refusals: never run, even with approval
for cmd in ["rm -rf /", "rm -rf ~", "sudo rm -fr /*", "rm -r --no-preserve-root /", "mkfs.ext4 /dev/sda1",
            "dd if=/dev/zero of=/dev/sda", ":(){ :|:& };:", "shutdown -h now", "sudo reboot", "systemctl poweroff",
            "git push origin main", "git -C . push", "cat .env", "cat .env.master", "less ~/.ssh/id_rsa",
            "cat /proc/1/environ", "env", "printenv GITHUB_TOKEN", "ls; env", "grep TOKEN x"]:
    check(f"refused: {cmd}", lt.refused(cmd), lt.refused(cmd))

# allowed and tiered
for cmd, tier in [("ls -la", 0), ("git status", 0), ("pip install requests", 2), ("ps aux | grep python", 3),
                  ("rm build/tmp.txt", 3), ("python3 -c 'print(1)'", 3)]:
    t, why = lt.classify(cmd)
    check(f"tier L{tier}: {cmd}", lt.refused(cmd) is None and t == tier, f"got L{t} {why}")

# run: real output, cwd confined, secrets scrubbed, env cleaned, timeout, cap
r = lt.run("echo hello && pwd", caller="one2lv")
check("run echo", r["exit_code"] == 0 and "hello" in r["stdout"] and str(ROOT) in r["stdout"], r)
r = lt.run("echo $FAKE_TEST_API_KEY", caller="one2lv")
check("secret env var not passed to the shell", "supersecretvalue" not in r["stdout"], r["stdout"])
r = lt.run("echo supersecretvalue1234567890 nvapi-ABCDEFGHIJKLMNOPQRSTUV", caller="one2lv")
check("secret values scrubbed from output", "supersecretvalue" not in r["stdout"] and "nvapi-ABCDEF" not in r["stdout"],
      r["stdout"])
r = lt.run("sleep 5", caller="one2lv", timeout=1)
check("timeout", r["timed_out"] and r["exit_code"] is None, r)
r = lt.run("head -c 50000 /dev/zero | tr '\\0' a", caller="one2lv")
check("output cap", r["truncated"] and len(r["stdout"]) < 10000, len(r["stdout"]))
r = lt.run("pwd", caller="one2lv", cwd="lumenis_reactor_core")
check("cwd inside repo", r["stdout"].strip().endswith("lumenis_reactor_core"), r)
try:
    lt.run("pwd", cwd="/etc")
    check("cwd outside repo refused", False)
except PermissionError:
    check("cwd outside repo refused", True)
try:
    lt.run("cat .env")
    check("run refuses .env", False)
except PermissionError:
    check("run refuses .env", True)

# tool engine gate
out = run(te.dispatch("local.terminal", {"command": "ls tests"}, caller="council"))
check("council L0 runs", out["ok"] and "test_lumenis_terminal.py" in out["result"]["stdout"]
      and out["result"]["caller"] == "lumenis", out)
out = run(te.dispatch("local.terminal", {"command": "pip install nothing-here"}, caller="council"))
check("council L2 held", out.get("held_for_approval") and out["tier"] == "L2", out)
aid = out.get("approval_id")
out = run(te.dispatch("local.terminal", {"command": "echo a | cat"}, caller="council"))
check("council L3 held", out.get("held_for_approval") and out["tier"] == "L3", out)
l3 = out.get("approval_id")
out = run(te.dispatch("local.terminal", {"command": "git push origin main"}, caller="council"))
check("council git push refused, not held", out.get("refused") and not out.get("held_for_approval"), out)
out = run(te.dispatch("local.terminal", {"command": "cat .env"}, caller="owner"))
check("owner cat .env refused", out.get("refused"), out)
out = run(te.dispatch("local.terminal", {"command": "echo owner | tr a-z A-Z"}, caller="owner"))
check("owner runs own L3 command", out["ok"] and "OWNER" in out["result"]["stdout"], out)
d = run(te.decide_approval(l3, True, by_owner=True))
check("L3 approval needs code", d.get("decision") == "confirm_needed", d)
d = run(te.decide_approval(l3, True, by_owner=True, confirm_code=d.get("confirm_code")))
check("L3 approved runs, attributed to lumenis", d.get("ran") and d["result"]["ok"]
      and d["result"]["result"]["caller"] == "lumenis" and "a" in d["result"]["result"]["stdout"], d)
d = run(te.decide_approval(aid, False, by_owner=True))
check("L2 denied", d.get("decision") == "denied", d)
d = run(te.decide_approval(l3, True, by_owner=False))
check("non-owner cannot approve", d.get("status") == 403, d)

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
