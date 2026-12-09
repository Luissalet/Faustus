"""`rag_backend` and `memory_backend` shadow reads (src/knowledge_shadow.py).

Mopple is never reached: `mopple_shadow.mopple_call` is replaced by a fake with
the same contract as the brain lane's, and the vector store database id by a
constant.
"""

import json
import os
import threading
import time
from hashlib import sha256

import pytest

from src import knowledge_shadow as ks
from src import settings as app_settings
from src.brain import db as brain_db
from src.brain import mopple_shadow as core

OWNER = "ada"
DB = "db-0001"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    brain_db.use_dir(str(tmp_path / "brain"))
    state = {"rag_backend": "local", "memory_backend": "local", "brain_backend": "local"}
    real = app_settings.load_settings

    def fake_load():
        return {**real(), **state}

    monkeypatch.setattr(app_settings, "load_settings", fake_load)
    ks.reset()  # own queue, worker and counters per lane: nothing carries over between tests
    brain_dropped = core._counters["dropped"]
    ks._database_cache.update(value=None, at=0.0)
    monkeypatch.setattr(ks, "database_id_provider", lambda: DB)
    calls = []

    def boom(tool, args, timeout_s):
        calls.append((tool, args))
        raise AssertionError("Mopple must not be called")

    monkeypatch.setattr(core, "mopple_call", boom)
    yield state, calls
    core.wait_idle(2.0)
    ks.reset()
    assert core._counters["dropped"] == brain_dropped  # the lanes never count in the brain lane
    brain_db.use_dir(None)


def _doc(source, owner=OWNER):
    return ks.document_uri(DB, owner, source)


def _rows(*sources):
    return [{"id": f"chunk-{i}", "document": "passage text", "metadata": {"owner": OWNER, "source": s}}
            for i, s in enumerate(sources)]


def _hits(*uris):
    return {"ok": True, "data": {"ok": True, "hits": [{"uri": u, "kind": "x"} for u in uris]}}


def _raw_log(lane):
    with open(ks.log_path(lane), "r", encoding="utf-8") as fh:
        return fh.read()


def test_defaults_are_local_and_nothing_runs(isolated):
    _, calls = isolated
    assert app_settings.DEFAULT_SETTINGS["rag_backend"] == "local"
    assert app_settings.DEFAULT_SETTINGS["memory_backend"] == "local"
    assert ks.configured_backend("rag") == "local" and ks.configured_backend("memory") == "local"
    assert ks.observe_rag("search", OWNER, "q", _rows("a.txt")) is False
    assert ks.observe_memory("search", OWNER, "q", [{"id": "m1"}]) is False
    assert calls == [] and all(lane.worker is None for lane in ks._lanes.values())  # no thread
    assert not os.path.exists(ks.log_path("rag")) and not os.path.exists(ks.log_path("memory"))


def test_setting_validation():
    for key in ("rag_backend", "memory_backend"):
        with pytest.raises(app_settings.SettingsError):
            app_settings._validate_patch({key: "cloud"})
        with pytest.raises(app_settings.SettingsError):
            app_settings._validate_patch({key: 1})
        for value in ("local", "shadow", "mopple"):
            assert app_settings._validate_patch({key: value}) == {key: value}


def test_mopple_reads_memories_for_real_and_is_shadow_for_documents(isolated):
    # the real read itself: tests/test_mopple_read.py
    state, _ = isolated
    state["memory_backend"] = "mopple"
    assert ks.effective_backend("memory") == "mopple"
    st = ks.status("memory")
    assert st["setting"] == "memory_backend" and st["backend"] == "mopple" and st["effective"] == "mopple"
    assert st["note"] == ""
    assert ks.observe_memory("search", OWNER, "q", [{"id": "m1"}]) is False  # no comparison under a real read
    assert ks.status("rag")["effective"] == "local"
    state["rag_backend"] = "mopple"
    assert ks.effective_backend("rag") == "shadow"
    assert "not implemented" in ks.status("rag")["note"]


