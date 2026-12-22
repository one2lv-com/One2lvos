"""Tests for the in-desktop browser (web_browser.py). The session tests drive a real headless Chromium and need
network access to example.com; run offline with WB_OFFLINE=1 to skip them."""
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from lumenis_reactor_core import web_browser as wb  # noqa: E402

results = []


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info and not cond else ""))


# address bar rules
N = wb.normalize_url
check("words -> Google search", N("one2lv os") == "https://www.google.com/search?q=one2lv+os", N("one2lv os"))
check("single word -> search", N("brawlhalla").startswith("https://www.google.com/search?q=brawlhalla"))
check("bare domain -> https", N("github.com/one2lv-com") == "https://github.com/one2lv-com")
check("localhost -> http", N("localhost:8000/desktop") == "http://localhost:8000/desktop", N("localhost:8000/desktop"))
check("private ip -> http", N("192.168.1.5:8080") == "http://192.168.1.5:8080", N("192.168.1.5:8080"))
check("https kept", N("https://example.com/x?y=1") == "https://example.com/x?y=1")
check("empty -> home", N("") == wb.HOME_URL)
for bad in ("file:///etc/passwd", "javascript:alert(1)", "chrome://settings", "data:text/html,hi"):
    try:
        N(bad)
        check(f"blocked {bad.split(':')[0]}:", False)
    except ValueError:
        check(f"blocked {bad.split(':')[0]}:", True)

# owner guard: tunnel traffic without Cloudflare Access sign-in is refused before anything starts
app = FastAPI()
app.include_router(wb.router)
c = TestClient(app)
r = c.post("/api/browser/session", json={}, headers={"cf-connecting-ip": "1.2.3.4"})
check("tunnel without Access -> 403", r.status_code == 403, r.status_code)
r = c.get("/api/browser/status")
check("status from this machine", r.status_code == 200 and r.json()["sessions"] == 0, r.text)
r = c.post("/api/browser/nosuch/click", json={"x": 1, "y": 1})
check("unknown window -> 404", r.status_code == 404, r.status_code)


async def live():
    hub = wb.BrowserHub()
    try:
        st = await hub.create("example.com", 900, 600)
        sid = st["sid"]
        check("session opens page", st["url"].startswith("https://example.com") and "Example" in st["title"], st)
        check("viewport size", st["width"] == 900 and st["height"] == 600, st)
        img = await hub.frame(sid)
        check("frame is a JPEG", img[:3] == b"\xff\xd8\xff" and len(img) > 2000, len(img))
        t = await hub.text(sid)
        check("page text", "documentation examples" in t["text"], t["text"][:80])
        s = hub.get(sid)
        await s.page.locator("a").first.scroll_into_view_if_needed()
        box = await s.page.locator("a").first.bounding_box()
        st = await hub.click(sid, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await asyncio.sleep(2)
        st = await hub.state(sid)
        check("click follows link", "iana.org" in st["url"], st["url"])
        st = await hub.history(sid, "back")
        check("back", st["url"].startswith("https://example.com"), st["url"])
        st = await hub.navigate(sid, "https://example.org")
        check("navigate", "example.org" in st["url"], st)
        await hub.scroll(sid, 0, 300)
        st = await hub.resize(sid, 700, 500)
        check("resize", st["width"] == 700 and st["height"] == 500, st)
        st = await hub.navigate(sid, "https://nonexistent.invalid/")
        check("bad host -> error, window survives", st.get("error"), st)
        await hub.close(sid)
        try:
            hub.get(sid)
            check("closed window gone", False)
        except KeyError:
            check("closed window gone", True)
    finally:
        await hub.shutdown()
    r = await asyncio.to_thread(wb.read_page, "https://example.com", 2000)
    check("read_page", r["status"] == 200 and r["title"] == "Example Domain" and "documentation" in r["text"] and r["links"], r)


if os.environ.get("WB_OFFLINE") != "1":
    asyncio.run(live())

failed = [n for n, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
