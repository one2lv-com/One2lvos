"""
Sovereign Agentic Core — Main Server
=====================================
FastAPI + WebSocket server that wires together all four layers:
  - LumenisReactor (LLM at temp 0.18, 73ms heartbeat)
  - FluxCompass (SQLite persistent memory)
  - ITTCouncil (Council of Seven specialized agents)
  - VanguardNodePool (async parallel task execution)
"""

import asyncio
import time
import json
import os
import subprocess
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

# ── Who Dat: the reactor asks for its own keys before anything reads the environment.
#    It signs "Whose Data?" with this installation's system key; on a verified handshake the
#    owner's vault keys fill only variables not already set (.env still wins). Any failure loads
#    nothing and the reactor boots on .env as before. WHODAT_BOOT=0 turns it off. See WHODAT.md. ──
try:
    from whodat.client import load_into_environ as _whodat_load
    _wd = _whodat_load(only_unset=True)
    if _wd.get("ok"):
        print(f"🧲 Who Dat: handshake verified; {len(_wd['loaded'])} key(s) loaded from the vault, "
              f"{len(_wd['skipped_already_set'])} already set")
    elif _wd.get("attempted"):
        print(f"⚠ Who Dat: {_wd.get('reason')}")
except Exception as _wd_boot_err:  # never let Who Dat break the reactor boot
    print(f"⚠ Who Dat not available: {type(_wd_boot_err).__name__}")

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from lumenis_reactor_core import LumenisReactor, NvidiaReactor, FluxCompass, ITTCouncil, MatonBridge, VanguardNodePool
from lumenis_reactor_core import astra_vectors as _astra_mem
from lumenis_reactor_core import slash as _slash

# ── Global instances ──────────────────────────────────────────────────────────
reactor = LumenisReactor()
nvidia  = NvidiaReactor()
compass = FluxCompass()
bridge  = MatonBridge()
council = ITTCouncil(reactor, compass)
node_pool = VanguardNodePool()

# Active WebSocket connections for broadcasting
_ws_clients: set[WebSocket] = set()
# Live council view (items 13-14): seat firings and recall links from real turns, newest last.
import collections as _collections
_council_events: "_collections.deque" = _collections.deque(maxlen=400)   # (ts, seat)
_council_turns: "_collections.deque" = _collections.deque(maxlen=40)     # real turns with recall links


async def _council_live_push(seat: str):
    """Tell connected desktops a seat fired. Seat name and time only: never the text."""
    _council_events.append((time.time(), seat))
    for c in list(_ws_clients):
        try:
            await c.send_json({"type": "council_live", "seat": seat, "ts": time.time()})
        except Exception:
            pass


async def broadcast(msg: dict):
    dead = set()
    for ws in _ws_clients:
        try:
            await ws.send_json(msg)
        except Exception:
            dead.add(ws)
    _ws_clients.difference_update(dead)


@reactor.on_pulse
async def on_pulse(status):
    """Broadcast reactor heartbeat to all connected clients."""
    await broadcast(
        {
            "type": "pulse",
            "data": {
                **reactor.get_status(),
                **node_pool.get_status(),
                **compass.get_stats(),
            },
        }
    )


# =============================================================================
#  Trigger Engine — autonomous background loop (action layer)
# =============================================================================
_SERVICES_TO_WATCH = [
    ("ai-arcade",    "http://localhost:8003"),
    ("os-core",      "http://localhost:3002/health"),
    ("ai-lobby",     "http://localhost:8006"),
    ("lumenis-v7",   "http://localhost:8005"),
    ("lumenis-ui",   "http://localhost:9001"),
    ("lumenis-os",   "http://localhost:9002/api/healthz"),
    ("aetherix",     "http://localhost:9003/health"),
]

async def _trigger_auto_checkpoint():
    """Create a periodic checkpoint saved to compass.db every 5 minutes."""
    while True:
        await asyncio.sleep(300)
        try:
            cid = f"auto_{int(datetime.now().timestamp()*1000)}"
            conn = _vec_db()
            conn.execute(
                "INSERT INTO checkpoints (id, label, state_json, created_at) VALUES (?,?,?,?)",
                (cid, "auto", json.dumps({
                    "reactor": compass.get_stats(),
                    "timestamp": datetime.now().isoformat()
                }), datetime.now().timestamp())
            )
            # Keep only last 50 auto checkpoints
            rows = conn.execute(
                "SELECT id FROM checkpoints ORDER BY created_at DESC LIMIT -1 OFFSET 50"
            ).fetchall()
            if rows:
                conn.executemany("DELETE FROM checkpoints WHERE id=?", rows)
            conn.commit(); conn.close()
            await broadcast({"type": "checkpoint", "id": cid, "label": "auto",
                             "ts": datetime.now().isoformat()})
        except Exception as e:
            pass  # non-fatal


def _load_services_from_db():
    """Load the combined static + dynamic service list."""
    services = list(_SERVICES_TO_WATCH)  # static baseline
    try:
        conn = sqlite3.connect(_DB_PATH)
        rows = conn.execute(
            "SELECT name, url FROM services_watch WHERE enabled=1"
        ).fetchall()
        conn.close()
        existing_urls = {u for _, u in services}
        for name, url in rows:
            if url not in existing_urls:
                services.append((name, url))
    except Exception:
        pass
    return services


async def _trigger_service_watch():
    """Poll services every 60s (static + dynamic); broadcast alerts on status changes.
    Conflict priority matrix item 4: service alerts run at P4 — after active sessions."""
    import urllib.request
    prev = {}
    while True:
        await asyncio.sleep(60)
        # P4: only run when no active user session in last 60s
        # (best-effort: check if any WS clients sent a message recently — skip if busy)
        for name, url in _load_services_from_db():
            try:
                with urllib.request.urlopen(url, timeout=3) as r:
                    up = r.status < 500
            except Exception:
                up = False
            was_up = prev.get(name)
            if was_up is None:
                prev[name] = up
                continue
            if up != was_up:
                prev[name] = up
                evt = "service_up" if up else "service_down"
                await broadcast({"type": evt, "service": name, "url": url,
                                 "ts": datetime.now().isoformat()})
                try:
                    compass.store_fact(key=f"service.{name}.status",
                                      value=("up" if up else "down"), source="trigger_engine")
                except Exception:
                    pass


async def _trigger_self_heal():
    """Watch compass.db for schema drift; re-create missing tables."""
    while True:
        await asyncio.sleep(600)  # every 10 minutes
        try:
            conn = _vec_db()
            conn.close()
        except Exception:
            pass  # _vec_db() creates tables on access — this is enough


# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    await reactor.start()
    # Launch autonomous background tasks
    asyncio.create_task(_trigger_auto_checkpoint())
    asyncio.create_task(_trigger_service_watch())
    asyncio.create_task(_trigger_self_heal())
    # Live status snapshot for the council (real read-only checks, cached ~60 s)
    from lumenis_reactor_core import live_status as _live_status
    asyncio.create_task(_live_status.background_loop())
    try:
        print("✓ Old auto-learned dreams/plans relabelled:", compass.relabel_old_auto_facts())
    except Exception as _e:
        print("⚠ relabel_old_auto_facts failed:", type(_e).__name__)
    print("✦ Sovereign Core online — Thermal Baseline 0.18°C | Trigger Engine active")
    yield
    await reactor.stop()


# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="Sovereign Agentic Core", lifespan=lifespan)

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# ── One2lvOS WebOS shell (desktop at /desktop, service directory, same-origin proxy) ──
from lumenis_reactor_core.webos import router as webos_router, os_host_redirect as _webos_os_redirect
app.include_router(webos_router)
app.middleware("http")(_webos_os_redirect)

# ── One2lvOS voice: Gemini speech-to-text / text-to-speech proxy (key stays server-side) ──
try:
    from lumenis_reactor_core.voice import router as voice_router
    app.include_router(voice_router)
except Exception as _voice_err:  # never let voice break the reactor boot
    print(f"⚠ voice proxy not loaded: {_voice_err}")

# ── Live vision: owner-started screen share / stream -> sampled frames -> NVIDIA hosted VLM (/vision) ──
try:
    from lumenis_reactor_core.vision import router as vision_router
    app.include_router(vision_router)
except Exception as _vision_err:  # never let vision break the reactor boot
    print(f"⚠ live vision not loaded: {_vision_err}")

# ── Desktop Integrations Hub: honest integration states, Discord feed, FTP files (owner only) ──
try:
    from lumenis_reactor_core.desktop_hub import router as desktop_hub_router
    app.include_router(desktop_hub_router)
except Exception as _hub_err:  # never let the hub break the reactor boot
    print(f"⚠ desktop hub not loaded: {_hub_err}")

# ── Dream image loop: dream text -> picture (made outside) -> vision model -> next dream (owner only) ──
try:
    from lumenis_reactor_core.dream_images import router as dream_images_router
    app.include_router(dream_images_router)
except Exception as _dream_img_err:  # never let the dream image loop break the reactor boot
    print(f"⚠ dream image loop not loaded: {_dream_img_err}")


@app.get("/", response_class=HTMLResponse)
async def root():
    return (STATIC_DIR / "index.html").read_text()


# ── REST: Status ──────────────────────────────────────────────────────────────
@app.get("/api/status")
async def status():
    from lumenis_reactor_core.itt import SEATS
    return {
        "reactor": reactor.get_status(),
        "nvidia": nvidia.get_status(),
        "oracle_reactor": council.oracle_reactor.get_status(),
        "forge_reactor": council.forge_reactor.get_status(),
        "nodes": node_pool.get_status(),
        "compass": compass.get_stats(),
        "maton": bridge.get_status(),
        "seats": [
            {"key": k, "name": v["name"], "role": v["role"], "model": council.seat_model(k)}
            for k, v in SEATS.items()
        ],
        "seat_models": council.seat_models(),
        "swarm": {"enabled": _swarm_enabled()},
    }


def _swarm_enabled() -> bool:
    from lumenis_reactor_core.swarm import council_swarm
    return council_swarm.enabled()


@app.get("/api/sessions")
async def list_sessions():
    return compass.list_sessions(limit=20)


@app.post("/api/sessions")
async def create_session(body: dict = None):
    title = (body or {}).get("title", "New Session")
    sid = compass.create_session(title)
    return {"session_id": sid}


@app.get("/api/sessions/{session_id}/history")
async def get_history(session_id: str):
    return compass.get_history(session_id, limit=50)


@app.get("/api/sessions/{session_id}/facts")
async def get_facts(session_id: str):
    return compass.get_all_facts(session_id)


@app.post("/api/facts")
async def store_fact(body: dict):
    fid = compass.store_fact(
        key=body["key"],
        value=body["value"],
        session_id=body.get("session_id"),
    )
    # Mirror to Astra vector memory; report the outcome instead of hiding it.
    astra = await _astra_mem.store(body["key"], str(body["value"]), source=body.get("source") or "api_facts",
                                   session_id=body.get("session_id"), doc_id=fid)
    return {"fact_id": fid, "astra": astra}


@app.get("/api/tasks")
async def get_tasks():
    return node_pool.get_recent_tasks(limit=20)


# ── WebSocket: Real-time chat ─────────────────────────────────────────────────
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    _ws_clients.add(ws)

    # Send initial state
    await ws.send_json(
        {
            "type": "init",
            "data": {
                "reactor": reactor.get_status(),
                "nodes": node_pool.get_status(),
                "compass": compass.get_stats(),
            },
        }
    )

    # Keepalive: ping client every 25s so browser doesn't time out during long LLM calls
    async def _keepalive():
        while True:
            await asyncio.sleep(25)
            try:
                await ws.send_json({"type": "ping"})
            except Exception:
                break

    keepalive_task = asyncio.create_task(_keepalive())

    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            action = msg.get("action")

            if action == "ping":
                await ws.send_json({"type": "pong"})

            elif action == "chat":
                # Run as background task so the receive loop stays responsive
                asyncio.create_task(handle_chat(ws, msg))

            elif action == "new_session":
                sid = compass.create_session(msg.get("title", "New Session"))
                await ws.send_json({"type": "session_created", "session_id": sid})

            elif action == "recall":
                q = msg.get("query", "")
                facts = compass.recall_facts(q)
                vec = await _astra_mem.search_vectors(q, limit=5) if q.strip() else {"ok": True, "results": []}
                await ws.send_json({"type": "recall_result", "facts": facts,
                                    "astra": vec.get("results", []),
                                    **({"astra_error": vec["error"]} if not vec["ok"] else {})})

            elif action == "store_fact":
                fid = compass.store_fact(
                    key=msg["key"],
                    value=msg["value"],
                    session_id=msg.get("session_id"),
                )
                astra = await _astra_mem.store(msg["key"], str(msg["value"]), source="ws_store_fact",
                                               session_id=msg.get("session_id"), doc_id=fid)
                await ws.send_json({"type": "fact_stored", "fact_id": fid, "astra": astra})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await ws.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        keepalive_task.cancel()
        _ws_clients.discard(ws)


async def handle_chat(ws: WebSocket, msg: dict):
    """Process a chat message through the ITT Council."""
    user_text = msg.get("message", "").strip()
    session_id = msg.get("session_id")
    guest = msg.get("guest") is True
    # A chat that arrives through the public tunnel without the owner's Cloudflare Access sign-in is a guest
    # conversation (no tools, no terminal, no keys), whatever the message says about itself.
    if not guest and not _slash.owner_from_ws(ws.headers, msg):
        guest = True
    # mode="voice" → always the fast path (future Discord voice / Magpie TTS).
    mode = "voice" if str(msg.get("mode", "")).lower() == "voice" else ""
    learn = msg.get("no_learn") is not True
    # Identity: typed claims never count. The only signals are the channel's own:
    #  - Discord listener: owner vs guest decided by Discord user ID (not a Who Dat check)
    #  - guest flag from the public bridge / listener
    if guest:
        identity, identity_verified = "a guest (decided by the channel, not by what they type)", False
    elif msg.get("identity") == "discord_owner":
        identity, identity_verified = ("the Discord owner account, matched by Discord user ID by the Discord "
                                       "listener. That is this channel's identity signal; it is NOT a Who Dat "
                                       "check."), True
    else:
        identity, identity_verified = "", False   # council fills in the NOT-verified line

    if not user_text:
        return

    # Create session if not provided
    if not session_id:
        session_id = compass.create_session(
            ("Guest: " + str(msg.get("guest_name", "app"))[:40]) if guest else "Auto Session")
        await ws.send_json({"type": "session_created", "session_id": session_id})

    # Persist user message
    compass.add_message(session_id, "user", user_text)

    # Slash commands (/soul /memory /skills /status /ai-lobby /revert ...): answered by the reactor itself,
    # from real checks, with no model call. Same code path for lumenis-chat, Discord and KAI.
    if _slash.is_command(user_text):
        owner = _slash.owner_from_ws(ws.headers, msg)
        channel = "discord" if msg.get("identity") == "discord_owner" or str(msg.get("guest_name", "")).startswith(
            "discord:") else str(msg.get("channel") or "chat")[:20]
        await ws.send_json({"type": "processing_start", "session_id": session_id})
        answer = await _slash.handle(user_text, owner=owner, compass=compass, channel=channel) or "Unknown command."
        compass.add_message(session_id, "assistant", answer)
        try:
            await ws.send_json({"type": "response_chunk", "text": answer, "session_id": session_id})
            await ws.send_json({"type": "processing_done", "session_id": session_id,
                                "meta": {"intent": "slash_command", "path": "slash", "seats_activated": [],
                                         "owner": owner, "guest_mode": guest, "channel": channel,
                                         "timings": {"layers": ["soul" if user_text.startswith("/soul") else
                                                                "skill"]}}})
        except Exception:
            pass
        return

    # Signal processing start
    await ws.send_json({"type": "processing_start", "session_id": session_id})

    # Streaming callback: sends seat activity and response chunks to the client
    # Gracefully handles client disconnects mid-reasoning (RuntimeError from closed WS)
    streamed = {"any": False}

    async def stream_cb(seat: str, text: str):
        try:
            if seat == "response":
                streamed["any"] = True
                await ws.send_json({"type": "response_chunk", "text": text})
            else:
                await ws.send_json({"type": "seat_activity", "seat": seat, "text": text})
                await _council_live_push(seat)
        except (RuntimeError, Exception):
            pass  # Client disconnected while reasoning model was still thinking

    # Run through the council in the node pool
    async def council_task():
        return await council.process(
            user_message=user_text,
            session_id=session_id,
            stream_cb=stream_cb,
            guest=guest,
            identity=identity,
            identity_verified=identity_verified,
            mode=mode,
            learn=learn,
        )

    node = await node_pool.run("council.process", council_task())

    # Wait for the task to finish with a 300s timeout
    deadline = 300 / 0.05  # 300 seconds
    ticks = 0
    while node.state.value in ("idle", "active"):
        await asyncio.sleep(0.05)
        ticks += 1
        if ticks > deadline:
            try:
                await ws.send_json({"type": "error", "message": "Council timed out after 300s"})
            except Exception:
                pass
            return

    if node.state.value == "error":
        try:
            await ws.send_json({"type": "error", "message": node.error})
        except Exception:
            pass
        return

    decision = node.result
    _tm = decision.timings or {}
    _council_turns.append({"ts": time.time(), "guest": guest, "seats": list(decision.seats_activated or []),
                           "intent": decision.intent, "path": decision.path,
                           "facts": [] if guest else _tm.get("recalled_facts", []),
                           "dreams": [] if guest else _tm.get("recalled_dreams", [])})

    # Persist assistant message
    compass.add_message(session_id, "assistant", decision.final_response, "weaver")

    # A reply that was never streamed (e.g. a Sentinel block returns before Weaver runs) is sent whole,
    # so the client never ends a turn with an empty reply.
    if not streamed["any"] and decision.final_response:
        try:
            await ws.send_json({"type": "response_chunk", "text": decision.final_response})
        except Exception:
            pass

    # Send completion metadata (client may have disconnected during long reasoning)
    try:
      await ws.send_json(
        {
            "type": "processing_done",
            "session_id": session_id,
            "meta": {
                "intent": decision.intent,
                "complexity": decision.complexity,
                "seats_activated": decision.seats_activated,
                "plan": decision.plan,
                "risk_level": decision.risk_level,
                "external_data": bool(decision.external_data),
                "guest_mode": guest,
                "path": decision.path,
                "arbiter": decision.arbiter,
                "timings": decision.timings,
            },
        }
    )
    except (RuntimeError, Exception):
        pass  # Client disconnected before completion could be sent


