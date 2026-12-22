"""In-desktop web browser: a real headless Chromium on the reactor host, streamed to a desktop window.

Sites such as Google refuse to load inside an <iframe> (X-Frame-Options / CSP frame-ancestors), so the
desktop does not frame them. Instead the reactor drives Chromium through Playwright and the window shows
JPEG frames of the page, sending clicks, typing, keys and scrolling back. Each window has its own browser
context (cookies stay per window), new tabs/popups open in the same window, idle windows close after
IDLE_CLOSE seconds and the Chromium process itself exits when no window is left.

Routes (owner only: this machine, or the tunnel with Cloudflare Access sign-in), prefix /api/browser:
  POST /session                 {url?}            new window, opens url (default: Google)
  GET  /{sid}/frame.jpg                           current screenshot
  GET  /{sid}/state                               url, title, loading, history flags
  POST /{sid}/navigate          {url}             URL, or words to search on Google
  POST /{sid}/back | /forward | /reload | /home
  POST /{sid}/click             {x, y, button?, double?}   viewport pixels
  POST /{sid}/type              {text}
  POST /{sid}/key               {key}             Playwright key name (Enter, Backspace, ArrowDown, ...)
  POST /{sid}/scroll            {dx?, dy}
  POST /{sid}/resize            {width, height}
  GET  /{sid}/text                                page text (for Lumenis or copy)
  DELETE /{sid}
  GET  /read?url=               one-off page read (the tool engine's local.browser_read)
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import time
import uuid
from typing import Any, Dict, Optional
from urllib.parse import quote_plus, urlparse

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response

HOME_URL = os.getenv("ONE2LV_BROWSER_HOME", "https://www.google.com/")
SEARCH_URL = "https://www.google.com/search?q="
MAX_SESSIONS = int(os.getenv("ONE2LV_BROWSER_MAX", "3"))
IDLE_CLOSE = int(os.getenv("ONE2LV_BROWSER_IDLE", "600"))
NAV_TIMEOUT_MS = 25000
VIEW_W, VIEW_H = 1100, 700
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/124.0 Safari/537.36 One2lvOS-Desktop")
_BLOCKED_SCHEMES = {"file", "chrome", "chrome-extension", "javascript", "data", "view-source", "about", "devtools"}


def normalize_url(text: str) -> str:
    """Address-bar text -> URL. Words (or anything without a dot) become a Google search."""
    t = (text or "").strip()
    if not t:
        return HOME_URL
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", t) and not re.match(r"^[^/\s]+:\d+(/|$)", t):
        scheme = t.split(":", 1)[0].lower()
        if scheme in ("http", "https"):
            return t
        if scheme in _BLOCKED_SCHEMES:
            raise ValueError(f"{scheme}: links are not opened by the desktop browser")
        return SEARCH_URL + quote_plus(t)
    if " " in t or ("." not in t and not t.startswith("localhost")):
        return SEARCH_URL + quote_plus(t)
    host = t.split("/", 1)[0].split(":", 1)[0]
    local = host == "localhost"
    try:
        local = local or ipaddress.ip_address(host).is_private or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    return ("http://" if local else "https://") + t


def check_url(url: str) -> str:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ValueError("only http(s) addresses open in the desktop browser")
    return url


class _Session:
    def __init__(self, sid: str, context, page):
        self.sid, self.context, self.page = sid, context, page
        self.last = time.time()
        self.lock = asyncio.Lock()


class BrowserHub:
    def __init__(self):
        self._pw = None
        self._browser = None
        self._sessions: Dict[str, _Session] = {}
        self._start_lock = asyncio.Lock()
        self._sweeper: Optional[asyncio.Task] = None

    async def _ensure(self):
        async with self._start_lock:
            if self._browser and self._browser.is_connected():
                return self._browser
            from playwright.async_api import async_playwright
            if self._pw is None:
                self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(
                headless=True, args=["--disable-dev-shm-usage", "--no-first-run", "--disable-gpu"])
            if self._sweeper is None or self._sweeper.done():
                self._sweeper = asyncio.create_task(self._sweep_loop())
            return self._browser

    async def _sweep_loop(self):
        while True:
            await asyncio.sleep(30)
            await self.sweep()
            if not self._sessions:
                await self.shutdown()
                return

    async def sweep(self):
        now = time.time()
        for sid in [s for s, v in self._sessions.items() if now - v.last > IDLE_CLOSE]:
            await self.close(sid)

    async def shutdown(self):
        for sid in list(self._sessions):
            await self.close(sid)
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        self._browser = self._pw = None

    def status(self) -> Dict[str, Any]:
        return {"running": bool(self._browser and self._browser.is_connected()), "sessions": len(self._sessions),
                "max_sessions": MAX_SESSIONS, "idle_close_s": IDLE_CLOSE, "home": HOME_URL}

    async def create(self, url: Optional[str] = None, width: int = VIEW_W, height: int = VIEW_H) -> Dict[str, Any]:
        await self.sweep()
        if len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda s: s.last)
            await self.close(oldest.sid)
        browser = await self._ensure()
        ctx = await browser.new_context(viewport={"width": _clamp(width, 320, 1920), "height": _clamp(height, 240, 1200)},
                                        user_agent=USER_AGENT, locale="en-US")
        page = await ctx.new_page()
        sid = uuid.uuid4().hex[:12]
        sess = _Session(sid, ctx, page)
        self._sessions[sid] = sess

        async def _on_popup(new_page):   # target=_blank / window.open: keep it in this window
            try:
                await new_page.wait_for_load_state("commit", timeout=8000)
                target = new_page.url
                await new_page.close()
                if target and target != "about:blank":
                    await sess.page.goto(target, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception:
                pass
        ctx.on("page", lambda p: asyncio.ensure_future(_on_popup(p)))
        st = await self.navigate(sid, url or HOME_URL)
        return st

    def get(self, sid: str) -> _Session:
        s = self._sessions.get(sid)
        if not s:
            raise KeyError("browser window closed (idle) or unknown; open a new one")
        s.last = time.time()
        return s

    async def close(self, sid: str):
        s = self._sessions.pop(sid, None)
        if s:
            try:
                await s.context.close()
            except Exception:
                pass

    async def state(self, sid: str, error: Optional[str] = None) -> Dict[str, Any]:
        s = self.get(sid)
        try:
            title = await s.page.title()
        except Exception:
            title = ""
        vp = s.page.viewport_size or {}
        out = {"sid": sid, "url": s.page.url, "title": title, "width": vp.get("width"), "height": vp.get("height")}
        if error:
            out["error"] = error
        return out

    async def navigate(self, sid: str, text: str) -> Dict[str, Any]:
        s = self.get(sid)
        url = check_url(normalize_url(text))
        err = None
        async with s.lock:
            try:
                await s.page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as e:
                err = _short(e)
        return await self.state(sid, err)

    async def history(self, sid: str, action: str) -> Dict[str, Any]:
        s = self.get(sid)
        err = None
        async with s.lock:
            try:
                if action == "back":
                    await s.page.go_back(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                elif action == "forward":
                    await s.page.go_forward(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                elif action == "reload":
                    await s.page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                elif action == "home":
                    await s.page.goto(HOME_URL, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as e:
                err = _short(e)
        return await self.state(sid, err)

    async def click(self, sid: str, x: float, y: float, button: str = "left", double: bool = False):
        s = self.get(sid)
        async with s.lock:
            await s.page.mouse.click(float(x), float(y), button=button if button in ("left", "right", "middle") else "left",
                                     click_count=2 if double else 1)
            try:
                await s.page.wait_for_load_state("domcontentloaded", timeout=4000)
            except Exception:
                pass
        return await self.state(sid)

    async def type(self, sid: str, text: str):
        s = self.get(sid)
        async with s.lock:
            await s.page.keyboard.type(str(text)[:2000])
        return await self.state(sid)

    async def key(self, sid: str, key: str):
        s = self.get(sid)
        if not re.match(r"^[A-Za-z0-9+]{1,30}$", key or ""):
            raise ValueError("bad key name")
        async with s.lock:
            await s.page.keyboard.press(key)
            if key == "Enter":
                try:
                    await s.page.wait_for_load_state("domcontentloaded", timeout=4000)
                except Exception:
                    pass
        return await self.state(sid)

    async def scroll(self, sid: str, dx: float, dy: float):
        s = self.get(sid)
        async with s.lock:
            await s.page.mouse.wheel(float(dx), float(dy))
        return await self.state(sid)

    async def resize(self, sid: str, w: int, h: int):
        s = self.get(sid)
        await s.page.set_viewport_size({"width": _clamp(w, 320, 1920), "height": _clamp(h, 240, 1200)})
        return await self.state(sid)

    async def frame(self, sid: str, quality: int = 60) -> bytes:
        s = self.get(sid)
        return await s.page.screenshot(type="jpeg", quality=_clamp(quality, 20, 90), timeout=10000)

    async def text(self, sid: str, max_chars: int = 20000) -> Dict[str, Any]:
        s = self.get(sid)
        body = await s.page.inner_text("body", timeout=10000)
        return {"url": s.page.url, "title": await s.page.title(), "text": body[:max_chars],
                "truncated": len(body) > max_chars}


def _clamp(v, lo, hi):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return lo


def _short(e: Exception) -> str:
    return str(e).splitlines()[0][:300]


def read_page(url: str, max_chars: int = 8000) -> Dict[str, Any]:
    """One-off read with its own Chromium (sync API, run from a worker thread by the tool engine)."""
    from playwright.sync_api import sync_playwright
    target = check_url(normalize_url(url))
    max_chars = _clamp(max_chars, 500, 50000)
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage", "--disable-gpu"])
        try:
            pg = b.new_page(user_agent=USER_AGENT)
            resp = pg.goto(target, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            try:
                pg.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            body = pg.inner_text("body", timeout=10000)
            links = pg.eval_on_selector_all(
                "a[href]", "els => els.slice(0, 40).map(a => [a.innerText.trim().slice(0, 80), a.href])")
            return {"url": pg.url, "status": resp.status if resp else None, "title": pg.title(),
                    "text": body[:max_chars], "truncated": len(body) > max_chars,
                    "links": [{"text": t, "href": h} for t, h in links if h.startswith("http")][:30]}
        finally:
            b.close()


# ── Routes ──────────────────────────────────────────────────────────────────────────────────────────────────────

hub = BrowserHub()
router = APIRouter(prefix="/api/browser", tags=["desktop-browser"])


def _owner(request: Request):
    h = request.headers
    if h.get("cf-connecting-ip") and not (h.get("cf-access-jwt-assertion") or h.get("cf-access-authenticated-user-email")):
        raise HTTPException(403, "owner sign-in (Cloudflare Access) required")


async def _json(request: Request) -> Dict[str, Any]:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


async def _run(coro):
    try:
        return JSONResponse(await coro)
    except KeyError as e:
        return JSONResponse({"error": e.args[0] if e.args else "unknown window"}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"error": _short(e)}, status_code=500)


@router.get("/status")
async def r_status(request: Request):
    _owner(request)
    return JSONResponse(hub.status())


@router.post("/session")
async def r_session(request: Request):
    _owner(request)
    b = await _json(request)
    return await _run(hub.create(b.get("url"), b.get("width") or VIEW_W, b.get("height") or VIEW_H))


@router.get("/read")
async def r_read(url: str, request: Request, max_chars: int = 8000):
    _owner(request)
    return await _run(asyncio.to_thread(read_page, url, max_chars))


@router.get("/{sid}/state")
async def r_state(sid: str, request: Request):
    _owner(request)
    return await _run(hub.state(sid))


@router.get("/{sid}/frame.jpg")
async def r_frame(sid: str, request: Request, q: int = 60):
    _owner(request)
    try:
        data = await hub.frame(sid, q)
    except KeyError as e:
        return JSONResponse({"error": e.args[0]}, status_code=404)
    except Exception as e:
        return JSONResponse({"error": _short(e)}, status_code=500)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/{sid}/text")
async def r_text(sid: str, request: Request):
    _owner(request)
    return await _run(hub.text(sid))


@router.post("/{sid}/navigate")
async def r_nav(sid: str, request: Request):
    _owner(request)
    return await _run(hub.navigate(sid, (await _json(request)).get("url", "")))


@router.post("/{sid}/{action}")
async def r_action(sid: str, action: str, request: Request):
    _owner(request)
    b = await _json(request)
    if action in ("back", "forward", "reload", "home"):
        return await _run(hub.history(sid, action))
    if action == "click":
        return await _run(hub.click(sid, b.get("x", 0), b.get("y", 0), b.get("button", "left"), bool(b.get("double"))))
    if action == "type":
        return await _run(hub.type(sid, b.get("text", "")))
    if action == "key":
        return await _run(hub.key(sid, b.get("key", "")))
    if action == "scroll":
        return await _run(hub.scroll(sid, b.get("dx", 0), b.get("dy", 0)))
    if action == "resize":
        return await _run(hub.resize(sid, b.get("width", VIEW_W), b.get("height", VIEW_H)))
    return JSONResponse({"error": f"unknown action {action!r}"}, status_code=404)


@router.delete("/{sid}")
async def r_close(sid: str, request: Request):
    _owner(request)
    await hub.close(sid)
    return JSONResponse({"ok": True, "closed": sid})