def test_uris_match_the_importer_digests():
    assert ks.memory_uri("m1") == "hoard://faustus/memory/personal-" + sha256(b'"m1"').hexdigest()
    assert ks.owner_world("ada") == "faustus-owner-" + sha256(b'"ada"').hexdigest()
    assert ks.owner_world("") == ks.owner_world(None) == "faustus-owner-unassigned"
    assert ks.owner_scope("ada") == {"sphere": "personal", "project": None, "world": ks.owner_world("ada")}
    expected = sha256('["db","ada","C:/docs/ñ.txt"]'.encode("utf-8")).hexdigest()
    assert ks.document_uri("db", "ada", "C:/docs/ñ.txt") == "hoard://faustus/document/rag-" + expected
    assert ks.document_uri("db", None, ["source-less", "c1"]) == (
        "hoard://faustus/document/rag-" + sha256(b'["db",null,["source-less","c1"]]').hexdigest())


def test_compare_in_uri_space():
    out = ks.compare_uris(["p-a", "p-c"], ["p-b", "p-a", "other"], "p-")
    assert out["k"] == 2 and out["overlap"] == 0.5
    assert out["missing_in_mopple"] == ["p-c"] and out["missing_in_local"] == ["p-b"] and out["foreign"] == 1
    assert ks.compare_uris([], ["p-a"], "p-")["overlap"] is None


def test_rag_shadow_records_a_comparison_without_text(isolated, monkeypatch):
    state, _ = isolated
    state["rag_backend"] = "shadow"
    seen = []

    def fake(tool, args, timeout_s):
        seen.append((tool, args, timeout_s))
        return _hits(_doc("b.txt"), _doc("a.txt"), "hoard://other/doc/1")

    monkeypatch.setattr(core, "mopple_call", fake)
    rows = _rows("a.txt", "a.txt", "c.txt")
    assert ks.observe_rag("search", OWNER, "secret coffee plans", rows, k=5, local_ms=4.0) is True
    assert core.wait_idle(3.0)
    rec = ks.read_log("rag")[-1]
    assert rec["lane"] == "rag" and rec["op"] == "search" and rec["local_ids"] == ["chunk-0", "chunk-1", "chunk-2"]
    assert rec["local_uris"] == [_doc("a.txt"), _doc("c.txt")]
    assert rec["overlap"] == 0.5 and rec["k"] == 2 and rec["foreign"] == 1 and rec["mopple_count"] == 3
    assert rec["missing_in_mopple"] == [_doc("c.txt")] and rec["missing_in_local"] == [_doc("b.txt")]
    assert rec["query_chars"] == len("secret coffee plans") and len(rec["query_sha"]) == 12
    assert rec["local_ms"] == 4.0 and rec["mopple_ms"] >= 0 and "error" not in rec
    raw = _raw_log("rag")
    assert "secret" not in raw and "passage" not in raw and "a.txt" not in raw
    tool, args, timeout_s = seen[0]
    assert tool == "mopple_recall" and args["query"] == "secret coffee plans" and args["kinds"] == ["document"]
    assert args["scope"] == ks.owner_scope(OWNER) and args["limit"] == 5 and timeout_s <= 10
    st = ks.status("rag")
    assert st["comparisons"] == 1 and st["mean_overlap"] == 0.5 and st["mopple_reachable"] is True
    assert not os.path.exists(core.log_path())  # the brain lane's log is untouched


def test_memory_shadow_records_a_comparison(isolated, monkeypatch):
    state, _ = isolated
    state["memory_backend"] = "shadow"
    seen = []

    def fake(tool, args, timeout_s):
        seen.append(args)
        return _hits(ks.memory_uri("m2"), "hoard://faustus/memory/learned-x", ks.memory_uri("m9"))

    monkeypatch.setattr(core, "mopple_call", fake)
    chosen = [{"id": "m1", "text": "green tea", "owner": OWNER}, {"id": "m2", "text": "blue car", "owner": OWNER}]
    assert ks.observe_memory("search", None, "what tea", chosen, k=8) is True
    assert core.wait_idle(3.0)
    rec = ks.read_log("memory")[-1]
    assert rec["owner"] == OWNER and rec["local_ids"] == ["m1", "m2"]
    assert rec["local_uris"] == [ks.memory_uri("m1"), ks.memory_uri("m2")]
    assert rec["overlap"] == 0.5 and rec["foreign"] == 1
    assert rec["missing_in_mopple"] == [ks.memory_uri("m1")] and rec["missing_in_local"] == []
    assert "tea" not in _raw_log("memory")
    assert seen[0]["kinds"] == ["memory"] and seen[0]["scope"]["world"] == ks.owner_world(OWNER)
    assert seen[0]["limit"] == 8