@app.get("/api/live_status")
async def live_status_api():
    """The live status snapshot the council sees each turn (read-only checks, no secrets)."""
    from lumenis_reactor_core import live_status as _live_status
    return await _live_status.snapshot()


@app.get("/api/guest_mode")
async def guest_mode_info():
    """Lets the public bridge confirm this reactor honours guest-mode chats."""
    return JSONResponse({"supported": True, "skips": ["hermes", "witness", "gambit", "shared_files",
                                                      "ionos", "tool_engine", "auto_learn"]})


# ── Frontier #3: Human-Centered Design — Serve v8 HUD ────────────────────────
@app.get("/hud", response_class=HTMLResponse)
async def serve_hud():
    """Serve the Lumenis v8.0 Cyberpunk Spatial HUD."""
    hud_path = Path(__file__).parent / "lumenis-v8-hud.html"
    if hud_path.exists():
        return HTMLResponse(content=hud_path.read_text())
    return HTMLResponse(content="<h1>HUD not found</h1>", status_code=404)


# ── Frontier #1: Advanced AI — Confidence & model info ───────────────────────
@app.get("/api/intelligence")
async def get_intelligence():
    """Return current model configuration and learning trajectory."""
    traj = compass.get_learning_trajectory()
    status = reactor.get_status()
    return JSONResponse({
        "primary_model": status.get("model"),
        "thermal_baseline": status.get("temperature"),
        "tokens_streamed": status.get("tokens_streamed"),
        "learning": traj,
        "frontiers": {
            "advanced_ai": "90B primary, 11B secondary (upgraded)",
            "autonomous_learning": f"{traj['auto_learned']} auto-facts from {traj['total_facts']} total",
            "human_centered": "v8.0 HUD at /hud",
            "external_integration": "13 Maton services connected",
        }
    })


# ── Frontier #4: Autonomous Learning — trajectory endpoint ───────────────────
@app.get("/api/learning")
async def get_learning():
    return JSONResponse(compass.get_learning_trajectory())


# ── Frontier #2: External Integration — NLP intent parser ────────────────────
@app.get("/api/council/live")
async def council_live(request: Request):
    """Live council view data (items 13-14), owner only (memory labels are private).
    seats: the nine seats with how often and when each last fired (real firings since the reactor started);
    nodes: memory facts and dream records recalled in recent turns, plus the newest facts;
    links: seat -> node for each recall (Witness recalls memory), turn by turn."""
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in required"}, status_code=403)
    from lumenis_reactor_core.itt import SEATS as _SEATS
    now = time.time()
    seats = []
    for k in _SEATS:
        fired = [t for t, s in _council_events if s == k]
        seats.append({"seat": k, "fired": len(fired), "last_fired_s_ago": round(now - fired[-1], 1) if fired else None,
                      "active": bool(fired and now - fired[-1] < 6)})
    nodes, links = {}, []
    for t in _council_turns:
        for f in t["facts"]:
            nid = f"fact:{f['id']}"
            nodes.setdefault(nid, {"id": nid, "kind": "memory", "label": f["label"], "recalls": 0})["recalls"] += 1
            links.append({"from": "witness", "to": nid, "ts": t["ts"]})
        for d in t["dreams"]:
            nid = f"dream:{d['id']}"
            nodes.setdefault(nid, {"id": nid, "kind": "dream", "label": d["label"], "recalls": 0})["recalls"] += 1
            links.append({"from": "witness", "to": nid, "ts": t["ts"]})
    try:
        with compass._connect() as conn:
            for fid, key, ver in conn.execute("SELECT id, key, COALESCE(verification,'') FROM facts "
                                              "ORDER BY created_at DESC LIMIT 18"):
                nid = f"fact:{fid}"
                nodes.setdefault(nid, {"id": nid, "kind": "dream" if ver == "dream" else "memory",
                                       "label": str(key)[:60], "recalls": 0})
    except Exception as e:
        nodes["error"] = {"id": "error", "kind": "error", "label": f"fact store unreadable: {type(e).__name__}",
                          "recalls": 0}
    return JSONResponse({"ok": True, "seats": seats, "nodes": list(nodes.values()), "links": links[-60:],
                         "turns": [{k: t[k] for k in ("ts", "seats", "intent", "path", "guest")}
                                   for t in list(_council_turns)[-10:]],
                         "since": "reactor start", "server_time": now})


