"""`brain_backend` shadow read (src/brain/mopple_shadow.py).

Mopple is never reached: `mopple_shadow.mopple_call` is replaced by a fake with
the same contract as `hoard_link._famsvc.call_tool`.
"""

import asyncio
import os
import json
import threading
import time
from hashlib import sha256

import pytest

from src import settings as app_settings
from src.brain import db as brain_db
from src.brain import mopple_shadow as ms

OWNER = "ada"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    brain_db.use_dir(str(tmp_path / "brain"))
    state = {"backend": "local"}
    real = app_settings.load_settings

    def fake_load():
        return {**real(), "brain_backend": state["backend"]}

    monkeypatch.setattr(app_settings, "load_settings", fake_load)
    monkeypatch.setattr(ms, "_worker", None)
    ms._counters.update(queued=0, dropped=0)
    ms._index.clear()
    monkeypatch.setattr(ms, "paths_provider", lambda owner: ["Notes/a.md", "Notes/b.md", "Notes/c.md"])
    calls = []

    def boom(tool, args, timeout_s):
        calls.append((tool, args))
        raise AssertionError("Mopple must not be called")

    monkeypatch.setattr(ms, "mopple_call", boom)
    yield state, calls
    ms.wait_idle(2.0)
    brain_db.use_dir(None)


def _hits(*paths):
    return {"ok": True, "data": {"ok": True, "hits": [{"uri": ms.note_uri(OWNER, p), "kind": "note"} for p in paths]}}


def test_default_is_local_and_nothing_runs(isolated):
    state, calls = isolated
    assert app_settings.DEFAULT_SETTINGS["brain_backend"] == "local"
    assert ms.configured_backend() == "local"
    assert ms.observe("search", OWNER, "q", ["Notes/a.md"]) is False
    assert ms._worker is None
    assert ms._queue.qsize() == 0
    assert calls == []
    assert not os.path.exists(ms.log_path())


def test_setting_validation():
    assert ms.normalize_backend("SHADOW ") == "shadow"
    assert ms.normalize_backend("nonsense") == "local"
    assert ms.normalize_backend(None) == "local"
    assert ms.validate_backend("mopple") == "mopple"
    with pytest.raises(ValueError):
        ms.validate_backend("cloud")
    with pytest.raises(app_settings.SettingsError):
        app_settings._validate_patch({"brain_backend": "cloud"})
    with pytest.raises(app_settings.SettingsError):
        app_settings._validate_patch({"brain_backend": 3})
    for value in ("local", "shadow", "mopple"):
        assert app_settings._validate_patch({"brain_backend": value}) == {"brain_backend": value}


def test_mopple_serves_search_instead_of_comparing(isolated):
    state, _ = isolated
    state["backend"] = "mopple"
    assert ms.effective_backend() == "mopple"
    st = ms.status()
    assert st["backend"] == st["effective"] == "mopple"
    assert not st["note"] and not ms.observe("search", OWNER, "tea", [])


def test_reverse_mapping_matches_the_importer_digest():
    expected = "hoard://faustus/note/" + sha256(b'["ada","Notes/a.md"]').hexdigest()
    assert ms.note_uri("ada", "Notes/a.md") == expected
    assert ms.legacy_world("ada") == "legacy-brain-" + sha256(b'["ada"]').hexdigest()
    index = ms.ReverseIndex(lambda owner: ["Notes/a.md", "Notes/ñ.md"])
    uris = [ms.note_uri("ada", "Notes/ñ.md"), "hoard://faustus/note/unknown", expected]
    assert index.resolve("ada", uris) == ["Notes/ñ.md", None, "Notes/a.md"]


def test_overlap_and_missing_sides():
    out = ms.compare(["a", "b", "c"], ["u1", "u2", "u3", "u4"], ["a", "x", None, "c"], k=3)
    assert out["overlap"] == round(1 / 3, 4)
    assert out["missing_in_mopple"] == ["b", "c"]
    assert out["missing_in_local"] == ["x"]
    assert out["unmapped_mopple"] == ["u3"]
    assert ms.overlap_at_k([], ["a"]) is None
    assert ms.overlap_at_k(["a", "b"], ["b", "a"]) == 1.0


def test_shadow_records_a_comparison(isolated, monkeypatch):
    state, _ = isolated
    state["backend"] = "shadow"
    seen = []

    def fake(tool, args, timeout_s):
        seen.append((tool, args, timeout_s))
        return _hits("Notes/b.md", "Notes/a.md")

    monkeypatch.setattr(ms, "mopple_call", fake)
    assert ms.observe("search", OWNER, "coffee", ["Notes/a.md", "Notes/c.md"], local_ms=3.2) is True
    assert ms.wait_idle(3.0)
    rec = ms.read_log()[-1]
    assert rec["op"] == "search" and rec["query"] == "coffee" and rec["local_ids"] == ["Notes/a.md", "Notes/c.md"]
    assert rec["mopple_ids"] == ["Notes/b.md", "Notes/a.md"]
    assert rec["overlap"] == 0.5
    assert rec["missing_in_mopple"] == ["Notes/c.md"] and rec["missing_in_local"] == ["Notes/b.md"]
    assert rec["local_ms"] == 3.2 and rec["mopple_ms"] >= 0 and "error" not in rec
    tool, args, timeout_s = seen[0]
    assert tool == "mopple_recall" and args["query"] == "coffee" and args["kinds"] == ["note"]
    assert args["scope"]["world"] == ms.legacy_world(OWNER) and timeout_s <= 10
    st = ms.status()
    assert st["comparisons"] == 1 and st["mean_overlap"] == 0.5 and st["mopple_reachable"] is True
    assert st["last_error"] is None


