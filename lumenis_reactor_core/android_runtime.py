"""Android runtime on the reactor host: boot an Android emulator, install APKs, launch apps, see the screen.

The reactor VM has no KVM and no binder kernel modules, so Waydroid/redroid cannot run and the emulator runs
with software CPU emulation (-accel off). It is slow (minutes to boot, minutes per install) but real. The
default image is ARM (armeabi-v7a, Android 7.1), so ARM-only APKs install without translation. Newer emulator
builds refuse ARM images on x86 hosts, so ANDROID_EMULATOR_ROOT points to an older emulator build.

Nothing starts at reactor boot. The emulator starts only on POST /api/android/boot and runs as one instance
(lock file + pid file); stopping it never touches the reactor, the watchdog or Autonomis.

Routes (owner only), prefix /api/android:
  GET  /status                     emulator process, adb device, boot state, Android version, ABI
  POST /boot                       start the emulator (returns at once; poll /status)
  POST /stop                       stop it
  POST /install?path=<file>        adb install -r an APK already on the reactor host (under the home folder)
  POST /install?name=<x.apk>       ...or the request body is the APK (raw bytes)
  GET  /packages?third_party=1     installed packages
  POST /launch {package}           start an app's launcher activity
  POST /uninstall {package}
  GET  /screen.png                 screenshot
  POST /tap {x,y} | /text {text} | /key {key}
  GET  /jobs/{id}                  result of a long install
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

HOME = Path.home()
SDK = Path(os.getenv("ANDROID_SDK_ROOT_PLATFORM", str(HOME / "android-sdk")))
EMU_ROOT = Path(os.getenv("ANDROID_EMULATOR_ROOT", str(HOME / "android-old")))
AVD = os.getenv("ANDROID_AVD", "t_android_25_google_apis_armeabi_v7a")
STATE_DIR = Path(os.getenv("ANDROID_RUNTIME_DIR", str(HOME / ".one2lv_android")))
UPLOAD_DIR = STATE_DIR / "uploads"
PID_FILE = STATE_DIR / "emulator.pid"
LOG_FILE = STATE_DIR / "emulator.log"
INSTALL_TIMEOUT = int(os.getenv("ANDROID_INSTALL_TIMEOUT", "1500"))
MAX_APK = 300 * 1024 * 1024
_PKG = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")


def adb_path() -> str:
    p = SDK / "platform-tools" / "adb"
    return str(p) if p.exists() else (shutil.which("adb") or str(p))


def emulator_path() -> Path:
    return EMU_ROOT / "emulator" / "emulator"


def _adb(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run([adb_path(), *args], capture_output=True, text=True, timeout=timeout, errors="replace")


def _pid() -> Optional[int]:
    try:
        pid = int(PID_FILE.read_text().strip())
        os.kill(pid, 0)
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="ignore")
        return pid if ("emulator" in cmd or "qemu" in cmd) else None
    except (OSError, ValueError):
        return None


def _qemu_running() -> List[int]:
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                cmd = (d / "cmdline").read_bytes().decode(errors="ignore")
            except OSError:
                continue
            if "qemu-system" in cmd and AVD in cmd:
                out.append(int(d.name))
    return out


def device() -> Optional[str]:
    try:
        r = _adb("devices", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in r.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[0].startswith("emulator-"):
            return parts[0] + ("" if parts[1] == "device" else f" ({parts[1]})")
    return None


def _prop(name: str) -> str:
    try:
        return _adb("shell", "getprop", name, timeout=15).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def status() -> Dict[str, Any]:
    running = bool(_pid() or _qemu_running())
    dev = device() if running else None
    online = bool(dev and "(" not in dev)
    booted = online and _prop("sys.boot_completed") == "1"
    out = {"emulator_running": running, "device": dev, "booted": booted, "avd": AVD,
           "emulator": str(emulator_path()), "emulator_installed": emulator_path().exists(),
           "acceleration": "none (no KVM on this host; software CPU emulation, slow)",
           "binder": Path("/dev/binder").exists() or Path("/dev/binderfs").exists()}
    if booted:
        out.update(android=_prop("ro.build.version.release"), sdk=_prop("ro.build.version.sdk"),
                   abi=_prop("ro.product.cpu.abilist") or _prop("ro.product.cpu.abi"))
    try:
        out["log_tail"] = LOG_FILE.read_text(errors="ignore").splitlines()[-3:]
    except OSError:
        out["log_tail"] = []
    return out


def boot() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if _pid() or _qemu_running():
        return {"started": False, "note": "already running", **status()}
    if not emulator_path().exists():
        raise RuntimeError(f"no emulator at {emulator_path()} (set ANDROID_EMULATOR_ROOT)")
    env = dict(os.environ, ANDROID_SDK_ROOT=str(EMU_ROOT), ANDROID_AVD_HOME=str(HOME / ".android" / "avd"))
    cmd = [str(emulator_path()), "-avd", AVD, "-no-window", "-no-audio", "-no-boot-anim", "-accel", "off",
           "-gpu", "swiftshader_indirect", "-no-snapshot-save", "-memory", "2048", "-cores", "4"]
    with open(LOG_FILE, "ab") as log:
        p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                             start_new_session=True, cwd=str(EMU_ROOT))
    PID_FILE.write_text(str(p.pid))
    try:
        _adb("start-server", timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"started": True, "pid": p.pid, "note": "booting; software emulation takes several minutes"}


def stop() -> Dict[str, Any]:
    stopped = []
    try:
        if device():
            _adb("emu", "kill", timeout=15)
            time.sleep(3)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for pid in set(filter(None, [_pid(), *_qemu_running()])):
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                continue
        stopped.append(pid)
    PID_FILE.unlink(missing_ok=True)
    return {"stopped": stopped}


def _need_booted():
    if not status()["booted"]:
        raise RuntimeError("Android is not booted yet (POST /api/android/boot, then wait for booted=true)")


def apk_info(path: Path) -> Dict[str, Any]:
    bt = sorted((SDK / "build-tools").glob("*/aapt"))
    info: Dict[str, Any] = {"file": path.name, "bytes": path.stat().st_size}
    if bt:
        r = subprocess.run([str(bt[-1]), "dump", "badging", str(path)], capture_output=True, text=True, timeout=60)
        m = re.search(r"package: name='([^']+)'.*?versionName='([^']*)'", r.stdout)
        if m:
            info.update(package=m.group(1), version=m.group(2))
        m = re.search(r"sdkVersion:'(\d+)'", r.stdout)
        info["min_sdk"] = int(m.group(1)) if m else None
        m = re.search(r"native-code: (.+)", r.stdout)
        info["abis"] = re.findall(r"'([^']+)'", m.group(1)) if m else []
    return info


def install(path: Path) -> Dict[str, Any]:
    path = path.resolve()
    if not path.is_file() or path.suffix.lower() != ".apk":
        raise ValueError("not an .apk file")
    try:
        path.relative_to(HOME)
    except ValueError:
        raise PermissionError("APK must be under the home folder")
    _need_booted()
    t0 = time.time()
    info = apk_info(path)
    try:
        r = _adb("install", "-r", str(path), timeout=INSTALL_TIMEOUT)
        out = (r.stdout + r.stderr).strip()
        code = r.returncode
    except subprocess.TimeoutExpired:
        out, code = f"adb install did not finish within {INSTALL_TIMEOUT}s", None
    err = re.search(r"(INSTALL_[A-Z_]+|Failure \[[^\]]+\])", out)
    return {"ok": code == 0 and "Success" in out, "apk": info, "adb_exit": code, "adb_output": out[-2000:],
            "error_code": err.group(1) if err else None, "duration_s": round(time.time() - t0, 1)}


def packages(third_party: bool = True) -> List[str]:
    _need_booted()
    r = _adb("shell", "pm", "list", "packages", *(["-3"] if third_party else []), timeout=120)
    return sorted(l.split(":", 1)[1].strip() for l in r.stdout.splitlines() if l.startswith("package:"))


def launch(pkg: str) -> Dict[str, Any]:
    if not _PKG.match(pkg or ""):
        raise ValueError("bad package name")
    _need_booted()
    r = _adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", timeout=120)
    out = (r.stdout + r.stderr).strip()
    return {"ok": "Events injected: 1" in out, "output": out[-1000:]}


def uninstall(pkg: str) -> Dict[str, Any]:
    if not _PKG.match(pkg or ""):
        raise ValueError("bad package name")
    _need_booted()
    r = _adb("uninstall", pkg, timeout=300)
    out = (r.stdout + r.stderr).strip()
    return {"ok": "Success" in out, "output": out[-500:]}


def screenshot() -> bytes:
    _need_booted()
    r = subprocess.run([adb_path(), "exec-out", "screencap", "-p"], capture_output=True, timeout=120)
    if not r.stdout.startswith(b"\x89PNG"):
        raise RuntimeError("screencap failed: " + r.stderr.decode(errors="ignore")[:200])
    return r.stdout


def input_event(kind: str, body: Dict[str, Any]) -> Dict[str, Any]:
    _need_booted()
    if kind == "tap":
        args = ["tap", str(int(body.get("x", 0))), str(int(body.get("y", 0)))]
    elif kind == "text":
        t = re.sub(r"[^A-Za-z0-9 .,@:/_-]", "", str(body.get("text", "")))[:200].replace(" ", "%s")
        args = ["text", t]
    elif kind == "key":
        k = str(body.get("key", ""))
        if not re.match(r"^(KEYCODE_[A-Z0-9_]+|\d{1,3})$", k):
            raise ValueError("key must be KEYCODE_* or a number")
        args = ["keyevent", k]
    else:
        raise ValueError("unknown input")
    r = _adb("shell", "input", *args, timeout=60)
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()[-300:]}


# ── Routes ──────────────────────────────────────────────────────────────────────────────────────────────────────

router = APIRouter(prefix="/api/android", tags=["android-runtime"])
_jobs: Dict[str, Dict[str, Any]] = {}


def _owner(request: Request):
    h = request.headers
    if h.get("cf-connecting-ip") and not (h.get("cf-access-jwt-assertion") or h.get("cf-access-authenticated-user-email")):
        raise HTTPException(403, "owner sign-in (Cloudflare Access) required")


async def _call(fn, *a):
    try:
        return JSONResponse(await asyncio.to_thread(fn, *a))
    except (ValueError, PermissionError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except Exception as e:
        return JSONResponse({"error": f"{type(e).__name__}: {str(e)[:300]}"}, status_code=500)


async def _body(request: Request) -> Dict[str, Any]:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


@router.get("/status")
async def r_status(request: Request):
    _owner(request)
    return await _call(status)


@router.post("/boot")
async def r_boot(request: Request):
    _owner(request)
    return await _call(boot)


@router.post("/stop")
async def r_stop(request: Request):
    _owner(request)
    return await _call(stop)


@router.post("/install")
async def r_install(request: Request, path: str = "", name: str = ""):
    """Starts the install as a job (software emulation: installs take minutes); poll /jobs/{id}."""
    _owner(request)
    if path:
        target = Path(os.path.expanduser(path))
    else:
        data = await request.body()
        if not data or len(data) > MAX_APK or data[:2] != b"PK":
            return JSONResponse({"error": "send the APK as the request body (zip data, up to 300 MB) or ?path="},
                                status_code=400)
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name or "upload.apk")
        target = UPLOAD_DIR / (safe if safe.lower().endswith(".apk") else safe + ".apk")
        target.write_bytes(data)
    jid = uuid.uuid4().hex[:10]
    _jobs[jid] = {"id": jid, "state": "running", "apk": target.name, "started": time.time()}

    async def work():
        try:
            _jobs[jid].update(state="done", result=await asyncio.to_thread(install, target))
        except Exception as e:
            _jobs[jid].update(state="failed", error=f"{type(e).__name__}: {e}")
    asyncio.create_task(work())
    return JSONResponse(_jobs[jid], status_code=202)


@router.get("/jobs/{jid}")
async def r_job(jid: str, request: Request):
    _owner(request)
    j = _jobs.get(jid)
    return JSONResponse(j) if j else JSONResponse({"error": "unknown job"}, status_code=404)


@router.get("/packages")
async def r_packages(request: Request, third_party: int = 1):
    _owner(request)
    return await _call(lambda: {"packages": packages(bool(third_party))})


@router.post("/launch")
async def r_launch(request: Request):
    _owner(request)
    return await _call(launch, (await _body(request)).get("package", ""))


@router.post("/uninstall")
async def r_uninstall(request: Request):
    _owner(request)
    return await _call(uninstall, (await _body(request)).get("package", ""))


@router.get("/screen.png")
async def r_screen(request: Request):
    _owner(request)
    try:
        return Response(await asyncio.to_thread(screenshot), media_type="image/png", headers={"Cache-Control": "no-store"})
    except Exception as e:
        return JSONResponse({"error": str(e)[:300]}, status_code=409)


@router.post("/{kind}")
async def r_input(kind: str, request: Request):
    _owner(request)
    if kind not in ("tap", "text", "key"):
        return JSONResponse({"error": "unknown action"}, status_code=404)
    return await _call(input_event, kind, await _body(request))