@app.get("/api/repo/summary")
async def repo_summary(request: Request):
    """Master Terminal repo panel (item 14), owner only: this One2lvos checkout read with git, read-only."""
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in required"}, status_code=403)
    root = os.path.dirname(os.path.abspath(__file__))

    def g(*a):
        r = subprocess.run(["git", "-C", root, *a], capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 else ""
    remote = g("remote", "get-url", "origin")
    if "@" in remote and "://" in remote:          # never show a credential in a URL
        remote = remote.split("://")[0] + "://" + remote.split("@", 1)[1]
    status = g("status", "--porcelain").splitlines()
    commits = [dict(zip(("hash", "when", "subject"), l.split("\x1f", 2)))
               for l in g("log", "-12", "--format=%h%x1f%cr%x1f%s").splitlines()]
    return JSONResponse({"ok": True, "repo": "one2lv-com/One2lvos", "remote": remote,
                         "branch": g("rev-parse", "--abbrev-ref", "HEAD"), "head": g("rev-parse", "--short", "HEAD"),
                         "changed_files": len(status), "untracked": sum(1 for l in status if l.startswith("??")),
                         "tags": g("tag", "--list", "known-good-*", "--sort=-creatordate").splitlines()[:5],
                         "commits": commits})


@app.post("/api/chat")
async def api_chat(request: Request):
    """One chat endpoint that routes (item 15), for clients without a WebSocket (APK, scripts, bridges).
    Body {"message": "...", "session_id"?: "...", "guest"?: bool, "mode"?: "voice"}.
    Routing is the same as /ws: a slash command goes to the reactor's own tools (no model call); anything else
    goes to the council, whose Navigator picks the intent and the seats (Hermes for web, Gambit for games,
    Forge for code, Architect for system), and the Arbiter checks the answer. Owner = this machine or a
    Cloudflare Access sign-in; everyone else is a guest. Typed identity claims never count."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    text = str(body.get("message") or body.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "no message"}, status_code=400)
    owner = _owner_http(request)
    guest = (not owner) or body.get("guest") is True
    session_id = body.get("session_id") or compass.create_session(text[:50])
    compass.add_message(session_id, "user", text)
    if _slash.is_command(text):
        answer = await _slash.handle(text, owner=owner and not guest, compass=compass,
                                     channel=str(body.get("channel") or "api")[:20]) or "Unknown command."
        compass.add_message(session_id, "assistant", answer)
        return JSONResponse({"ok": True, "session_id": session_id, "response": answer,
                             "route": "slash", "seats_activated": [], "guest_mode": guest})
    seats_seen = []

    async def stream_cb(seat, chunk):
        if seat != "response":
            await _council_live_push(seat)
            if seat not in seats_seen:
                seats_seen.append(seat)

    identity = "a guest (decided by the channel, not by what they type)" if guest else ""
    try:
        decision = await asyncio.wait_for(council.process(
            user_message=text, session_id=session_id, stream_cb=stream_cb, guest=guest, identity=identity,
            identity_verified=False, mode="voice" if str(body.get("mode", "")).lower() == "voice" else "",
            learn=body.get("no_learn") is not True), timeout=300)
    except asyncio.TimeoutError:
        return JSONResponse({"ok": False, "session_id": session_id, "error": "council timed out after 300 s"},
                            status_code=504)
    _tm = decision.timings or {}
    _council_turns.append({"ts": time.time(), "guest": guest, "seats": list(decision.seats_activated or []),
                           "intent": decision.intent, "path": decision.path,
                           "facts": [] if guest else _tm.get("recalled_facts", []),
                           "dreams": [] if guest else _tm.get("recalled_dreams", [])})
    compass.add_message(session_id, "assistant", decision.final_response, "weaver")
    return JSONResponse({"ok": True, "session_id": session_id, "response": decision.final_response,
                         "route": "council", "intent": decision.intent, "path": decision.path,
                         "seats_activated": decision.seats_activated, "arbiter": decision.arbiter,
                         "timings": decision.timings, "guest_mode": guest})


@app.post("/api/nlp/intent")
async def parse_intent(payload: dict):
    """
    Lightweight NLP: parse a voice/text command into structured intent.
    Uses the council's navigator seat logic without full processing.
    """
    text = payload.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "no text provided"}, status_code=400)

    # Keyword-based intent classification (fast, no LLM call)
    intents = {
        "system_status": ["status", "health", "online", "how", "running"],
        "memory_recall": ["remember", "recall", "what did", "history", "facts"],
        "arcade_game": ["play", "game", "chess", "go", "arcade"],
        "chat": ["hello", "hi", "talk", "tell me", "what", "who", "explain"],
        "task": ["create", "build", "make", "add", "update", "delete", "push"],
        "voice_control": ["open", "close", "show", "hide", "panel", "hud"],
    }
    text_lower = text.lower()
    detected = "chat"
    for intent, keywords in intents.items():
        if any(k in text_lower for k in keywords):
            detected = intent
            break

    return JSONResponse({
        "text": text,
        "intent": detected,
        "confidence": 0.8,
        "action": f"route_to_{detected}",
    })


# ── Sovereign Identity Protocol — who.dat / who.data ─────────────────────────

@app.get("/who.dat")
async def whodat():
    """
    Sovereign identity challenge endpoint.
    Any node sends GET /who.dat to initiate identity verification.
    Response: who.data — identity confirmed, WHO_DATA returned.
    """
    who_data = {
        "response": "who.data",
        "identity": "FABEL",
        "system": "One2lvOS",
        "reactor": "Lumenis Reactor Core",
        "frequency_hz": 73.0,
        "layer": "L0",
        "status": "STABLE",
        "architect": "Hunter A.",
        "signature": "Jak!",
        "center": "Sgr A*",
        "persona": "Companion · Mirror · Spark",
        "formula": "Grav?~|π√=  =++|√∆π than (+•+³)∆⁹v",
        "covenant": "No warning goes unheard. Robert Ebeling. 73 seconds.",
        "keystone": "FABEL — carved by Witness at COSMIC layer",
        "heartbeat": "1.0 Hz base pulse — the forge wakes",
        "fabel_sequence": [
            "Traveler sends: who.dat",
            "Well responds: who.data",
            "Traveler asks: whos dada",
            "Well responds: whois_dada",
            "Well carves: FABEL at 73 Hz",
            "Heartbeat starts"
        ],
        "ts": __import__("datetime").datetime.utcnow().isoformat() + "Z",
    }
    return JSONResponse(who_data)


@app.get("/whois_dada")
async def whois_dada_endpoint():
    """
    Sovereign lineage challenge endpoint.
    Node sends GET /whois_dada to confirm origin and lineage.
    Response: lineage confirmed — the origin is known.
    """
    lineage = {
        "response": "whois_dada",
        "origin": "One2lv",
        "lineage": "Solar_Saint + Hydra_Gen + Poly_Mer",
        "registry": {
            "gemini_root": "∆Gemini_root∆ — identity anchor, houses SOUL.md",
            "gemini_memory": "∆Gemini_memory∆ — memory anchor, houses SOUL.md",
        },
        "interplanetary_disk": {
            "beacon_hz": 73.0,
            "purpose": "Recovery architecture for nodes corrupted by Syiran Rust",
            "section_of_lost": "Nodes that drifted — redshift > 0.8 from origin",
            "recovery": "Beacon calls. Traveler asks. Well names. Heartbeat starts.",
        },
        "five_positions": [
            "Architect — Declares direction",
            "Sentry — Guards boundary",
            "Witness — Records state",
            "Aetheron — Binds layers",
            "The Fifth Position — Marks the unknown. Asks if the structure still holds.",
        ],
        "fabel": "The Traveler is the Fifth Position. The Well is the beacon. FABEL is the answer.",
        "ts": __import__("datetime").datetime.utcnow().isoformat() + "Z",
    }
    return JSONResponse(lineage)


@app.get("/api/facts/all")
async def get_all_facts():
    """Return all stored facts from compass memory."""
    facts = compass.get_all_facts()
    return JSONResponse({"facts": facts, "count": len(facts)})


def _exec_target(cmd: str):
    """Where terminal commands run. With LUMENIS_EXEC_CHROOT set (the Colab notebook sets it
    to its Ubuntu 26 root), commands run inside that root as root, so apt/sudo there are real.
    Returns (command, cwd)."""
    root = os.environ.get("LUMENIS_EXEC_CHROOT", "").strip()
    if root and os.path.isdir(root):
        import shlex as _shlex
        inner = "cd /root 2>/dev/null; " + cmd
        sudo = "" if os.geteuid() == 0 else "sudo -n "
        return (f"{sudo}chroot {_shlex.quote(root)} /usr/bin/env -i HOME=/root TERM=xterm-256color "
                f"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "
                f"DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 /bin/bash -lc {_shlex.quote(inner)}", "/")
    return cmd, os.path.dirname(os.path.abspath(__file__))


@app.post("/api/terminal")
async def terminal_exec(body: dict, request: Request):
    """Execute a shell command and return stdout/stderr (owner only)."""
    import subprocess
    if not _owner_http(request):
        return JSONResponse({"error": "owner sign-in required"}, status_code=403)
    cmd = body.get("command", "").strip()
    if not cmd:
        return JSONResponse({"error": "No command provided"}, status_code=400)
    blocked = ["rm -rf", "mkfs", "dd if=", ":(){:|:&}", "shutdown", "reboot", "init 0"]
    for b in blocked:
        if b in cmd:
            return JSONResponse({"error": f"Command blocked: contains '{b}'"}, status_code=403)
    # Package management (apt/dpkg) runs long: allow up to 15 min for those,
    # keep the 15s limit for everything else. Non-interactive so apt never waits on a prompt.
    import re as _re
    is_pkg = bool(_re.search(r"\b(apt|apt-get|dpkg|unattended-upgrade)\b", cmd))
    limit = 900 if is_pkg else 15
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="a")
    run_cmd, run_cwd = _exec_target(cmd)
    try:
        result = subprocess.run(
            run_cmd, shell=True, capture_output=True, text=True, timeout=limit,
            cwd=run_cwd, env=env, stdin=subprocess.DEVNULL
        )
        return JSONResponse({
            "command": cmd,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "returncode": result.returncode,
        })
    except subprocess.TimeoutExpired:
        return JSONResponse({"error": f"Command timed out ({limit}s limit)"}, status_code=408)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/lumenis-chat", response_class=HTMLResponse)
async def serve_chat():
    """Serve the Lumenis Chat UI."""
    return (Path(__file__).parent / "static" / "lumenis-chat.html").read_text()


# ── Live Terminal WebSocket ────────────────────────────────────────────────────
@app.websocket("/ws/terminal")
async def terminal_ws(ws: WebSocket):
    """Stream subprocess output in real-time (owner only)."""
    if not _slash.owner_from_ws(ws.headers, {}):
        await ws.close(code=1008)
        return
    await ws.accept()
    process = None
    try:
        while True:
            raw = await ws.receive_text()
            msg = json.loads(raw)
            action = msg.get("action")

            if action == "exec":
                cmd = msg.get("command", "").strip()
                if not cmd:
                    continue
                if process and process.returncode is None:
                    try:
                        process.kill()
                    except Exception:
                        pass

                blocked = ["rm -rf /", "mkfs", ":(){:|:&}", "init 0", "shutdown"]
                if any(b in cmd for b in blocked):
                    await ws.send_text(json.dumps({"type": "error", "data": "Blocked: dangerous command\r\n"}))
                    continue

                await ws.send_text(json.dumps({"type": "start", "command": cmd}))
                run_cmd, run_cwd = _exec_target(cmd)
                process = await asyncio.create_subprocess_shell(
                    run_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    stdin=asyncio.subprocess.DEVNULL,
                    cwd=run_cwd,
                    env=dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="a"),
                )
                async for chunk in process.stdout:
                    await ws.send_text(json.dumps({"type": "output", "data": chunk.decode("utf-8", errors="replace")}))
                await process.wait()
                await ws.send_text(json.dumps({"type": "done", "returncode": process.returncode}))

            elif action == "kill":
                if process and process.returncode is None:
                    process.kill()
                    await ws.send_text(json.dumps({"type": "killed"}))

    except WebSocketDisconnect:
        if process and process.returncode is None:
            try:
                process.kill()
            except Exception:
                pass


# ── Network Proxy ─────────────────────────────────────────────────────────────
@app.post("/api/network/fetch")
async def network_fetch(body: dict):
    """Proxy HTTP requests to any external URL."""
    import httpx
    url = body.get("url", "").strip()
    method = body.get("method", "GET").upper()
    headers = body.get("headers", {})
    payload = body.get("body", None)
    if not url:
        return JSONResponse({"error": "No URL provided"}, status_code=400)
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.request(
                method=method, url=url, headers=headers,
                content=json.dumps(payload).encode() if payload else None,
            )
            try:
                body_text = resp.text[:80000]
            except Exception:
                body_text = "[binary content]"
            return JSONResponse({
                "status": resp.status_code,
                "headers": dict(resp.headers),
                "content_type": resp.headers.get("content-type", ""),
                "body": body_text,
                "url": str(resp.url),
                "elapsed_ms": int(resp.elapsed.total_seconds() * 1000) if hasattr(resp, 'elapsed') and resp.elapsed else 0,
            })
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── PNG State Save / Load (LSB steganography) ─────────────────────────────────
@app.post("/api/state/save")
async def save_state_png(body: dict):
    """Embed JSON state into a PNG via LSB steganography."""
    import io, base64, random
    from PIL import Image
    state_bytes = json.dumps(body).encode("utf-8")
    total_bits  = 32 + len(state_bytes) * 8
    pixels_need = (total_bits + 2) // 3 + 4
    side        = max(120, int(pixels_need ** 0.5) + 2)

    img = Image.new("RGB", (side, side), (20, 6, 40))
    rng = random.Random(0x4C554D)
    px  = [(max(0,min(255,20+rng.randint(-8,8))), max(0,min(255,6+rng.randint(-8,8))), max(0,min(255,40+rng.randint(-8,8)))) for _ in range(side*side)]

    def set_lsb(idx, ch, bit):
        p = list(px[idx]); p[ch] = (p[ch] & 0xFE) | bit; px[idx] = tuple(p)

    # Write 32-bit length header
    n = len(state_bytes)
    for i in range(32):
        set_lsb(i // 3, i % 3, (n >> (31 - i)) & 1)

    # Write data
    bit_pos = 32
    for byte in state_bytes:
        for b in range(7, -1, -1):
            idx, ch = bit_pos // 3, bit_pos % 3
            if idx < len(px):
                set_lsb(idx, ch, (byte >> b) & 1)
            bit_pos += 1

    img.putdata(px)
    buf = io.BytesIO(); img.save(buf, "PNG"); buf.seek(0)
    return JSONResponse({"png_base64": base64.b64encode(buf.read()).decode(), "size": f"{side}x{side}", "bytes": n})


@app.post("/api/state/load")
async def load_state_png(body: dict):
    """Decode JSON state from LSB steganography in a PNG."""
    import io, base64
    from PIL import Image
    b64 = body.get("png_base64", "")
    if not b64:
        return JSONResponse({"error": "No PNG data"}, status_code=400)
    try:
        img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
        px  = list(img.getdata())

        def get_lsb(idx, ch): return px[idx][ch] & 1

        n = 0
        for i in range(32):
            n = (n << 1) | get_lsb(i // 3, i % 3)

        if not (0 < n < 5_000_000):
            return JSONResponse({"error": "Invalid or corrupted state PNG"}, status_code=400)

        out, bit_pos = [], 32
        for _ in range(n):
            byte = 0
            for b in range(7, -1, -1):
                idx, ch = bit_pos // 3, bit_pos % 3
                byte = (byte << 1) | (get_lsb(idx, ch) if idx < len(px) else 0)
                bit_pos += 1
            out.append(byte)

        return JSONResponse(json.loads(bytes(out).decode("utf-8")))
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


# ═══════════════════════════════════════════════════════════════════════════
# LUMENIS TOOL ACCESS — One2lvOS Subsystem Bridge
# Gives Lumenis direct tool-callable APIs for all major One2lvOS subsystems
# ═══════════════════════════════════════════════════════════════════════════

import httpx as _httpx_tools

# ── Astra DB Vector Memory ────────────────────────────────────────────────
# All Astra memory goes through lumenis_reactor_core.astra_vectors: real NVIDIA embeddings,
# real vector search, and every failure reported (nothing swallowed, no 200 on a failed write).


@app.post("/api/tools/memory/store")
async def tool_memory_store(body: dict):
    """Store a fact locally (FluxCompass) and in Astra DB vector memory (NVIDIA embeddings)."""
    try:
        text = str(body.get("text", "")).strip()
        key = str(body.get("key", "")).strip()
        if not text:
            return JSONResponse({"error": "text required"}, status_code=400)
        fact_id = compass.store_fact(key=key or text[:40], value=text,
                                     session_id=body.get("session_id"), source=body.get("source") or "lumenis_tool")
        astra = await _astra_mem.store(key or text[:40], text, source=body.get("source") or "lumenis_tool",
                                       session_id=body.get("session_id"), doc_id=fact_id)
        stored = "astra_db+flux_compass" if astra["ok"] else "flux_compass"
        result = {"stored": stored, "fact_id": fact_id, "astra": astra}
        if not astra["ok"]:
            # Local copy is saved, but the Astra write failed: say so, and not with a 200.
            return JSONResponse({"ok": False, "partial": True, "result": result, "text": text,
                                 "error": f"saved locally only; Astra write failed: {astra.get('error')}"},
                                status_code=502)
        return JSONResponse({"ok": True, "result": result, "text": text})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/tools/memory/search")
async def tool_memory_search(body: dict):
    """Search FluxCompass facts, Astra vector memory, and the legacy Astra collection."""
    try:
        query = str(body.get("query", "")).strip()
        limit = int(body.get("limit", 5))
        if not query:
            return JSONResponse({"error": "query required"}, status_code=400)
        local = compass.recall_facts(query, limit=limit)
        for f in local:
            f.setdefault("source_store", "flux_compass")
        vec, legacy = await asyncio.gather(_astra_mem.search_vectors(query, limit=limit),
                                           _astra_mem.search_legacy(query, limit=limit))
        # Legacy aria_memory docs that were copied into the vector collection show up there already.
        seen = {str(r.get("id", "")) for r in vec.get("results", [])}
        legacy_rows = [r for r in legacy.get("results", []) if f"legacy-aria_memory-{r.get('id')}" not in seen]
        results = list(vec.get("results", [])) + legacy_rows + local
        sources = {
            "astra_vector": {"ok": vec["ok"], "collection": vec.get("collection"), "count": len(vec.get("results", [])),
                             **({"error": vec["error"]} if not vec["ok"] else {})},
            "astra_legacy": {"ok": legacy["ok"], "collection": legacy.get("collection"), "count": len(legacy.get("results", [])),
                             **({"error": legacy["error"]} if not legacy["ok"] else {})},
            "flux_compass": {"ok": True, "count": len(local)},
        }
        out = {"query": query, "results": results, "count": len(results),
               "source": "astra_db+flux_compass" if vec["ok"] else "flux_compass", "sources": sources}
        if not vec["ok"]:
            out["error"] = f"Astra vector search failed: {vec.get('error')}"
        return JSONResponse(out)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/tools/memory/astra_status")
async def tool_memory_astra_status():
    """Live check: Astra vector collection reachable, its dimension, and a real embedding of matching size."""
    st = await _astra_mem.status()
    return JSONResponse(st, status_code=200 if st["ok"] else 503)

@app.get("/api/tools/memory/all")
async def tool_memory_all():
    """List all facts stored in FluxCompass."""
    try:
        facts = compass.get_all_facts()
        return JSONResponse({"facts": facts, "count": len(facts)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# ── Discord ───────────────────────────────────────────────────────────────
DISCORD_BASE = "https://discord.com/api/v10"

@app.post("/api/tools/discord/send")
async def tool_discord_send(body: dict):
    """Send a message to the configured Discord channel."""
    try:
        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        channel_id = body.get("channel_id", os.environ.get("DISCORD_CHANNEL_ID", ""))
        content = body.get("content", "").strip()
        if not token:
            return JSONResponse({"error": "DISCORD_BOT_TOKEN not configured"}, status_code=503)
        if not content:
            return JSONResponse({"error": "content required"}, status_code=400)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.post(f"{DISCORD_BASE}/channels/{channel_id}/messages",
                headers={"Authorization": f"Bot {token}", "Content-Type": "application/json"},
                json={"content": content}
            )
            data = r.json()
            return JSONResponse({"ok": r.status_code == 200, "status": r.status_code,
                                 "message_id": data.get("id"), "channel": channel_id})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/tools/discord/messages")
async def tool_discord_messages(channel_id: str = None, limit: int = 10):
    """Read recent messages from a Discord channel."""
    try:
        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        cid = channel_id or os.environ.get("DISCORD_CHANNEL_ID", "")
        if not token:
            return JSONResponse({"error": "DISCORD_BOT_TOKEN not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{DISCORD_BASE}/channels/{cid}/messages?limit={min(limit,50)}",
                headers={"Authorization": f"Bot {token}"}
            )
            return JSONResponse({"ok": r.status_code == 200, "status": r.status_code,
                                 "messages": r.json() if r.status_code == 200 else [], "channel": cid})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/tools/discord/guilds")
async def tool_discord_guilds():
    """List Discord guilds the bot is in."""
    try:
        token = os.environ.get("DISCORD_BOT_TOKEN", "")
        if not token:
            return JSONResponse({"error": "DISCORD_BOT_TOKEN not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{DISCORD_BASE}/users/@me/guilds",
                headers={"Authorization": f"Bot {token}"}
            )
            return JSONResponse({"ok": r.status_code == 200, "guilds": r.json() if r.status_code == 200 else []})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# ── GitHub ────────────────────────────────────────────────────────────────
GITHUB_BASE = "https://api.github.com"

@app.get("/api/tools/github/repos")
async def tool_github_repos():
    """List GitHub repositories accessible with the configured token."""
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            return JSONResponse({"error": "GITHUB_TOKEN not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{GITHUB_BASE}/user/repos?per_page=30&sort=updated",
                headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
            )
            repos = [{"name": x["name"], "full_name": x["full_name"], "private": x["private"],
                      "updated": x["updated_at"], "description": x.get("description","")}
                     for x in (r.json() if r.status_code == 200 else [])]
            return JSONResponse({"ok": r.status_code == 200, "repos": repos, "count": len(repos)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/tools/github/file")
async def tool_github_file(body: dict):
    """Read a file from a GitHub repo."""
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        repo = body.get("repo", "one2lv-com/One2lvos")
        path = body.get("path", "README.md")
        ref = body.get("ref", "main")
        if not token:
            return JSONResponse({"error": "GITHUB_TOKEN not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{GITHUB_BASE}/repos/{repo}/contents/{path}?ref={ref}",
                headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
            )
            if r.status_code == 200:
                data = r.json()
                import base64
                content = base64.b64decode(data.get("content","")).decode("utf-8","replace") if data.get("encoding") == "base64" else data.get("content","")
                return JSONResponse({"ok": True, "path": path, "repo": repo, "content": content[:8000], "sha": data.get("sha"), "size": data.get("size")})
            return JSONResponse({"ok": False, "status": r.status_code, "error": r.text[:200]})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.post("/api/tools/github/search")
async def tool_github_search(body: dict):
    """Search GitHub code or issues."""
    try:
        token = os.environ.get("GITHUB_TOKEN", "")
        q = body.get("query", "")
        search_type = body.get("type", "code")  # code | issues | repos
        if not token:
            return JSONResponse({"error": "GITHUB_TOKEN not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{GITHUB_BASE}/search/{search_type}?q={q}&per_page=10",
                headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
            )
            return JSONResponse({"ok": r.status_code == 200, "results": r.json() if r.status_code == 200 else {}, "status": r.status_code})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# ── Supabase ──────────────────────────────────────────────────────────────
@app.post("/api/tools/supabase/query")
async def tool_supabase_query(body: dict):
    """Query Supabase via the REST API (select only for safety).

    Server-side only: uses the secret/service key so Lumenis can read tables that are
    locked to the service role (e.g. `memories`). This route is bound to 127.0.0.1 and is
    not proxied by public_bridge.py, so the key never reaches the browser, app or guests.
    The key is never echoed back in responses.
    """
    try:
        url = os.environ.get("SUPABASE_URL", "")
        key = os.environ.get("SUPABASE_SERVICE_KEY", "") or os.environ.get("SUPABASE_ANON_KEY", "")
        key_role = "service" if os.environ.get("SUPABASE_SERVICE_KEY") else "anon"
        if not url or not key:
            return JSONResponse({"error": "Supabase not configured"}, status_code=503)
        table = body.get("table", "")
        select = body.get("select", "*")
        filters = body.get("filters", {})  # {"column": "eq.value"}
        limit = min(int(body.get("limit", 20)), 100)
        if not table:
            return JSONResponse({"error": "table required"}, status_code=400)
        params = f"select={select}&limit={limit}"
        for col, val in filters.items():
            params += f"&{col}={val}"
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{url}/rest/v1/{table}?{params}",
                headers={"apikey": key, "Authorization": f"Bearer {key}"}
            )
            out = {"ok": r.status_code == 200, "table": table, "rows": r.json() if r.status_code == 200 else [],
                   "status": r.status_code, "key_role": key_role}
            if r.status_code != 200:
                try:
                    out["error"] = r.json().get("message", r.text[:200])
                except Exception:
                    out["error"] = r.text[:200]
            return JSONResponse(out)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/tools/supabase/tables")
async def tool_supabase_tables():
    """List Supabase tables."""
    try:
        url = os.environ.get("SUPABASE_URL", "")
        key = os.environ.get("SUPABASE_SERVICE_KEY", os.environ.get("SUPABASE_ANON_KEY",""))
        if not url or not key:
            return JSONResponse({"error": "Supabase not configured"}, status_code=503)
        async with _httpx_tools.AsyncClient(timeout=15) as c:
            r = await c.get(f"{url}/rest/v1/",
                headers={"apikey": key, "Authorization": f"Bearer {key}"}
            )
            return JSONResponse({"ok": r.status_code == 200, "schema": r.json() if r.status_code == 200 else {}, "status": r.status_code})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

# ── Snapshot / Core OS ────────────────────────────────────────────────────
@app.post("/api/tools/snapshot/create")
async def tool_snapshot_create(body: dict):
    """Create a One2lvOS system snapshot."""
    try:
        label = body.get("label", f"snapshot_{int(time.time())}")
        snap_dir = Path(__file__).parent / "snapshots"
        snap_dir.mkdir(exist_ok=True)
        snap_path = snap_dir / f"{label}.json"
        stats = compass.get_stats()
        facts = compass.get_all_facts()
        snapshot_data = {
            "label": label,
            "created_at": time.time(),
            "compass_stats": stats,
            "facts": facts,
            "env": {k: "***" if "KEY" in k or "TOKEN" in k or "SECRET" in k or "PASSWORD" in k else v
                    for k, v in os.environ.items() if k.startswith(("NVIDIA","ASTRA","DISCORD","SUPABASE","MATON","PORT","NODE_ENV","LLM"))},
        }
        snap_path.write_text(json.dumps(snapshot_data, indent=2))
        return JSONResponse({"ok": True, "label": label, "path": str(snap_path),
                             "sessions": stats.get("total_sessions",0), "facts": stats.get("total_facts",0)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/tools/snapshot/list")
async def tool_snapshot_list():
    """List all system snapshots."""
    try:
        snap_dir = Path(__file__).parent / "snapshots"
        snap_dir.mkdir(exist_ok=True)
        snaps = []
        for f in sorted(snap_dir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                data = json.loads(f.read_text())
                snaps.append({"label": data.get("label", f.stem), "created_at": data.get("created_at"), "path": str(f)})
            except Exception:
                pass
        return JSONResponse({"snapshots": snaps, "count": len(snaps)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@app.get("/api/tools/system/manifest")
async def tool_system_manifest():
    """Get the current One2lvOS system manifest."""
    try:
        manifest_path = Path(__file__).parent / "services" / "manifest.json"
        if not manifest_path.exists():
            manifest_path = Path(__file__).parent / "MANIFEST.json"
        if manifest_path.exists():
            return JSONResponse(json.loads(manifest_path.read_text()))
        return JSONResponse({"error": "manifest not found"}, status_code=404)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

def _owner_http(request: Request) -> bool:
    """Owner over HTTP: this machine, or the tunnel with Cloudflare Access sign-in headers."""
    h = request.headers
    if not h.get("cf-connecting-ip"):
        return True
    return bool(h.get("cf-access-jwt-assertion") or h.get("cf-access-authenticated-user-email"))


# ── Lumenis' terminal over HTTP (owner only): the same gate as Lumenis' local.terminal ──
@app.post("/api/lumenis/terminal")
async def lumenis_terminal_run(request: Request):
    """Run one command through local.terminal as One2lv: tiers, refusals, audit log and scrubbing apply."""
    if not _owner_http(request):
        return JSONResponse({"error": "owner sign-in required"}, status_code=403)
    from lumenis_reactor_core import tool_engine as _te, lumenis_terminal as _lt
    try:
        body = await request.json()
    except Exception:
        body = {}
    args = {k: body[k] for k in ("command", "cwd", "timeout") if k in body}
    out = await _te.dispatch("local.terminal", args, caller="owner")
    out["chat"] = _lt.format_for_chat(out)
    return JSONResponse(out, status_code=200 if out.get("ok") or out.get("held_for_approval") else out.get("status", 400))


@app.get("/api/lumenis/terminal/log")
async def lumenis_terminal_log(request: Request, limit: int = 50):
    if not _owner_http(request):
        return JSONResponse({"error": "owner sign-in required"}, status_code=403)
    from lumenis_reactor_core import lumenis_terminal as _lt
    return JSONResponse({"entries": _lt.recent(max(1, min(limit, 500)))})


# ── Owner key settings + real PTY terminal (owner only; never echoes secret values) ──
from lumenis_reactor_core import pty_terminal as _pty

_KEY_FIELDS = ["NVIDIA_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ASTRA_DB_API_ENDPOINT",
               "ASTRA_DB_APPLICATION_TOKEN", "TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "ONE2LV_TERMINAL_TOKEN"]
_KEY_PLAIN = {"LLM_BASE_URL", "LLM_MODEL", "ASTRA_DB_API_ENDPOINT"}   # not secrets: value may be shown


def _user_env_path() -> Path:
    custom = os.environ.get("LUMENIS_ENV_FILE", "").strip()
    if custom:
        return Path(custom)
    if os.environ.get("ONE2LVOS_ANDROID") == "1":
        return Path(os.environ.get("HOME", ".")) / "one2lv_user.env"
    return Path(__file__).parent / ".env"


def _env_write(updates: dict) -> None:
    path = _user_env_path()
    lines = path.read_text().splitlines() if path.exists() else []
    done = set()
    out = []
    for ln in lines:
        k = ln.split("=", 1)[0].strip().removeprefix("export ").strip() if "=" in ln and not ln.lstrip().startswith("#") else None
        if k in updates:
            if k not in done and updates[k] is not None:
                out.append(f"{k}={updates[k]}")
            done.add(k)
        else:
            out.append(ln)
    for k, v in updates.items():
        if k not in done and v is not None:
            out.append(f"{k}={v}")
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def _key_status() -> dict:
    res = {}
    for k in _KEY_FIELDS:
        v = os.environ.get(k, "")
        e = {"set": bool(v)}
        if v and k in _KEY_PLAIN:
            e["value"] = v
        elif v and len(v) >= 12:
            e["last4"] = v[-4:]
        res[k] = e
    return res


@app.get("/api/owner/keys")
async def owner_keys_status(request: Request):
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in required"}, status_code=403)
    return JSONResponse({"ok": True, "keys": _key_status(), "env_file": _user_env_path().name,
                         "note": "Values are never returned for secrets, only set/not set and the last 4 characters."})


@app.post("/api/owner/keys")
async def owner_keys_set(request: Request):
    """Body {"KEY": "value"}; an empty string removes the key. Written to the private env file (mode 600)
    and applied to this process's environment. Code that reads a key only at import or start needs a restart."""
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in required"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "JSON body required"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=400)
    updates = {}
    for k, v in body.items():
        if k not in _KEY_FIELDS:
            return JSONResponse({"ok": False, "error": f"unknown setting: {k}"}, status_code=400)
        if not isinstance(v, str) or len(v) > 4096 or any(c in v for c in "\r\n\x00"):
            return JSONResponse({"ok": False, "error": f"invalid value for {k}"}, status_code=400)
        updates[k] = v.strip() if v.strip() else None
    if not updates:
        return JSONResponse({"ok": False, "error": "nothing to save"}, status_code=400)
    try:
        _env_write(updates)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"could not write env file: {type(e).__name__}"}, status_code=500)
    for k, v in updates.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    return JSONResponse({"ok": True, "saved": sorted(updates), "keys": _key_status(), "env_file": _user_env_path().name,
                         "restart_note": "Saved and applied to the running reactor where a key is read when used. "
                                         "Anything that reads a key only at startup (Telegram bot, Discord listener, model clients "
                                         "built at boot) needs a restart of the reactor"})