def test_unknown_database_id_is_recorded_and_mopple_is_not_asked(isolated, monkeypatch):
    state, calls = isolated
    state["rag_backend"] = "shadow"
    monkeypatch.setattr(ks, "database_id_provider", lambda: None)
    assert ks.observe_rag("search", OWNER, "q", _rows("a.txt")) is True
    assert core.wait_idle(3.0)
    rec = ks.read_log("rag")[-1]
    assert rec["error_kind"] == "id_map" and rec["overlap"] is None and calls == []


def test_mopple_down_is_recorded_not_raised(isolated, monkeypatch):
    state, _ = isolated
    state["memory_backend"] = "shadow"
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: {"ok": False, "kind": "hub_down", "error": "hub unreachable"})
    assert ks.observe_memory("search", OWNER, "q", [{"id": "m1"}]) is True
    assert core.wait_idle(3.0)
    st = ks.status("memory")
    assert st["errors"] == 1 and st["mopple_reachable"] is False and "unreachable" in st["last_error"]["error"]


def test_a_slow_mopple_never_blocks_the_caller(isolated, monkeypatch):
    state, _ = isolated
    state["rag_backend"] = "shadow"
    gate = threading.Event()
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: (gate.wait(5), _hits())[1])
    t0 = time.monotonic()
    results = [ks.observe_rag("search", OWNER, f"q{i}", _rows("a.txt")) for i in range(core.QUEUE_MAX + 20)]
    elapsed = time.monotonic() - t0
    gate.set()
    assert core.wait_idle(5.0)
    assert elapsed < 1.0
    assert 10 <= results.count(False) == ks._counters["rag"]["dropped"]
    assert core._queue.qsize() == 0  # the brain lane's queue is not used


def test_all_status_reports_the_three_lanes(isolated):
    out = ks.all_status()
    assert set(out) == {"brain", "rag", "memory"}
    assert out["rag"]["setting"] == "rag_backend" and out["memory"]["comparisons"] == 0
    assert out["brain"]["backend"] == "local"


# -- the read paths ----------------------------------------------------------

def test_document_search_answers_the_same_in_every_backend(isolated, monkeypatch):
    from src.rag_vector import VectorRAG

    state, _ = isolated
    rows = _rows("a.txt", "b.txt")
    monkeypatch.setattr(VectorRAG, "_search_local", lambda self, query, k=5, owner=None, strict=False: list(rows))
    rag = object.__new__(VectorRAG)
    local = rag.search("coffee", k=3, owner=OWNER)
    assert ks._lanes["rag"].worker is None  # local: no thread
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: _hits(_doc("a.txt")))
    state["rag_backend"] = "shadow"
    assert rag.search("coffee", k=3, owner=OWNER) == local == rows
    assert core.wait_idle(3.0)
    rec = ks.read_log("rag")[-1]
    assert rec["op"] == "search" and rec["limit"] == 3 and rec["overlap"] == 0.5


def test_memory_recall_answers_the_same_in_every_backend(isolated, monkeypatch):
    from src.memory import MemoryManager, shadow_observe_memory

    state, _ = isolated
    manager = object.__new__(MemoryManager)
    memories = [{"id": "m1", "text": "I like green tea", "owner": OWNER},
                {"id": "m2", "text": "The car is blue", "owner": OWNER}]
    local = manager.get_relevant_memories("green tea", memories, threshold=0.05, max_items=20)
    assert [m["id"] for m in local] == ["m1"] and ks._lanes["memory"].worker is None
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: _hits(ks.memory_uri("m1")))
    state["memory_backend"] = "shadow"
    assert manager.get_relevant_memories("green tea", memories, threshold=0.05, max_items=20) == local
    shadow_observe_memory("context", None, "green tea", local, 4, time.perf_counter(), memories)
    assert core.wait_idle(3.0)
    recs = ks.read_log("memory")
    assert [r["op"] for r in recs] == ["search", "context"]
    assert all(r["owner"] == OWNER and r["overlap"] == 1.0 for r in recs)
    assert recs[0]["limit"] == 20 and recs[1]["limit"] == 4