def test_mopple_down_is_recorded_not_raised(isolated, monkeypatch):
    state, _ = isolated
    state["backend"] = "shadow"
    monkeypatch.setattr(ms, "mopple_call", lambda t, a, s: {"ok": False, "kind": "app_down", "error": "mopple unreachable"})
    assert ms.observe("search", OWNER, "q", ["Notes/a.md"]) is True
    assert ms.wait_idle(3.0)
    rec = ms.read_log()[-1]
    assert rec["error_kind"] == "app_down" and rec["overlap"] is None
    st = ms.status()
    assert st["errors"] == 1 and st["mopple_reachable"] is False and "unreachable" in st["last_error"]["error"]


def test_a_raising_call_is_recorded(isolated, monkeypatch):
    state, _ = isolated
    state["backend"] = "shadow"

    def raising(tool, args, timeout_s):
        raise RuntimeError("socket gone")

    monkeypatch.setattr(ms, "mopple_call", raising)
    ms.observe("search", OWNER, "q", ["Notes/a.md"])
    assert ms.wait_idle(3.0)
    assert ms.read_log()[-1]["error_kind"] == "client_error"


def test_a_slow_mopple_never_blocks_the_caller(isolated, monkeypatch):
    state, _ = isolated
    state["backend"] = "shadow"
    gate = threading.Event()

    def slow(tool, args, timeout_s):
        gate.wait(5)
        return _hits("Notes/a.md")

    monkeypatch.setattr(ms, "mopple_call", slow)
    t0 = time.monotonic()
    assert ms.observe("search", OWNER, "q", ["Notes/a.md"]) is True
    assert time.monotonic() - t0 < 0.5
    gate.set()
    assert ms.wait_idle(3.0)


def test_the_queue_is_bounded_and_drops_when_full(isolated, monkeypatch):
    state, _ = isolated
    state["backend"] = "shadow"
    gate = threading.Event()
    monkeypatch.setattr(ms, "mopple_call", lambda t, a, s: (gate.wait(5), _hits("Notes/a.md"))[1])
    t0 = time.monotonic()
    results = [ms.observe("search", OWNER, f"q{i}", ["Notes/a.md"]) for i in range(ms.QUEUE_MAX + 20)]
    elapsed = time.monotonic() - t0
    dropped = ms._counters["dropped"]
    gate.set()
    assert ms.wait_idle(5.0)
    assert elapsed < 1.0
    assert 10 <= results.count(False) == dropped  # the worker may already hold a few
    assert results.count(True) <= ms.QUEUE_MAX + 10


def test_the_log_is_capped(isolated, monkeypatch, tmp_path):
    path = str(tmp_path / "cap.jsonl")
    monkeypatch.setattr(ms, "LOG_MAX_BYTES", 2000)
    monkeypatch.setattr(ms, "LOG_KEEP_LINES", 5)
    for i in range(60):
        ms._append({"i": i, "pad": "x" * 100}, path)
    rows = ms.read_log(1000, path)
    assert 0 < len(rows) <= 25 and rows[-1]["i"] == 59


# -- the MCP read paths ------------------------------------------------------

def test_mcp_search_and_read_answer_the_same_in_every_backend(isolated, monkeypatch):
    pytest.importorskip("mcp")
    import mcp_servers.brain_server as bs
    from src import memory_engine as engine

    state, _ = isolated
    monkeypatch.setenv("ODYSSEUS_MCP_BRAIN_OWNER", OWNER)
    engine.set_vector_store(None)
    engine.clear_injected()

    def call(name, arguments):
        return asyncio.run(bs.call_tool(name, arguments))[0].text

    call("brain_write_note", {"title": "Coffee ideas", "content": "Try a Kalita pour-over."})
    local_search = call("brain_search", {"query": "Kalita"})
    local_read = call("brain_read_note", {"path": "Notes/Coffee ideas.md"})
    assert ms._worker is None  # local: no thread

    monkeypatch.setattr(ms, "paths_provider", lambda owner: ["Notes/Coffee ideas.md"])
    monkeypatch.setattr(ms, "mopple_call", lambda t, a, s: _hits("Notes/Coffee ideas.md"))
    state["backend"] = "shadow"
    assert call("brain_search", {"query": "Kalita"}) == local_search
    assert call("brain_read_note", {"path": "Notes/Coffee ideas.md"}) == local_read
    assert ms.wait_idle(3.0)
    ops = [r["op"] for r in ms.read_log()]
    assert ops == ["search", "read_note"]
    assert all(r["overlap"] == 1.0 for r in ms.read_log())

    monkeypatch.setattr(ms, "mopple_call", lambda t, a, s: {"ok": False, "kind": "hub_down", "error": "hub unreachable"})
    assert call("brain_search", {"query": "Kalita"}) == local_search
    assert ms.wait_idle(3.0)
    assert ms.read_log()[-1]["error_kind"] == "hub_down"