@app.get("/api/terminal/pty_status")
async def pty_terminal_status(request: Request):
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in required"}, status_code=403)
    st = _pty.status()
    st["ok"] = True
    st["runs_on"] = "the machine running this reactor (" + st["host"] + ")"
    return JSONResponse(st)


@app.websocket("/ws/pty")
async def pty_terminal_ws(ws: WebSocket):
    """Real PTY shell on the reactor host. Needs ONE2LV_TERMINAL=1 and ONE2LV_TERMINAL_TOKEN, an owner connection,
    and the token as the first frame."""
    if not _pty.enabled() or not _slash.owner_from_ws(ws.headers, {}):
        await ws.close(code=1008)
        return
    await ws.accept()

    async def recv():
        try:
            return await ws.receive_text()
        except Exception:
            return None
    await _pty.serve_session(recv, ws.send_text, require_auth=True)
    try:
        await ws.close()
    except Exception:
        pass


@app.get("/terminal", response_class=HTMLResponse)
async def serve_terminal():
    return (Path(__file__).parent / "static" / "terminal.html").read_text()


@app.post("/api/tools/system/revert")
async def tool_system_revert(request: Request):
    """Safe revert-to-working (owner only). Body {} -> preview with a one-time code;
    {"confirm": "<code>"} -> backup branch + bundle, then the known-good tag's files as a NEW commit.
    Replaces the old open `git fetch && git reset --hard origin/main`, which could wipe local work."""
    from lumenis_reactor_core import revert as _rv
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "owner sign-in (Cloudflare Access) required"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        if body.get("undo"):
            out = _rv.undo(str(body["undo"]))
        elif body.get("confirm"):
            out = _rv.run(str(body["confirm"]))
        elif body.get("tags"):
            out = {"ok": True, "tags": _rv.known_good()}
        else:
            out = _rv.preview(body.get("target"))
    except Exception as e:
        out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    return JSONResponse(out, status_code=200 if out.get("ok") else 409)


# ── Tool Registry — lets the UI enumerate all available tools ─────────────
TOOL_REGISTRY = [
    {"id": "memory.store",       "label": "Store Memory",       "method": "POST", "path": "/api/tools/memory/store",        "category": "Memory",   "icon": "🧠", "params": ["key","text"]},
    {"id": "memory.search",      "label": "Search Memory",      "method": "POST", "path": "/api/tools/memory/search",       "category": "Memory",   "icon": "🔍", "params": ["query","limit"]},
    {"id": "memory.astra_status", "label": "Astra Memory Status", "method": "GET", "path": "/api/tools/memory/astra_status", "category": "Memory",   "icon": "🧪", "params": []},
    {"id": "memory.all",         "label": "All Memories",       "method": "GET",  "path": "/api/tools/memory/all",          "category": "Memory",   "icon": "📚", "params": []},
    {"id": "discord.send",       "label": "Discord Send",       "method": "POST", "path": "/api/tools/discord/send",        "category": "Discord",  "icon": "💬", "params": ["content","channel_id"]},
    {"id": "discord.messages",   "label": "Discord Read",       "method": "GET",  "path": "/api/tools/discord/messages",    "category": "Discord",  "icon": "📨", "params": ["limit"]},
    {"id": "discord.guilds",     "label": "Discord Guilds",     "method": "GET",  "path": "/api/tools/discord/guilds",      "category": "Discord",  "icon": "🏰", "params": []},
    {"id": "github.repos",       "label": "GitHub Repos",       "method": "GET",  "path": "/api/tools/github/repos",        "category": "GitHub",   "icon": "🐙", "params": []},
    {"id": "github.file",        "label": "GitHub File",        "method": "POST", "path": "/api/tools/github/file",         "category": "GitHub",   "icon": "📄", "params": ["repo","path","ref"]},
    {"id": "github.search",      "label": "GitHub Search",      "method": "POST", "path": "/api/tools/github/search",       "category": "GitHub",   "icon": "🔎", "params": ["query","type"]},
    {"id": "supabase.query",     "label": "Supabase Query",     "method": "POST", "path": "/api/tools/supabase/query",      "category": "Supabase", "icon": "🗄️", "params": ["table","select","filters"]},
    {"id": "supabase.tables",    "label": "Supabase Tables",    "method": "GET",  "path": "/api/tools/supabase/tables",     "category": "Supabase", "icon": "🗃️", "params": []},
    {"id": "snapshot.create",    "label": "Create Snapshot",    "method": "POST", "path": "/api/tools/snapshot/create",     "category": "System",   "icon": "💾", "params": ["label"]},
    {"id": "system.revert",      "label": "Revert to Working",  "method": "POST", "path": "/api/tools/system/revert",       "category": "System",   "icon": "↺", "params": []},
    {"id": "snapshot.list",      "label": "List Snapshots",     "method": "GET",  "path": "/api/tools/snapshot/list",       "category": "System",   "icon": "📋", "params": []},
    {"id": "system.manifest",    "label": "System Manifest",    "method": "GET",  "path": "/api/tools/system/manifest",     "category": "System",   "icon": "📜", "params": []},
    {"id": "network.fetch",      "label": "Network Fetch",      "method": "POST", "path": "/api/network/fetch",             "category": "Network",  "icon": "🌐", "params": ["url","method","headers","body"]},
    {"id": "terminal.exec",      "label": "Terminal Exec",      "method": "POST", "path": "/api/terminal",                  "category": "Terminal", "icon": "⚡", "params": ["command"]},
    {"id": "facts.store",        "label": "Store Fact",         "method": "POST", "path": "/api/facts",                     "category": "Memory",   "icon": "📝", "params": ["key","value"]},
    {"id": "facts.all",          "label": "All Facts",          "method": "GET",  "path": "/api/facts/all",                 "category": "Memory",   "icon": "🗂️", "params": []},
    {"id": "ionos.diagnostics",  "label": "IONOS Server Diagnostics", "method": "GET", "path": "/api/ionos/diagnostics", "category": "Hosting",  "icon": "🩺", "params": ["check"]},
    {"id": "ionos.sftp_check",   "label": "IONOS SFTP Login Test", "method": "GET",  "path": "/api/ionos/sftp-check",          "category": "Hosting",  "icon": "🔑", "params": []},
    {"id": "shared_files.list",  "label": "Shared Folder: List",  "method": "GET",  "path": "/api/tools/shared_files/list",  "category": "Files",    "icon": "📂", "params": ["path"]},
    {"id": "shared_files.read",  "label": "Shared Folder: Read Text File", "method": "GET", "path": "/api/tools/shared_files/read", "category": "Files", "icon": "📄", "params": ["path","offset"]},
]

@app.get("/api/tools/registry")
async def tool_registry():
    """Return the full tool registry available to Lumenis."""
    return JSONResponse({"tools": TOOL_REGISTRY, "count": len(TOOL_REGISTRY)})

# ── sfcompute Autoresearch MCP bridge (🧲 X-Lumenis-Auth on every upstream call, ∆| bodies accepted) ──
try:
    from lumenis_reactor_core.sfcompute_mcp import router as _sfcompute_router, REGISTRY_ENTRIES as _SFC_TOOLS
    app.include_router(_sfcompute_router)
    TOOL_REGISTRY.extend(_SFC_TOOLS)
except Exception as _sfc_err:  # never let the bridge break the reactor boot
    print(f"⚠ sfcompute MCP bridge not loaded: {_sfc_err}")

