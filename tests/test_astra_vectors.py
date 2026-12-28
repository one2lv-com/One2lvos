#!/usr/bin/env python3
"""Dream material stays out of factual Astra recall (lumenis_reactor_core/astra_vectors.py). Offline: Astra and
NVIDIA are replaced by stubs, so no network, keys or database are touched."""
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lumenis_reactor_core import astra_vectors as av  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


LEGACY_DOCS = [
    {"_id": "a", "key": "pending.priority2_security", "value": "audit terminal security"},
    {"_id": "b", "key": "unverified.dream55", "value": "dream terminal security", "type": "dream_insight"},
    {"_id": "c", "key": "x", "value": "terminal security from a dream", "record_class": "dream_derived"},
    {"_id": "d", "key": "y", "value": "unrelated text"},
]
SEEN = {}


async def fake_astra(collection, body, timeout=20):
    SEEN.setdefault(collection, []).append(body)
    if collection == av._cfg()["legacy"]:
        return {"ok": True, "data": {"data": {"documents": LEGACY_DOCS}}}
    return {"ok": True, "data": {"data": {"documents": [
        {"_id": "v1", "type": "fact", "text": "terminal security audit", "$similarity": 0.9}]}}}


async def fake_vector_for(text, input_type):
    return {"ok": True, "vector": [0.0] * 4, "model": "stub", "dim": 4}


av._astra = fake_astra
av._vector_for = fake_vector_for

leg = asyncio.run(av.search_legacy("terminal security", limit=10))
ids = [r["id"] for r in leg["results"]]
check("legacy search ok", leg["ok"], str(leg.get("error", "")))
check("legacy keeps factual match", ids == ["a"], str(ids))
check("legacy drops dream type", "b" not in ids)
check("legacy drops dream_derived record_class", "c" not in ids)

vec = asyncio.run(av.search_vectors("terminal security", limit=3))
flt = SEEN[av._cfg()["collection"]][-1]["find"]["filter"]
check("vector search ok", vec["ok"] and [r["id"] for r in vec["results"]] == ["v1"])
check("vector filter excludes dream types", set(flt["type"]["$nin"]) == av._DREAM_TYPES, str(flt))
check("vector filter excludes dream record_class",
      set(flt["record_class"]["$nin"]) == {"dream", "dream_derived"}, str(flt))

st = asyncio.run(av.store("dream.x", "some dream", kind="fact"))
check("store refuses dream keys", not st["ok"])

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\n{passed}/{len(RESULTS)} passed")
sys.exit(0 if passed == len(RESULTS) else 1)