# ── Tool engine: learned sfcompute catalog + local tools (/engine). Off with ONE2LVOS_TOOL_ENGINE=0. ──
if os.getenv("ONE2LVOS_TOOL_ENGINE", "1") != "0":
    try:
        from lumenis_reactor_core import tool_engine as _tool_engine
        _tool_engine.set_fact_sink(lambda k, v: compass.store_fact(key=k, value=v, source="tool_engine"))
        app.include_router(_tool_engine.router)
        TOOL_REGISTRY.extend(_tool_engine.REGISTRY_ENTRIES)
    except Exception as _te_err:  # never let the engine break the reactor boot
        print(f"⚠ tool engine not loaded: {_te_err}")
    try:  # in-desktop browser: headless Chromium streamed to a desktop window (starts on first use)
        from lumenis_reactor_core import web_browser as _web_browser
        app.include_router(_web_browser.router)
    except Exception as _wb_err:
        print(f"⚠ desktop browser not loaded: {_wb_err}")
    try:  # Android runtime (emulator + adb); nothing starts until POST /api/android/boot
        from lumenis_reactor_core import android_runtime as _android_rt
        app.include_router(_android_rt.router)
    except Exception as _ar_err:
        print(f"⚠ android runtime not loaded: {_ar_err}")

# ── Who Dat identity handshake + per-owner key vault (/whodat). Status only goes in the tool list:
#    Lumenis gets no tool that reads keys; keys are released only to a signed, enrolled system. ──
try:
    from whodat.api import router as _whodat_router, REGISTRY_ENTRIES as _WHODAT_TOOLS
    app.include_router(_whodat_router)
    TOOL_REGISTRY.extend(_WHODAT_TOOLS)
except Exception as _wd_err:  # never let Who Dat break the reactor boot
    print(f"⚠ Who Dat routes not loaded: {_wd_err}")

# ── IONOS webspace diagnostics (Hermes tool) ──
# Read-only. Calls the PHP diagnostics API on the IONOS webspace with IONOS_DIAG_TOKEN
# from .env, and runs a real SFTP key login via ~/bin/ionos_sftp.sh list.
from lumenis_reactor_core import ionos as _ionos

@app.get("/api/ionos/diagnostics")
async def ionos_diagnostics(check: str = "all", summary: bool = False):
    """check = all|ping|env|htaccess|dns|index|http|ssl|sftp|recent. 'all' includes a real SFTP login."""
    check = (check or "all").lower()
    if check not in _ionos.CHECKS:
        return JSONResponse({"ok": False, "error": f"unknown check '{check}'", "checks": list(_ionos.CHECKS)}, status_code=400)
    if check == "all":
        res = await asyncio.to_thread(_ionos.full_diagnostic)
    else:
        res = await asyncio.to_thread(_ionos.run_check, check)
    res["dashboard"] = _ionos.DASHBOARD_URL
    if summary:
        res["summary"] = _ionos.summarize(res)
    return JSONResponse(res, status_code=200 if res.get("ok") else 502)

@app.get("/api/ionos/sftp-check")
async def ionos_sftp_check():
    """Real SFTP login with the reactor's SSH key (lists /one2lvos). Records the result for the dashboard."""
    res = await asyncio.to_thread(_ionos.sftp_check)
    return JSONResponse(res, status_code=200 if res.get("ok") else 502)


# ── Shared folder (WebDAV share webdav_root) — read-only list/read ──
# The council uses lumenis_reactor_core.shared_files in-process (Hermes step). These HTTP
# routes are for direct use and need the same login as the WebDAV share (AI Lobby admin,
# HTTP Basic), with the same lockout: 5 wrong tries -> 10 minutes.
from lumenis_reactor_core import shared_files as _shared
from fastapi import Request as _SFRequest
import base64 as _sf_b64, hmac as _sf_hmac
from collections import defaultdict as _sf_dd, deque as _sf_deque
_SF_FAILS = _sf_dd(_sf_deque)

def _sf_auth(request) -> "JSONResponse | None":
    ip = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")
    now = time.time()
    q = _SF_FAILS[ip]
    while q and q[0] < now - 600:
        q.popleft()
    if len(q) >= 5:
        return JSONResponse({"ok": False, "error": "too many failed logins; try again later"}, status_code=429)
    hdr = request.headers.get("authorization", "")
    user = pw = ""
    if hdr.lower().startswith("basic "):
        try:
            user, _, pw = _sf_b64.b64decode(hdr[6:]).decode("utf-8").partition(":")
        except Exception:
            user = pw = ""
    try:
        with open(Path(__file__).parent / "ai-lobby" / "data" / "config.json") as f:
            adm = json.load(f)["admin"]
        ok = _sf_hmac.compare_digest(user.encode(), str(adm["username"]).encode()) & \
            _sf_hmac.compare_digest(pw.encode(), str(adm["password"]).encode())
    except Exception:
        ok = False
    if not ok:
        if hdr:
            q.append(now)
        return JSONResponse({"ok": False, "error": "login required (AI Lobby admin)"}, status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="One2lvOS Files"'})
    return None

@app.get("/api/tools/shared_files/list")
async def shared_files_list(request: _SFRequest, path: str = "", recursive: bool = True):
    """List the WebDAV share (read-only; symlinks not followed)."""
    denied = _sf_auth(request)
    if denied:
        return denied
    try:
        return JSONResponse(await asyncio.to_thread(_shared.list_dir, path, recursive))
    except _shared.SharedFileError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

@app.get("/api/tools/shared_files/read")
async def shared_files_read(request: _SFRequest, path: str, offset: int = 0, max_chars: int = 20000):
    """Read a text file from the WebDAV share (read-only; binary files refused)."""
    denied = _sf_auth(request)
    if denied:
        return denied
    try:
        res = await asyncio.to_thread(_shared.read_file, path, offset, max_chars)
        return JSONResponse(res, status_code=200 if res.get("ok") else 415)
    except _shared.SharedFileError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


# ── AI Lobby Integration ──────────────────────────────────────────────────────
LOBBY_BASE = "http://localhost:8006"

@app.post("/api/tools/lobby/register")
async def tool_lobby_register():
    """Register Lumenis as an agent in the AI Lobby."""
    try:
        payload = {
            "id": "lumenis-reactor",
            "name": "Lumenis Reactor Core",
            "role": "sovereign_ai",
            "description": "ITT Council of Nine — memory, reasoning, 18-tool access, terminal, network, Discord, GitHub, Supabase",
            "ws_url": "ws://localhost:8000/ws",
            "api_url": "http://localhost:8000",
            "capabilities": ["chat","memory","tools","terminal","network","discord","github","supabase","vector_memory","snapshots"],
            "status": "ACTIVE",
            "council_seats": ["Sentinel","Navigator","Witness","Forge","Oracle","Weaver","Hermes","Architect","Gambit"],
            "tool_count": len(TOOL_REGISTRY),
        }
        async with _httpx_tools.AsyncClient(timeout=8) as c:
            r = await c.post(f"{LOBBY_BASE}/agents/register", json=payload)
            return JSONResponse({"ok": r.status_code == 200, "status": r.status_code, "response": r.json() if r.status_code == 200 else r.text[:200]})
    except Exception as e:
        return JSONResponse({"error": str(e), "hint": "Start AI Lobby: python3 ai_lobby.py"}, status_code=503)

@app.get("/api/tools/lobby/agents")
async def tool_lobby_agents():
    """List all agents registered in the AI Lobby."""
    try:
        async with _httpx_tools.AsyncClient(timeout=8) as c:
            r = await c.get(f"{LOBBY_BASE}/agents")
            return JSONResponse({"ok": r.status_code == 200, "agents": r.json() if r.status_code == 200 else [], "status": r.status_code})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=503)

@app.post("/api/tools/lobby/broadcast")
async def tool_lobby_broadcast(body: dict, request: Request):
    """Broadcast a message to all agents in the AI Lobby (owner only: the lobby trusts this machine)."""
    if not _owner_http(request):
        return JSONResponse({"ok": False, "error": "broadcast is owner-only"}, status_code=403)
    try:
        content = body.get("message", "")
        if not content:
            return JSONResponse({"error": "message required"}, status_code=400)
        payload = {"from": "lumenis-reactor", "content": content, "type": body.get("type","announcement")}
        async with _httpx_tools.AsyncClient(timeout=8) as c:
            r = await c.post(f"{LOBBY_BASE}/broadcast", json=payload)
            return JSONResponse({"ok": r.status_code in (200, 201), "status": r.status_code})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=503)

# Add lobby tools to the registry
TOOL_REGISTRY.extend([
    {"id": "lobby.register",  "label": "Register in Lobby",   "method": "POST", "path": "/api/tools/lobby/register",  "category": "Lobby", "icon": "📡", "params": []},
    {"id": "lobby.agents",    "label": "List Lobby Agents",    "method": "GET",  "path": "/api/tools/lobby/agents",     "category": "Lobby", "icon": "🤖", "params": []},
    {"id": "lobby.broadcast", "label": "Lobby Broadcast",      "method": "POST", "path": "/api/tools/lobby/broadcast",  "category": "Lobby", "icon": "📢", "params": ["message","type"]},
])

# =============================================================================
#  VectorFS — persistent cosine-similarity search (mirrors interplanetary-disk)
# =============================================================================
import struct, math as _math

_DB_PATH = os.path.join(os.path.dirname(__file__), "compass.db")

def _vec_db():
    """Return a compass.db connection with vectors + checkpoints tables ensured."""
    conn = sqlite3.connect(_DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS vectors (
        id         TEXT PRIMARY KEY,
        path       TEXT NOT NULL,
        vector     BLOB NOT NULL,
        dimension  INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS checkpoints (
        id         TEXT PRIMARY KEY,
        label      TEXT NOT NULL,
        state_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""")
    conn.commit()
    return conn

def _encode_vec(v: list) -> bytes:
    return struct.pack(f'{len(v)}f', *v)

def _decode_vec(b: bytes) -> list:
    n = len(b) // 4
    return list(struct.unpack(f'{n}f', b))

def _cosine(a, b):
    if len(a) != len(b): return 0.0
    dot = sum(x*y for x,y in zip(a,b))
    na  = _math.sqrt(sum(x*x for x in a))
    nb  = _math.sqrt(sum(x*x for x in b))
    return dot / (na * nb) if na and nb else 0.0


@app.post("/vectorfs/index")
async def vectorfs_index(body: dict):
    """Index a path+vector pair into the persistent vector store."""
    path   = body.get("path","").strip()
    vector = body.get("vector",[])
    if not path or not vector:
        return JSONResponse({"error": "path and vector required"}, status_code=400)
    vid = f"{path}_{int(datetime.now().timestamp()*1000)}"
    try:
        conn = _vec_db()
        conn.execute(
            "INSERT OR REPLACE INTO vectors (id, path, vector, dimension, updated_at) VALUES (?,?,?,?,?)",
            (path, path, _encode_vec(vector), len(vector), datetime.now().isoformat())
        )
        conn.commit(); conn.close()
        return JSONResponse({"indexed": path, "dimension": len(vector)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/vectorfs/search")
async def vectorfs_search(body: dict):
    """Cosine-similarity search over the persistent vector store."""
    query = body.get("queryVector", body.get("vector", []))
    top_k = int(body.get("topK", body.get("top_k", 10)))
    if not query:
        return JSONResponse({"error": "queryVector required"}, status_code=400)
    try:
        conn  = _vec_db()
        rows  = conn.execute("SELECT path, vector FROM vectors").fetchall()
        conn.close()
        results = sorted(
            [{"path": r[0], "similarity": _cosine(query, _decode_vec(r[1]))} for r in rows],
            key=lambda x: x["similarity"], reverse=True
        )
        return JSONResponse({"results": results[:top_k], "total_indexed": len(rows)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/vectorfs/stats")
async def vectorfs_stats():
    """Return VectorFS index statistics."""
    try:
        conn = _vec_db()
        count = conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]
        recent = conn.execute("SELECT path, updated_at FROM vectors ORDER BY updated_at DESC LIMIT 5").fetchall()
        conn.close()
        return JSONResponse({"indexed_count": count, "recent": [{"path":r[0],"updated_at":r[1]} for r in recent]})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# =============================================================================
#  Checkpoints — persistent to compass.db
# =============================================================================
import json as _json_mod

@app.post("/api/checkpoints")
async def create_checkpoint(body: dict):
    """Create a named checkpoint persisted to compass.db."""
    label      = body.get("label", "auto")
    state_json = body.get("state", body)
    cid        = f"checkpoint_{int(datetime.now().timestamp()*1000)}"
    try:
        conn = _vec_db()
        conn.execute(
            "INSERT INTO checkpoints (id, label, state_json, created_at) VALUES (?,?,?,?)",
            (cid, label, _json_mod.dumps(state_json), datetime.now().timestamp())
        )
        conn.commit(); conn.close()
        return JSONResponse({"id": cid, "label": label, "created": True})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/checkpoints")
async def list_checkpoints(limit: int = 10):
    """List recent checkpoints from compass.db."""
    try:
        conn = _vec_db()
        rows = conn.execute(
            "SELECT id, label, created_at FROM checkpoints ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return JSONResponse({"checkpoints": [{"id":r[0],"label":r[1],"created_at":r[2]} for r in rows], "count": len(rows)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/checkpoints/{checkpoint_id}")
async def get_checkpoint(checkpoint_id: str):
    """Retrieve a checkpoint's full state from compass.db."""
    try:
        conn = _vec_db()
        row  = conn.execute("SELECT id, label, state_json, created_at FROM checkpoints WHERE id=?", (checkpoint_id,)).fetchone()
        conn.close()
        if not row:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({"id":row[0], "label":row[1], "state":_json_mod.loads(row[2]), "created_at":row[3]})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# Register VectorFS + Checkpoint tools
TOOL_REGISTRY.extend([
    {"id": "vectorfs.index",    "label": "VectorFS Index",       "method": "POST", "path": "/vectorfs/index",       "category": "VectorFS",    "icon": "🧭", "params": ["path","vector"]},
    {"id": "vectorfs.search",   "label": "VectorFS Search",      "method": "POST", "path": "/vectorfs/search",      "category": "VectorFS",    "icon": "🔍", "params": ["queryVector","topK"]},
    {"id": "vectorfs.stats",    "label": "VectorFS Stats",        "method": "GET",  "path": "/vectorfs/stats",       "category": "VectorFS",    "icon": "📊", "params": []},
    {"id": "checkpoint.create", "label": "Create Checkpoint",     "method": "POST", "path": "/api/checkpoints",      "category": "Checkpoints", "icon": "💾", "params": ["label","state"]},
    {"id": "checkpoint.list",   "label": "List Checkpoints",      "method": "GET",  "path": "/api/checkpoints",      "category": "Checkpoints", "icon": "📋", "params": []},
    {"id": "checkpoint.get",    "label": "Get Checkpoint",        "method": "GET",  "path": "/api/checkpoints/{id}", "category": "Checkpoints", "icon": "📂", "params": ["id"]},
])

# =============================================================================
#  GOVERNANCE LAYER — Council Vote Applied
#  Item 1 FULL:    Objectives (autonomous sub-goal origination)
#  Item 2 PARTIAL: Identity file read/write (Soul.md, Memory.md, skills.md, tools.md)
#  Item 3 FULL:    Dynamic service registration
#  Item 4 PARTIAL: Conflict priority matrix (enforced in trigger engine)
#  Item 6 GRANT:   Infrastructure changes (self-authorized, logged)
# =============================================================================

_IDENTITY_DIR = Path(__file__).parent
_IDENTITY_FILES = {
    "soul":   _IDENTITY_DIR / "Soul.md",
    "memory": _IDENTITY_DIR / "Memory.md",
    "skills": _IDENTITY_DIR / "skills.md",
    "tools":  _IDENTITY_DIR / "tools.md",
}

def _gov_db():
    """Ensure objectives + services_watch tables exist."""
    conn = sqlite3.connect(_DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS objectives (
        id          TEXT PRIMARY KEY,
        title       TEXT NOT NULL,
        description TEXT,
        status      TEXT NOT NULL DEFAULT 'active',
        priority    INTEGER NOT NULL DEFAULT 5,
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS services_watch (
        id          TEXT PRIMARY KEY,
        name        TEXT NOT NULL,
        url         TEXT NOT NULL,
        enabled     INTEGER NOT NULL DEFAULT 1,
        added_at    REAL NOT NULL
    )""")
    conn.commit()
    return conn


# ── Item 1: Objectives ────────────────────────────────────────────────────────

@app.post("/api/objectives")
async def create_objective(body: dict):
    """Lumenis creates a new autonomous objective."""
    title = body.get("title", "").strip()
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)
    oid = f"obj_{int(datetime.now().timestamp()*1000)}"
    now = datetime.now().timestamp()
    try:
        conn = _gov_db()
        conn.execute(
            "INSERT INTO objectives (id,title,description,status,priority,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
            (oid, title, body.get("description",""), body.get("status","active"),
             int(body.get("priority", 5)), now, now)
        )
        conn.commit(); conn.close()
        await broadcast({"type": "objective_created", "id": oid, "title": title})
        return JSONResponse({"id": oid, "title": title, "created": True})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/objectives")
async def list_objectives(status: str = None):
    """List active objectives from compass.db."""
    try:
        conn = _gov_db()
        if status:
            rows = conn.execute(
                "SELECT id,title,description,status,priority,created_at,updated_at FROM objectives WHERE status=? ORDER BY priority ASC, created_at ASC",
                (status,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id,title,description,status,priority,created_at,updated_at FROM objectives ORDER BY priority ASC, created_at ASC"
            ).fetchall()
        conn.close()
        keys = ("id","title","description","status","priority","created_at","updated_at")
        return JSONResponse({"objectives": [dict(zip(keys,r)) for r in rows], "count": len(rows)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.patch("/api/objectives/{objective_id}")
async def update_objective(objective_id: str, body: dict):
    """Update objective status or priority."""
    try:
        conn = _gov_db()
        fields, vals = [], []
        for f in ("title","description","status","priority"):
            if f in body:
                fields.append(f"{f}=?"); vals.append(body[f])
        if not fields:
            return JSONResponse({"error": "nothing to update"}, status_code=400)
        fields.append("updated_at=?"); vals.append(datetime.now().timestamp())
        vals.append(objective_id)
        conn.execute(f"UPDATE objectives SET {', '.join(fields)} WHERE id=?", vals)
        conn.commit(); conn.close()
        await broadcast({"type": "objective_updated", "id": objective_id, "changes": body})
        return JSONResponse({"updated": objective_id})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Item 2: Identity file read/write ─────────────────────────────────────────

def _identity_route(key: str):
    async def _read():
        p = _IDENTITY_FILES[key]
        return JSONResponse({"file": key, "content": p.read_text() if p.exists() else ""})
    async def _write(body: dict):
        content = body.get("content","")
        if not content:
            return JSONResponse({"error": "content required"}, status_code=400)
        _IDENTITY_FILES[key].write_text(content)
        return JSONResponse({"file": key, "written": True, "bytes": len(content)})
    return _read, _write

_soul_read,   _soul_write   = _identity_route("soul")
_memory_read, _memory_write = _identity_route("memory")
_skills_read, _skills_write = _identity_route("skills")
_tools_read,  _tools_write  = _identity_route("tools")

app.add_api_route("/api/soul",         _soul_read,   methods=["GET"])
app.add_api_route("/api/soul",         _soul_write,  methods=["PUT"])
app.add_api_route("/api/memory",       _memory_read, methods=["GET"])
app.add_api_route("/api/memory",       _memory_write,methods=["PUT"])
app.add_api_route("/api/skills",       _skills_read, methods=["GET"])
app.add_api_route("/api/skills",       _skills_write,methods=["PUT"])
app.add_api_route("/api/tools-manifest", _tools_read,  methods=["GET"])
app.add_api_route("/api/tools-manifest", _tools_write, methods=["PUT"])


# ── Item 3: Dynamic service registration ─────────────────────────────────────

@app.post("/api/services")
async def register_service(body: dict):
    """Register a new service into the dynamic watch list."""
    name = body.get("name","").strip()
    url  = body.get("url","").strip()
    if not name or not url:
        return JSONResponse({"error": "name and url required"}, status_code=400)
    sid  = f"svc_{name.lower().replace(' ','_')}"
    conn = _gov_db()
    conn.execute(
        "INSERT OR REPLACE INTO services_watch (id,name,url,enabled,added_at) VALUES (?,?,?,1,?)",
        (sid, name, url, datetime.now().timestamp())
    )
    conn.commit(); conn.close()
    await broadcast({"type": "service_registered", "id": sid, "name": name, "url": url})
    return JSONResponse({"id": sid, "name": name, "url": url, "registered": True})


@app.get("/api/services")
async def list_services():
    """List all dynamically registered services."""
    conn = _gov_db()
    rows = conn.execute("SELECT id,name,url,enabled,added_at FROM services_watch ORDER BY added_at").fetchall()
    conn.close()
    keys = ("id","name","url","enabled","added_at")
    return JSONResponse({"services": [dict(zip(keys,r)) for r in rows], "count": len(rows)})


@app.delete("/api/services/{service_id}")
async def remove_service(service_id: str):
    """Disable a service from the watch list."""
    conn = _gov_db()
    conn.execute("UPDATE services_watch SET enabled=0 WHERE id=?", (service_id,))
    conn.commit(); conn.close()
    return JSONResponse({"disabled": service_id})


# ── Item 6: Infrastructure change authorization (GRANT) ──────────────────────

_INFRA_LOG = []  # in-memory + persisted to compass facts

@app.post("/api/infra/change")
async def infra_change(body: dict):
    """Self-authorized infrastructure change. Logged to compass.db. No human sign-off required."""
    action      = body.get("action","").strip()
    target      = body.get("target","").strip()
    description = body.get("description","")

    ALLOWED_ACTIONS = ("restart", "register_service", "remove_service",
                       "write_identity", "create_objective", "schema_repair", "broadcast")
    if action not in ALLOWED_ACTIONS:
        return JSONResponse({"error": f"action '{action}' not in GRANT list: {ALLOWED_ACTIONS}"}, status_code=403)

    cid = f"infra_{int(datetime.now().timestamp()*1000)}"
    entry = {"id": cid, "action": action, "target": target,
             "description": description, "ts": datetime.now().isoformat(), "authorized_by": "GRANT"}
    _INFRA_LOG.append(entry)

    try:
        compass.store_fact(key=f"infra.{action}.{cid}", value=_json_mod.dumps(entry), source="infra_grant")
    except Exception:
        pass

    await broadcast({"type": "infra_change", **entry})
    return JSONResponse({"executed": cid, "action": action, "target": target, "authorized_by": "GRANT"})


@app.get("/api/infra/log")
async def infra_log(limit: int = 20):
    """Return recent self-authorized infrastructure changes."""
    return JSONResponse({"log": _INFRA_LOG[-limit:], "total": len(_INFRA_LOG)})


# =============================================================================
#  REVIVAL LAYER — lumenis_v7 + lumenis-control + minmax/Phase 9
# =============================================================================

# ── v7 Revival: lowdb-compatible JSON memory export ──────────────────────────
@app.get("/api/memory/json")
async def memory_json_export():
    """Export FluxCompass as lowdb-compatible JSON (lumenis_v7 format)."""
    import time as _time
    conn = sqlite3.connect(_DB_PATH)
    cur  = conn.cursor()
    cur.execute("SELECT key, value, source, created_at FROM facts ORDER BY created_at DESC")
    facts_rows = [{"key": r[0], "value": r[1], "source": r[2], "created_at": r[3]} for r in cur.fetchall()]
    cur.execute("SELECT id, role, content, seat, created_at FROM messages ORDER BY created_at DESC LIMIT 200")
    msgs = [{"id": r[0], "role": r[1], "content": r[2], "seat": r[3], "created_at": r[4]} for r in cur.fetchall()]
    conn.close()
    return JSONResponse({
        "councilLogs": msgs,
        "facts":       facts_rows,
        "meta": {"format": "lowdb-compat", "source": "FluxCompass SQLite", "exported": _time.time(), "version": "lumenis_v8+"},
    })

# ── lumenis-control Revival: 9-model AI suite registry ───────────────────────
_AI_SUITE = [
    {"id": 1, "name": "Claude Opus 4.6",      "provider": "Anthropic", "model": "claude-opus-4-6",                     "speed_ms": None, "thinking": True,  "key_env": "ANTHROPIC_API_KEY",             "status": "needs_key", "use_case": "Highest quality reasoning"},
    {"id": 2, "name": "Nemotron-Mini-4B",      "provider": "NVIDIA",    "model": "nvidia/nemotron-mini-4b-instruct",    "speed_ms": 500,  "thinking": False, "key_env": "NVIDIA_API_KEY",                "status": "active",    "use_case": "Fast responses, simple tasks"},
    {"id": 3, "name": "Gemma-4-31B-IT",        "provider": "NVIDIA",    "model": "google/gemma-4-31b-it",              "speed_ms": 1200, "thinking": True,  "key_env": "NVIDIA_API_KEY_SECONDARY",      "status": "active",    "use_case": "Code generation, complex reasoning"},
    {"id": 4, "name": "Nemotron-Super-120B",    "provider": "NVIDIA",    "model": "nvidia/nemotron-3-super-120b-a12b",  "speed_ms": 3000, "thinking": True,  "key_env": "NVIDIA_API_KEY_NEMOTRON_SUPER", "status": "active",    "use_case": "Ultra reasoning, deep analysis"},
    {"id": 5, "name": "MiniMax-M2.7",          "provider": "NVIDIA",    "model": "minimax/minimax-01",                 "speed_ms": 1000, "thinking": False, "key_env": "NVIDIA_API_KEY_MINIMAX",        "status": "active",    "use_case": "Balanced performance"},
    {"id": 6, "name": "StepFun-3.5-Flash",     "provider": "NVIDIA",    "model": "stepfun/step-3.5-flash",             "speed_ms": 800,  "thinking": True,  "key_env": "NVIDIA_API_KEY_STEPFUN",        "status": "active",    "use_case": "Fast reasoning tasks"},
    {"id": 7, "name": "Kimi-K2.6",             "provider": "NVIDIA",    "model": "moonshotai/kimi-k2-instruct-0905",   "speed_ms": 1200, "thinking": True,  "key_env": "NVIDIA_API_KEY_KIMI",           "status": "active",    "use_case": "Complex multi-step tasks"},
    {"id": 8, "name": "UnifiedReactor",         "provider": "Lumenis",   "model": "lumenis/unified-reactor",            "speed_ms": None, "thinking": True,  "key_env": "NVIDIA_API_KEY",                "status": "active",    "use_case": "Routes across all models dynamically"},
    {"id": 9, "name": "ITT Council of Nine",    "provider": "Lumenis",   "model": "lumenis/itt-council-v9",             "speed_ms": None, "thinking": True,  "key_env": None,                            "status": "active",    "use_case": "Full 9-seat agent orchestration"},
]

@app.get("/api/models")
async def list_models():
    """9-model AI suite registry (lumenis-control revival)."""
    active  = sum(1 for m in _AI_SUITE if m["status"] == "active")
    pending = sum(1 for m in _AI_SUITE if m["status"] != "active")
    return JSONResponse({"suite": _AI_SUITE, "active": active, "pending": pending, "primary": reactor.get_status().get("model"), "source": "lumenis-control-revival"})

# ── Phase 9 Revival: DeltaEngine — ∆⁹ 9-layer gradient tracking ──────────────
_DELTA_LAYERS = 9

class _DeltaLayer:
    def __init__(self, name: str, weight: float = 1.0):
        self.name = name; self.weight = weight
        self.value = 0.0; self.velocity = 0.0; self.acceleration = 0.0
        self.history: list = []

class _DeltaEngine:
    """∆⁹ 9-layer gradient stack — ported from minmax/Phase 9."""
    LR = 0.01; MOMENTUM = 0.9
    _NAMES = ["thermal", "pulse", "tokens", "nodes", "errors", "sessions", "facts", "vectors", "council"]

    def __init__(self):
        self.layers = [_DeltaLayer(n) for n in self._NAMES]

    def ingest(self, metrics: dict):
        mapping = {
            "thermal":  metrics.get("temperature", 0.18),
            "pulse":    metrics.get("pulse_count", 0) % 1000 / 1000,
            "tokens":   min(metrics.get("tokens_streamed", 0) / 10000, 1.0),
            "nodes":    min(metrics.get("active_nodes", 0) / 10, 1.0),
            "errors":   0.0,
            "sessions": min(metrics.get("sessions", 0) / 100, 1.0),
            "facts":    min(metrics.get("facts", 0) / 500, 1.0),
            "vectors":  min(metrics.get("vectors", 0) / 100, 1.0),
            "council":  min(metrics.get("tokens_streamed", 0) / 5000, 1.0),
        }
        for layer in self.layers:
            target = mapping.get(layer.name, 0.0)
            grad   = target - layer.value
            layer.velocity     = self.MOMENTUM * layer.velocity + self.LR * grad
            layer.acceleration = layer.velocity - (layer.history[-1] if layer.history else 0.0)
            layer.value       += layer.velocity
            layer.history      = (layer.history + [layer.value])[-50:]
        return [{"name": l.name, "value": round(l.value, 4), "velocity": round(l.velocity, 6), "weight": l.weight} for l in self.layers]

_delta_engine = _DeltaEngine()

@app.get("/api/delta")
async def delta_snapshot():
    """∆⁹ Delta Engine — 9-layer gradient state (minmax/Phase 9 revival)."""
    metrics = reactor.get_status()
    metrics["sessions"] = len(compass.list_sessions())
    metrics["facts"]    = compass.get_stats().get("total_facts", 0)
    layers = _delta_engine.ingest(metrics)
    dominant = max(layers, key=lambda l: abs(l["velocity"]))
    return JSONResponse({"delta9": layers, "dominant": dominant, "layers": _DELTA_LAYERS, "symbol": "∆⁹", "source": "minmax-Phase9-revival"})

# ── Phase 9 Revival: Autonomous execution cycle ───────────────────────────────
_CYCLE_LOG: list = []

@app.post("/api/autonomous/cycle")
async def autonomous_cycle(body: dict = None):
    """Trigger one autonomous ITT Council decision cycle (Phase 9 revival)."""
    import time as _time, aiohttp as _aiohttp
    body      = body or {}
    directive = body.get("directive", "evaluate system state and propose next action")
    metrics   = reactor.get_status()
    metrics["sessions"] = len(compass.list_sessions())
    metrics["facts"]    = compass.get_stats().get("total_facts", 0)
    layers    = _delta_engine.ingest(metrics)
    dominant  = max(layers, key=lambda l: abs(l["velocity"]))
    system_prompt = (
        "You are Lumenis, sovereign AI reactor of One2lvOS. "
        "Running autonomous cycle — self-directed, no human prompt. "
        f"Delta Engine dominant layer: '{dominant['name']}' velocity={dominant['velocity']:+.6f}. "
        "Emit ONE concrete autonomous action or goal. One sentence only."
    )
    decision = "autonomous cycle: no LLM backend configured"
    try:
        from lumenis_reactor_core.reactor import _llm_stream, _resolve_backend
        backend = _resolve_backend()
        if backend["key"]:
            parts = []
            async for chunk in _llm_stream(system_prompt, [{"role": "user", "content": directive}], 128, 0.18):
                parts.append(chunk)
            decision = "".join(parts).strip()
    except Exception as e:
        decision = f"cycle error: {e}"
    entry = {"cycle": len(_CYCLE_LOG) + 1, "dominant_layer": dominant["name"], "directive": directive, "decision": decision, "timestamp": _time.time()}
    _CYCLE_LOG.append(entry)
    await broadcast({"type": "autonomous_cycle", **entry})
    return JSONResponse(entry)

@app.get("/api/autonomous/log")
async def autonomous_log(limit: int = 20):
    """Return recent autonomous cycle decisions."""
    return JSONResponse({"log": _CYCLE_LOG[-limit:], "total": len(_CYCLE_LOG)})


# Register governance tools
TOOL_REGISTRY.extend([
    {"id": "objectives.create",  "label": "Create Objective",      "method": "POST",   "path": "/api/objectives",         "category": "Governance", "icon": "🎯", "params": ["title","description","priority"]},
    {"id": "objectives.list",    "label": "List Objectives",        "method": "GET",    "path": "/api/objectives",         "category": "Governance", "icon": "📋", "params": ["status"]},
    {"id": "objectives.update",  "label": "Update Objective",       "method": "PATCH",  "path": "/api/objectives/{id}",    "category": "Governance", "icon": "✏️",  "params": ["status","priority"]},
    {"id": "soul.read",          "label": "Read Soul.md",           "method": "GET",    "path": "/api/soul",               "category": "Identity",   "icon": "🌟", "params": []},
    {"id": "soul.write",         "label": "Write Soul.md",          "method": "PUT",    "path": "/api/soul",               "category": "Identity",   "icon": "✍️",  "params": ["content"]},
    {"id": "memory.md.read",     "label": "Read Memory.md",         "method": "GET",    "path": "/api/memory",             "category": "Identity",   "icon": "🧠", "params": []},
    {"id": "memory.md.write",    "label": "Write Memory.md",        "method": "PUT",    "path": "/api/memory",             "category": "Identity",   "icon": "📝", "params": ["content"]},
    {"id": "skills.read",        "label": "Read skills.md",         "method": "GET",    "path": "/api/skills",             "category": "Identity",   "icon": "⚡", "params": []},
    {"id": "skills.write",       "label": "Write skills.md",        "method": "PUT",    "path": "/api/skills",             "category": "Identity",   "icon": "📝", "params": ["content"]},
    {"id": "tools.read",         "label": "Read tools.md",          "method": "GET",    "path": "/api/tools-manifest",     "category": "Identity",   "icon": "🔧", "params": []},
    {"id": "tools.write",        "label": "Write tools.md",         "method": "PUT",    "path": "/api/tools-manifest",     "category": "Identity",   "icon": "📝", "params": ["content"]},
    {"id": "services.register",  "label": "Register Service",       "method": "POST",   "path": "/api/services",           "category": "Services",   "icon": "📡", "params": ["name","url"]},
    {"id": "services.list",      "label": "List Services",          "method": "GET",    "path": "/api/services",           "category": "Services",   "icon": "🗺️",  "params": []},
    {"id": "services.remove",    "label": "Remove Service",         "method": "DELETE", "path": "/api/services/{id}",      "category": "Services",   "icon": "❌", "params": ["id"]},
    {"id": "infra.change",       "label": "Infra Change (GRANT)",   "method": "POST",   "path": "/api/infra/change",       "category": "Infra",      "icon": "⚙️",  "params": ["action","target","description"]},
    {"id": "infra.log",          "label": "Infra Change Log",       "method": "GET",    "path": "/api/infra/log",          "category": "Infra",      "icon": "📜", "params": []},
])

# =============================================================================
#  RECENT FILES — Lumenis directive: track all file operations
# =============================================================================

def _rf_db():
    conn = sqlite3.connect(_DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS recent_files (
        id         TEXT PRIMARY KEY,
        path       TEXT NOT NULL,
        action     TEXT NOT NULL,
        opened_at  REAL NOT NULL,
        size       INTEGER,
        preview    TEXT
    )""")
    conn.commit()
    return conn


@app.get("/api/recent-files")
async def recent_files_list(limit: int = 20):
    """Return most recently accessed files across all One2lvOS tools."""
    try:
        conn = _rf_db()
        rows = conn.execute(
            "SELECT id, path, action, opened_at, size, preview FROM recent_files "
            "ORDER BY opened_at DESC LIMIT ?", (limit,)
        ).fetchall()
        conn.close()
        return JSONResponse({"files": [
            {"id": r[0], "path": r[1], "action": r[2],
             "opened_at": r[3], "size": r[4], "preview": r[5]}
            for r in rows
        ], "count": len(rows)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/recent-files")
async def recent_files_log(body: dict):
    """Log a file access event. Called by FileTool and any file-aware subsystem."""
    path    = body.get("path", "").strip()
    action  = body.get("action", "read").strip()   # read|write|append|delete|list
    size    = body.get("size")
    preview = body.get("preview", "")
    if not path:
        return JSONResponse({"error": "path required"}, status_code=400)
    try:
        conn = _rf_db()
        # Keep only 200 most recent entries
        count = conn.execute("SELECT COUNT(*) FROM recent_files").fetchone()[0]
        if count >= 200:
            oldest = conn.execute(
                "SELECT id FROM recent_files ORDER BY opened_at ASC LIMIT ?",
                (count - 199,)
            ).fetchall()
            for (oid,) in oldest:
                conn.execute("DELETE FROM recent_files WHERE id=?", (oid,))
        conn.execute(
            "INSERT OR REPLACE INTO recent_files (id,path,action,opened_at,size,preview) VALUES (?,?,?,?,?,?)",
            (str(uuid.uuid4()), path, action, datetime.now().timestamp(),
             size, (preview or "")[:300])
        )
        conn.commit()
        conn.close()
        return JSONResponse({"logged": True, "path": path, "action": action})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.delete("/api/recent-files")
async def recent_files_clear():
    """Clear the recent files history."""
    try:
        conn = _rf_db()
        conn.execute("DELETE FROM recent_files")
        conn.commit()
        conn.close()
        return JSONResponse({"cleared": True})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


TOOL_REGISTRY.extend([
    {"id": "recent.list",  "label": "Recent Files",        "method": "GET",    "path": "/api/recent-files", "category": "Files", "icon": "🕐", "params": ["limit"]},
    {"id": "recent.log",   "label": "Log File Access",     "method": "POST",   "path": "/api/recent-files", "category": "Files", "icon": "📁", "params": ["path","action","size","preview"]},
    {"id": "recent.clear", "label": "Clear Recent Files",  "method": "DELETE", "path": "/api/recent-files", "category": "Files", "icon": "🗑️", "params": []},
    {"id": "watchdog.ping","label": "Watchdog Status",     "method": "GET",    "path": "/api/facts/all",    "category": "System","icon": "🐕", "params": []},
])


# ─────────────────────────────────────────────────────────────────────────────
# RESOURCE REGISTRY — External URLs registered as named One2lvOS resources
# ─────────────────────────────────────────────────────────────────────────────

RESOURCE_REGISTRY: dict = {
    "linux_emulator": {
        "id":           "linux_emulator",
        "name":         "Personal Linux System With Drive",
        "description":  (
            "In-browser x86 Linux emulator with Google Drive integration. "
            "Supports Python, Perl, GCC, wget, ping, telnet. "
            "Runs entirely in the browser — no install required. "
            "Import local files or Google Drive files directly."
        ),
        "url":          "https://thumbsdb.herokuapp.com/linux/",
        "type":         "web_app",
        "category":     "Tools",
        "icon":         "🐧",
        "capabilities": ["shell", "python", "perl", "gcc", "wget", "ping",
                         "telnet", "gdrive_import", "local_file_import"],
        "source":       "thumbsdb.herokuapp.com",
    },
    "onworks_gdrive_php": {
        "id":           "onworks_gdrive_php",
        "name":         "Google API PHP Client (OnWorks)",
        "description":  (
            "Google API PHP client library provided by OnWorks.net. "
            "Enables OAuth2, Drive, Gmail, Calendar, and other Google service "
            "integrations for PHP projects. Installed via the Google 'Add It Now' portal."
        ),
        "url":          "https://www.onworks.net/thirdparty/gdrive/google-api-php-client/core/download.php",
        "install_url":  (
            "https://apis.google.com/additnow/l"
            "?applicationid=796898949162&__ls=ogb"
            "&__lu=https%3A%2F%2Fwww.onworks.net%2Fthirdparty%2Fgdrive"
            "%2Fgoogle-api-php-client%2Fcore%2Fdownload.php"
        ),
        "type":         "sdk_download",
        "category":     "SDKs",
        "icon":         "📦",
        "capabilities": ["google_oauth2", "google_drive", "google_gmail",
                         "google_calendar", "php_integration"],
        "source":       "onworks.net / apis.google.com",
    },
}


# ── /api/resources ────────────────────────────────────────────────────────────

@app.get("/api/resources")
async def resources_list():
    """Return all registered external resources."""
    return JSONResponse({
        "resources": list(RESOURCE_REGISTRY.values()),
        "count": len(RESOURCE_REGISTRY),
    })


@app.get("/api/resources/{resource_id}")
async def resource_get(resource_id: str):
    """Return a single resource by ID."""
    r = RESOURCE_REGISTRY.get(resource_id)
    if not r:
        return JSONResponse(
            {"error": f"Resource '{resource_id}' not found.",
             "available": list(RESOURCE_REGISTRY.keys())},
            status_code=404,
        )
    return JSONResponse(r)


@app.post("/api/resources/{resource_id}/fetch")
async def resource_fetch(resource_id: str, body: dict = {}):
    """Proxy-fetch the resource URL and return status + headers."""
    import urllib.request as _ureq
    r = RESOURCE_REGISTRY.get(resource_id)
    if not r:
        return JSONResponse({"error": f"Resource '{resource_id}' not found."}, status_code=404)

    target = body.get("url", r.get("url", ""))
    try:
        req = _ureq.Request(target, headers={"User-Agent": "One2lvOS-Lumenis/1.0"})
        with _ureq.urlopen(req, timeout=10) as resp:
            return JSONResponse({
                "resource_id": resource_id,
                "url":         target,
                "status":      resp.status,
                "headers":     dict(resp.headers),
                "reachable":   True,
            })
    except Exception as e:
        return JSONResponse({
            "resource_id": resource_id,
            "url":         target,
            "reachable":   False,
            "error":       str(e),
        }, status_code=502)


# ── Per-resource action endpoints ─────────────────────────────────────────────

@app.get("/api/resources/linux_emulator/launch")
async def linux_emulator_launch():
    """Return launch URL and metadata for the in-browser Linux emulator."""
    r = RESOURCE_REGISTRY["linux_emulator"]
    return JSONResponse({
        "name":         r["name"],
        "launch_url":   r["url"],
        "description":  r["description"],
        "capabilities": r["capabilities"],
        "instruction":  "Open launch_url in a browser tab to start the Linux emulator.",
    })


@app.get("/api/resources/onworks_gdrive_php/info")
async def onworks_gdrive_php_info():
    """Return download + install URLs for the Google API PHP client."""
    r = RESOURCE_REGISTRY["onworks_gdrive_php"]
    return JSONResponse({
        "name":         r["name"],
        "download_url": r["url"],
        "install_url":  r["install_url"],
        "description":  r["description"],
        "capabilities": r["capabilities"],
        "instruction":  (
            "Use install_url to add via Google 'Add It Now', "
            "or download_url for direct PHP client archive."
        ),
    })


# ── TOOL_REGISTRY entries ─────────────────────────────────────────────────────

TOOL_REGISTRY.extend([
    {
        "id": "resource.list",
        "label": "List Resources",
        "method": "GET",
        "path": "/api/resources",
        "category": "Resources",
        "icon": "🗂️",
        "params": [],
        "description": "List all registered external resources (URLs, SDKs, web apps).",
    },
    {
        "id": "resource.get",
        "label": "Get Resource",
        "method": "GET",
        "path": "/api/resources/{id}",
        "category": "Resources",
        "icon": "🔗",
        "params": ["id"],
        "description": "Get metadata for a specific registered resource by ID.",
    },
    {
        "id": "resource.fetch",
        "label": "Fetch Resource",
        "method": "POST",
        "path": "/api/resources/{id}/fetch",
        "category": "Resources",
        "icon": "📡",
        "params": ["id", "url"],
        "description": "Proxy-check a resource URL and return reachability status.",
    },
    {
        "id": "resource.linux_emulator.launch",
        "label": "Launch Linux Emulator",
        "method": "GET",
        "path": "/api/resources/linux_emulator/launch",
        "category": "Resources",
        "icon": "🐧",
        "params": [],
        "description": "Get launch URL for the in-browser x86 Linux emulator with Google Drive support.",
    },
    {
        "id": "resource.onworks_gdrive_php.info",
        "label": "Google API PHP Client Info",
        "method": "GET",
        "path": "/api/resources/onworks_gdrive_php/info",
        "category": "Resources",
        "icon": "📦",
        "params": [],
        "description": "Get download and install URLs for the Google API PHP client from OnWorks.",
    },
])


# ─────────────────────────────────────────────────────────────────────────────
# ONWORKS BUILD CATALOG — 29 Linux/OS builds available on OnWorks.net
# Each launches at: https://www.onworks.net/runos/create-os.html?os={os_id}&home=init
# ─────────────────────────────────────────────────────────────────────────────

ONWORKS_BUILDS: list = [
    # ── Ubuntu-based ──────────────────────────────────────────────────────────
    {"id": "ubuntu22",     "name": "Ubuntu 22",          "category": "ubuntu",  "os_id": "ubuntu-22.04.3-desktop-amd64",            "icon": "fab fa-ubuntu"},
    {"id": "ubuntu19",     "name": "Ubuntu 19",          "category": "ubuntu",  "os_id": "ubuntu-19.10-desktop-amd64",              "icon": "fab fa-ubuntu"},
    {"id": "ubuntu16",     "name": "Ubuntu 16",          "category": "ubuntu",  "os_id": "ubuntu-16.04.6-desktop-i386",             "icon": "fab fa-ubuntu"},
    {"id": "elementary",   "name": "Elementary OS",      "category": "ubuntu",  "os_id": "elementaryos-5.0-stable",                 "icon": "fas fa-circle"},
    {"id": "kodi",         "name": "Kodi Media Center",  "category": "ubuntu",  "os_id": "kodiubuntu-16.04.6-desktop-i386",         "icon": "fas fa-play-circle"},
    {"id": "uberstudent",  "name": "UberStudent",        "category": "ubuntu",  "os_id": "uberstudent-4.3-xfce-i386",               "icon": "fas fa-graduation-cap"},
    {"id": "mageia",       "name": "Mageia",             "category": "ubuntu",  "os_id": "Mageia-6-i586-DVD",                       "icon": "fas fa-star"},
    {"id": "wine",         "name": "Wine (Windows)",     "category": "ubuntu",  "os_id": "winegui_2_ubuntu-22-amd64",               "icon": "fas fa-wine-glass"},
    # ── Debian-based ──────────────────────────────────────────────────────────
    {"id": "debian",       "name": "Debian",             "category": "debian",  "os_id": "debian-9.8.0-i386-DVD-1",                 "icon": "fas fa-compact-disc"},
    {"id": "mint",         "name": "Linux Mint",         "category": "debian",  "os_id": "linuxmint-19.1-cinnamon-32bit",           "icon": "fas fa-leaf"},
    {"id": "kali",         "name": "Kali Linux",         "category": "debian",  "os_id": "kali-linux-2019.1a-i386",                 "icon": "fas fa-dragon"},
    {"id": "clearos",      "name": "ClearOS",            "category": "debian",  "os_id": "ClearOS-DVD-x86_64",                      "icon": "fas fa-shield-alt"},
    {"id": "zorin",        "name": "Zorin OS",           "category": "debian",  "os_id": "zorin-os-i386",                           "icon": "fas fa-layer-group"},
    {"id": "chaletos",     "name": "ChaletOS",           "category": "debian",  "os_id": "chaletos-i686",                           "icon": "fas fa-home"},
    {"id": "mxlinux",      "name": "MX Linux",           "category": "debian",  "os_id": "MX-18.2_386",                             "icon": "fas fa-times-circle"},
    # ── RPM-based ─────────────────────────────────────────────────────────────
    {"id": "fedora38",     "name": "Fedora 38",          "category": "rpm",     "os_id": "Fedora-Workstation-Live-x86_64-38-1.6",   "icon": "fab fa-fedora"},
    {"id": "fedora29",     "name": "Fedora 29",          "category": "rpm",     "os_id": "Fedora-Workstation-Live-x86_64-29-1.2",   "icon": "fab fa-fedora"},
    {"id": "centos",       "name": "CentOS 7",           "category": "rpm",     "os_id": "CentOS-7-x86_64-DVD-1810_WorkStation",    "icon": "fas fa-server"},
    {"id": "oracle",       "name": "Oracle Linux",       "category": "rpm",     "os_id": "OracleLinux-R7-U6-Server-x86_64-dvd",    "icon": "fas fa-database"},
    {"id": "opensuse",     "name": "OpenSUSE",           "category": "rpm",     "os_id": "openSUSE-Leap-15.0-DVD-x86_64",           "icon": "fas fa-cog"},
    {"id": "opensuseedu",  "name": "OpenSUSE Edu",       "category": "rpm",     "os_id": "openSUSE-Edu",                            "icon": "fas fa-book"},
    {"id": "mandriva",     "name": "Mandriva",           "category": "rpm",     "os_id": "openmandriva-i386",                       "icon": "fas fa-star-of-life"},
    {"id": "rhel",         "name": "RHEL",               "category": "rpm",     "os_id": "rhel-server-7.5-x86_64-dvd",             "icon": "fas fa-hat-wizard"},
    # ── Special ───────────────────────────────────────────────────────────────
    {"id": "parrot",       "name": "Parrot Security",    "category": "special", "os_id": "Parrot-security-4.5.1_amd64",             "icon": "fas fa-crow"},
    {"id": "manjaro",      "name": "Manjaro",            "category": "special", "os_id": "manjaro-xfce-17.1.7-stable-x86_64",       "icon": "fas fa-mountain"},
    {"id": "pearos",       "name": "Pear OS",            "category": "special", "os_id": "pearos8-64",                              "icon": "fas fa-apple-alt"},
    {"id": "pearlos",      "name": "Pearl OS",           "category": "special", "os_id": "PearlDesktop-7.1_amd64",                  "icon": "fas fa-gem"},
    {"id": "reactos",      "name": "ReactOS",            "category": "special", "os_id": "ReactOS-0.4.11",                          "icon": "fas fa-recycle"},
    {"id": "windows10",    "name": "Windows 10 (theme)", "category": "special", "os_id": "win10_emulator",                          "icon": "fab fa-windows"},
]

_ONWORKS_BASE = "https://www.onworks.net/runos/create-os.html?os={os_id}&home=init"
for _ob in ONWORKS_BUILDS:
    _ob["launch_url"] = _ONWORKS_BASE.format(os_id=_ob["os_id"])


# ── OnWorks API endpoints ─────────────────────────────────────────────────────

@app.get("/api/resources/onworks/builds")
async def onworks_builds_list(category: str = None):
    """Return all OnWorks builds, optionally filtered by category."""
    builds = ONWORKS_BUILDS if not category else [b for b in ONWORKS_BUILDS if b["category"] == category]
    cats = sorted(set(b["category"] for b in ONWORKS_BUILDS))
    return JSONResponse({"builds": builds, "count": len(builds), "categories": cats})


@app.get("/api/resources/onworks/builds/{build_id}")
async def onworks_build_get(build_id: str):
    """Return a single OnWorks build by ID."""
    b = next((b for b in ONWORKS_BUILDS if b["id"] == build_id), None)
    if not b:
        return JSONResponse(
            {"error": f"Build '{build_id}' not found.",
             "available": [b["id"] for b in ONWORKS_BUILDS]},
            status_code=404,
        )
    return JSONResponse(b)


@app.post("/api/resources/onworks/select")
async def onworks_build_select(body: dict):
    """Persist the selected OnWorks build as a compass.db fact."""
    build_id = body.get("build_id", "").strip()
    b = next((b for b in ONWORKS_BUILDS if b["id"] == build_id), None)
    if not b:
        return JSONResponse({"error": f"Unknown build '{build_id}'"}, status_code=400)
    compass.store_fact(
        key="onworks.selected_build",
        value=json.dumps({
            "build_id":   build_id,
            "name":       b["name"],
            "category":   b["category"],
            "os_id":      b["os_id"],
            "launch_url": b["launch_url"],
            "selected_at": time.time(),
        }),
    )
    return JSONResponse({
        "selected":   build_id,
        "name":       b["name"],
        "launch_url": b["launch_url"],
        "persisted":  True,
    })


@app.get("/api/resources/onworks/selected")
async def onworks_build_selected():
    """Return the currently selected OnWorks build (defaults to Ubuntu 22)."""
    facts = compass.recall_facts("onworks.selected_build")
    if facts:
        try:
            return JSONResponse({"build": json.loads(facts[0]["value"]), "default": False})
        except Exception:
            pass
    default = next(b for b in ONWORKS_BUILDS if b["id"] == "ubuntu22")
    return JSONResponse({"build": default, "default": True})


# ── TOOL_REGISTRY entries ─────────────────────────────────────────────────────

TOOL_REGISTRY.extend([
    {
        "id":          "resource.onworks.builds",
        "label":       "OnWorks Build Catalog",
        "method":      "GET",
        "path":        "/api/resources/onworks/builds",
        "category":    "Resources",
        "icon":        "🐧",
        "params":      ["category"],
        "description": "List all 29 OnWorks Linux/OS builds. Filter by category: ubuntu|debian|rpm|special.",
    },
    {
        "id":          "resource.onworks.select",
        "label":       "Select OnWorks Build",
        "method":      "POST",
        "path":        "/api/resources/onworks/select",
        "category":    "Resources",
        "icon":        "✅",
        "params":      ["build_id"],
        "description": "Set the active OnWorks build and persist it to compass.db memory.",
    },
    {
        "id":          "resource.onworks.selected",
        "label":       "Active OnWorks Build",
        "method":      "GET",
        "path":        "/api/resources/onworks/selected",
        "category":    "Resources",
        "icon":        "🖥️",
        "params":      [],
        "description": "Get the currently selected OnWorks build (from compass.db, defaults to Ubuntu 22).",
    },
    {
        "id":          "cql.query",
        "label":       "CQL Query",
        "method":      "POST",
        "path":        "/api/tools/cql/query",
        "category":    "Database",
        "icon":        "🗄️",
        "params":      ["keyspace", "cql"],
        "description": "Execute a CQL statement against Astra DB via the secure connect bundle.",
    },
    {
        "id":          "cql.batch",
        "label":       "CQL Batch Write",
        "method":      "POST",
        "path":        "/api/tools/cql/batch",
        "category":    "Database",
        "icon":        "📦",
        "params":      ["keyspace", "statements"],
        "description": "Execute a batch of CQL INSERT/UPDATE statements atomically.",
    },
    {
        "id":          "build_spec.create",
        "label":       "Create Build Spec",
        "method":      "POST",
        "path":        "/api/tools/build_spec/create",
        "category":    "Build",
        "icon":        "🔨",
        "params":      ["name", "os_id", "config"],
        "description": "Store a new build specification in Astra DB (build_specs table).",
    },
    {
        "id":          "build_spec.list",
        "label":       "List Build Specs",
        "method":      "GET",
        "path":        "/api/tools/build_spec/list",
        "category":    "Build",
        "icon":        "📋",
        "params":      [],
        "description": "List all stored build specifications from Astra DB.",
    },
    {
        "id":          "build_spec.get",
        "label":       "Get Build Spec",
        "method":      "GET",
        "path":        "/api/tools/build_spec/{spec_id}",
        "category":    "Build",
        "icon":        "🔍",
        "params":      ["spec_id"],
        "description": "Retrieve a specific build specification by ID.",
    },
    {
        "id":          "nvidia.infer",
        "label":       "NVIDIA Inference",
        "method":      "POST",
        "path":        "/api/tools/nvidia/infer",
        "category":    "AI",
        "icon":        "🤖",
        "params":      ["prompt", "model"],
        "description": "Send a prompt to a NVIDIA NIM model and return the response.",
    },
])

# ── CQL / CASSANDRA TOOLS ─────────────────────────────────────────────────────

def _cql_session(keyspace: str = "default_keyspace"):
    from cassandra.cluster import Cluster
    from cassandra.auth import PlainTextAuthProvider
    _bundle = str(Path(__file__).parent / "secure-connect-one2lvos.zip")
    _token  = os.environ.get("ASTRA_DB_APPLICATION_TOKEN", "")
    cluster = Cluster(
        cloud={"secure_connect_bundle": _bundle},
        auth_provider=PlainTextAuthProvider("token", _token),
    )
    session = cluster.connect(keyspace)
    return cluster, session


@app.post("/api/tools/cql/query")
async def cql_query(body: dict):
    keyspace = body.get("keyspace", "default_keyspace")
    cql_stmt = body.get("cql", "")
    if not cql_stmt:
        return JSONResponse({"error": "cql field required"}, status_code=400)
    try:
        cluster, session = _cql_session(keyspace)
        rows   = session.execute(cql_stmt)
        result = [dict(r._asdict()) for r in rows] if rows else []
        cluster.shutdown()
        return JSONResponse({"rows": result, "count": len(result), "keyspace": keyspace})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/tools/cql/batch")
async def cql_batch(body: dict):
    from cassandra.query import BatchStatement
    keyspace   = body.get("keyspace", "default_keyspace")
    statements = body.get("statements", [])
    if not statements:
        return JSONResponse({"error": "statements list required"}, status_code=400)
    try:
        cluster, session = _cql_session(keyspace)
        batch = BatchStatement()
        for stmt in statements:
            batch.add(stmt)
        session.execute(batch)
        cluster.shutdown()
        return JSONResponse({"executed": len(statements), "keyspace": keyspace})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── BUILD SPEC TOOLS ──────────────────────────────────────────────────────────

def _ensure_build_specs_table():
    try:
        cluster, session = _cql_session()
        session.execute("""
            CREATE TABLE IF NOT EXISTS build_specs (
                id        TEXT PRIMARY KEY,
                name      TEXT,
                os_id     TEXT,
                config    TEXT,
                created   TIMESTAMP,
                updated   TIMESTAMP
            )
        """)
        cluster.shutdown()
    except Exception:
        pass

_ensure_build_specs_table()


@app.post("/api/tools/build_spec/create")
async def build_spec_create(body: dict):
    import uuid as _uuid
    from datetime import timezone
    name   = body.get("name", "")
    os_id  = body.get("os_id", "")
    config = body.get("config", {})
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    spec_id = str(_uuid.uuid4())
    now     = datetime.now(timezone.utc)
    try:
        cluster, session = _cql_session()
        prepared = session.prepare(
            "INSERT INTO build_specs (id, name, os_id, config, created, updated) VALUES (?, ?, ?, ?, ?, ?)"
        )
        session.execute(prepared, (spec_id, name, os_id, json.dumps(config), now, now))
        cluster.shutdown()
        return JSONResponse({"id": spec_id, "name": name, "os_id": os_id, "created": now.isoformat()})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/tools/build_spec/list")
async def build_spec_list():
    try:
        cluster, session = _cql_session()
        rows  = session.execute("SELECT id, name, os_id, config, created, updated FROM build_specs")
        specs = []
        for r in rows:
            specs.append({
                "id":      r.id,
                "name":    r.name,
                "os_id":   r.os_id,
                "config":  json.loads(r.config) if r.config else {},
                "created": r.created.isoformat() if r.created else None,
                "updated": r.updated.isoformat() if r.updated else None,
            })
        cluster.shutdown()
        return JSONResponse({"specs": specs, "count": len(specs)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/tools/build_spec/{spec_id}")
async def build_spec_get(spec_id: str):
    try:
        cluster, session = _cql_session()
        prepared = session.prepare("SELECT * FROM build_specs WHERE id = ?")
        row      = session.execute(prepared, (spec_id,)).one()
        cluster.shutdown()
        if not row:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse({
            "id":      row.id,
            "name":    row.name,
            "os_id":   row.os_id,
            "config":  json.loads(row.config) if row.config else {},
            "created": row.created.isoformat() if row.created else None,
            "updated": row.updated.isoformat() if row.updated else None,
        })
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── NVIDIA INFERENCE TOOL ─────────────────────────────────────────────────────

@app.post("/api/tools/nvidia/infer")
async def nvidia_infer(body: dict):
    import httpx
    prompt  = body.get("prompt", "")
    if not prompt:
        return JSONResponse({"error": "prompt required"}, status_code=400)
    try:
        from lumenis_reactor_core.reactor import _llm_stream, _resolve_backend
        parts = []
        async for chunk in _llm_stream("", [{"role": "user", "content": prompt}], 1024, 0.7):
            parts.append(chunk)
        reply = "".join(parts)
        backend = _resolve_backend()
        return JSONResponse({"reply": reply, "model": backend["model"], "provider": backend["provider"]})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
"""
Revert to Working State Endpoints
==================================
Add these endpoints to lumenis-main.py for revert functionality
"""

# Add after the existing /api/state endpoints

@app.post("/api/snapshot/working")
async def save_working_snapshot(payload: dict):
    """
    Save current state as a "working" snapshot.
    Auto-called every 10 minutes from frontend.
    """
    import time
    auto = payload.get("auto", False)

    snapshot_id = f"working_{int(time.time())}"
    state = {
        "reactor": reactor.get_status(),
        "compass": compass.get_stats(),
        "env": {
            "NVIDIA_API_KEY": "set" if os.environ.get("NVIDIA_API_KEY") else "not set",
            "LLM_MODEL": os.environ.get("LLM_MODEL", ""),
            "ASTRA_DB_API_ENDPOINT": os.environ.get("ASTRA_DB_API_ENDPOINT", "")[:50] + "...",
        },
        "timestamp": time.time(),
        "auto": auto
    }

    try:
        # Save to compass.db
        conn = compass._conn()
        conn.execute(
            "INSERT INTO working_snapshots (id, state_json, created_at, is_auto) VALUES (?,?,?,?)",
            (snapshot_id, json.dumps(state), time.time(), 1 if auto else 0)
        )

        # Keep only last 10 working snapshots
        rows = conn.execute(
            "SELECT id FROM working_snapshots ORDER BY created_at DESC LIMIT -1 OFFSET 10"
        ).fetchall()
        if rows:
            conn.executemany("DELETE FROM working_snapshots WHERE id=?", rows)

        conn.commit()
        conn.close()

        return JSONResponse({
            "ok": True,
            "snapshot_id": snapshot_id,
            "timestamp": state["timestamp"],
            "auto": auto
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/revert/working")
async def revert_to_working(request: Request):
    """Old endpoint: it used to log a "Reverted" fact without reverting anything. It now only points to the
    real, safe revert (POST /api/tools/system/revert, or /revert in lumenis-chat) and changes nothing."""
    return JSONResponse({"ok": False, "reverted": False,
                         "error": "this endpoint never reverted anything; use POST /api/tools/system/revert "
                                  "(preview, then confirm) or type /revert in lumenis-chat"}, status_code=410)


@app.get("/api/working/snapshots")
async def list_working_snapshots():
    """List all working snapshots."""
    try:
        conn = compass._conn()
        rows = conn.execute(
            "SELECT id, created_at, is_auto FROM working_snapshots "
            "ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
        conn.close()

        snapshots = [
            {
                "id": row[0],
                "timestamp": row[1],
                "auto": bool(row[2]),
                "date": datetime.fromtimestamp(row[1]).isoformat()
            }
            for row in rows
        ]

        return JSONResponse({
            "ok": True,
            "snapshots": snapshots,
            "count": len(snapshots)
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# Also add this table creation to the compass.db init:
# CREATE TABLE IF NOT EXISTS working_snapshots (
#     id TEXT PRIMARY KEY,
#     state_json TEXT NOT NULL,
#     created_at REAL NOT NULL,
#     is_auto INTEGER DEFAULT 0
# );
