"""`context_backend` shadow read of the project concepts (src/context_shadow.py).

Mopple is never reached: `mopple_shadow.mopple_call` is replaced by a fake with
the same contract as the other lanes', and the concept embeddings by a small
deterministic bag of words.
"""

import os
import subprocess
import sys
import threading
import time
from hashlib import sha256

import numpy as np
import pytest

from src import context_shadow as cs
from src import knowledge_shadow as ks
from src import project_concepts as pc
from src import settings as app_settings
from src.brain import db as brain_db
from src.brain import mopple_shadow as core

PROJECT = "proj-demo"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    brain_db.use_dir(str(tmp_path / "brain"))
    state = {"context_backend": "local", "rag_backend": "local", "memory_backend": "local",
             "brain_backend": "local"}
    real = app_settings.load_settings

    def fake_load():
        return {**real(), **state}

    monkeypatch.setattr(app_settings, "load_settings", fake_load)
    cs.reset()  # own queue, worker and counters: nothing carries over between tests
    others = {name: dict(lane.counters) for name, lane in ks._lanes.items()}
    brain_dropped = core._counters["dropped"]
    calls = []

    def boom(tool, args, timeout_s):
        calls.append((tool, args))
        raise AssertionError("Mopple must not be called")

    monkeypatch.setattr(core, "mopple_call", boom)
    yield state, calls
    core.wait_idle(2.0)
    cs.reset()
    # the context lane never counts in the brain lane or the document and memory lanes
    assert core._counters["dropped"] == brain_dropped
    assert {name: dict(lane.counters) for name, lane in ks._lanes.items()} == others
    brain_db.use_dir(None)


@pytest.fixture
def store(tmp_path, monkeypatch):
    vocab = {}

    def vec(text):
        v = np.zeros(64, dtype="float32")
        for word in str(text or "").lower().split():
            v[vocab.setdefault(word, len(vocab) % 64)] += 1.0
        n = np.linalg.norm(v)
        return v / n if n else v

    monkeypatch.setattr(pc, "_embed_texts", lambda texts: np.array([vec(t) for t in texts], dtype="float32"))
    st = pc.Store(PROJECT, path=str(tmp_path / f"{PROJECT}.db"))
    st.upsert_concept(name="Web fetch", kind="feature", summary="fetches web pages and cleans them")
    st.upsert_concept(name="Vault sync", kind="module", summary="writes notes to the vault folder")
    st.upsert_concept(name="Fetch cache", kind="component", summary="caches fetched web pages")
    st.link("web-fetch", "vault-sync", "connects_to")
    return st


def _hits(*uris):
    return {"ok": True, "data": {"ok": True, "hits": [{"uri": u, "kind": "concept"} for u in uris]}}


def _raw_log():
    with open(cs.log_path(), "r", encoding="utf-8") as fh:
        return fh.read()


def test_default_is_local_and_nothing_runs(isolated, store, monkeypatch):
    _, calls = isolated
    assert app_settings.DEFAULT_SETTINGS["context_backend"] == "local"
    assert cs.configured_backend() == "local"
    assert cs.observe("understand", PROJECT, "q", [{"id": "web-fetch"}]) is False
    monkeypatch.setattr(cs, "observe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("observed")))
    assert store.understand("fetch web pages", k=2)["concepts"]
    assert calls == [] and cs._lane.worker is None  # no thread
    assert not os.path.exists(cs.log_path())


def test_local_does_not_import_the_shadow_module(tmp_path):
    code = (
        "import sys, numpy as np\n"
        "from src import project_concepts as pc\n"
        "pc._embed_texts = lambda texts: np.ones((len(texts), 4), dtype='float32')\n"
        "from src import settings\n"
        "real = settings.load_settings\n"
        "settings.load_settings = lambda: {**real(), 'context_backend': 'local'}\n"
        f"st = pc.Store('p', path={str(tmp_path / 'p.db')!r})\n"
        "st.upsert_concept(name='A', kind='feature', summary='a')\n"
        "assert st.understand('a', k=1)['concepts']\n"
        "assert 'src.context_shadow' not in sys.modules\n"
        "assert 'src.knowledge_shadow' not in sys.modules\n"
        "print('clean')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "clean" in out.stdout, out.stderr[-2000:]


def test_setting_validation():
    with pytest.raises(app_settings.SettingsError):
        app_settings._validate_patch({"context_backend": "cloud"})
    with pytest.raises(app_settings.SettingsError):
        app_settings._validate_patch({"context_backend": 2})
    for value in ("local", "shadow", "mopple"):
        assert app_settings._validate_patch({"context_backend": value}) == {"context_backend": value}

def test_mopple_reads_the_concepts_for_real(isolated):
    # the real read itself: tests/test_mopple_read.py
    state, _ = isolated
    state["context_backend"] = "mopple"
    assert cs.effective_backend() == "mopple"
    st = cs.status()
    assert st["setting"] == "context_backend" and st["backend"] == "mopple" and st["effective"] == "mopple"
    assert st["note"] == ""
    assert cs.observe("understand", PROJECT, "q", [{"id": "a"}]) is False  # no comparison under a real read


def test_uris_match_the_importer_digests():
    assert cs.concept_uri("proj-a", "web-fetch") == (
        "hoard://faustus/concept/" + sha256(b'["proj-a","web-fetch"]').hexdigest())
    assert cs.concept_uri("ws-1", "\u00f1") == (
        "hoard://faustus/concept/" + sha256('["ws-1","\u00f1"]'.encode("utf-8")).hexdigest())
    assert cs.project_scope("proj-a") == {"sphere": "work", "project": "proj-a", "world": None}


def test_shadow_records_a_comparison_without_text(isolated, monkeypatch):
    state, _ = isolated
    state["context_backend"] = "shadow"
    seen = []

    def fake(tool, args, timeout_s):
        seen.append((tool, args, timeout_s))
        return _hits(cs.concept_uri(PROJECT, "b"), cs.concept_uri(PROJECT, "a"), "hoard://faustus/note/x")

    monkeypatch.setattr(core, "mopple_call", fake)
    concepts = [{"id": "a", "summary": "secret plan"}, {"id": "c", "summary": "other"}, {"id": "a"}]
    assert cs.observe("context", PROJECT, "secret roadmap", concepts, k=4, neighbors=[{"id": "n"}],
                      local_ms=3.0) is True
    assert core.wait_idle(3.0)
    rec = cs.read_log()[-1]
    assert rec["lane"] == "context" and rec["op"] == "context" and rec["project"] == PROJECT
    assert rec["local_ids"] == ["a", "c", "a"] and rec["neighbor_count"] == 1
    assert rec["local_uris"] == [cs.concept_uri(PROJECT, "a"), cs.concept_uri(PROJECT, "c")]
    assert rec["overlap"] == 0.5 and rec["k"] == 2 and rec["foreign"] == 1 and rec["mopple_count"] == 3
    assert rec["missing_in_mopple"] == [cs.concept_uri(PROJECT, "c")]
    assert rec["missing_in_local"] == [cs.concept_uri(PROJECT, "b")]
    assert rec["query_chars"] == len("secret roadmap") and len(rec["query_sha"]) == 12
    assert rec["local_ms"] == 3.0 and rec["mopple_ms"] >= 0 and "error" not in rec
    assert "secret" not in _raw_log() and "plan" not in _raw_log()
    tool, args, timeout_s = seen[0]
    assert tool == "mopple_recall" and args["kinds"] == ["concept"] and args["limit"] == 4
    assert args["scope"] == {"sphere": "work", "project": PROJECT, "world": None} and timeout_s <= 10
    st = cs.status()
    assert st["comparisons"] == 1 and st["mean_overlap"] == 0.5 and st["mopple_reachable"] is True
    for lane in ("rag", "memory"):
        assert not os.path.exists(ks.log_path(lane))
    assert not os.path.exists(core.log_path())


def test_mopple_down_is_recorded_not_raised(isolated, monkeypatch):
    state, _ = isolated
    state["context_backend"] = "shadow"
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: {"ok": False, "kind": "hub_down", "error": "hub unreachable"})
    assert cs.observe("understand", PROJECT, "q", [{"id": "a"}]) is True
    assert core.wait_idle(3.0)
    st = cs.status()
    assert st["errors"] == 1 and st["mopple_reachable"] is False and "unreachable" in st["last_error"]["error"]


def test_empty_query_or_project_is_not_observed(isolated):
    state, _ = isolated
    state["context_backend"] = "shadow"
    assert cs.observe("understand", PROJECT, "  ", [{"id": "a"}]) is False
    assert cs.observe("understand", "", "q", [{"id": "a"}]) is False
    assert cs._lane.worker is None


def test_a_slow_mopple_never_blocks_the_caller(isolated, monkeypatch):
    state, _ = isolated
    state["context_backend"] = "shadow"
    gate = threading.Event()
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: (gate.wait(5), _hits())[1])
    t0 = time.monotonic()
    results = [cs.observe("understand", PROJECT, f"q{i}", [{"id": "a"}]) for i in range(core.QUEUE_MAX + 20)]
    elapsed = time.monotonic() - t0
    gate.set()
    assert core.wait_idle(5.0)
    assert elapsed < 1.0
    assert 10 <= results.count(False) == cs._counters["dropped"]
    assert core._queue.qsize() == 0  # the brain lane's queue is not used
    assert all(lane.queue.qsize() == 0 and lane.counters["dropped"] == 0 for lane in ks._lanes.values())

def test_understand_answers_the_same_in_every_backend(isolated, store, monkeypatch):
    state, _ = isolated
    local = store.understand("fetch web pages", k=2)
    ids = [c["id"] for c in local["concepts"]]
    assert ids and cs._lane.worker is None
    monkeypatch.setattr(core, "mopple_call", lambda t, a, s: _hits(*(cs.concept_uri(PROJECT, i) for i in ids)))
    state["context_backend"] = "shadow"
    assert store.understand("fetch web pages", k=2) == local
    assert store.understand("fetch web pages", k=2, shadow_op="context") == local
    assert core.wait_idle(3.0)
    recs = cs.read_log()
    assert [r["op"] for r in recs] == ["understand", "context"]
    assert all(r["project"] == PROJECT and r["overlap"] == 1.0 and r["limit"] == 2 for r in recs)
    assert recs[0]["local_ids"] == ids and recs[0]["neighbor_count"] == len(local["neighbors"])


def test_a_failing_shadow_never_touches_the_answer(isolated, store, monkeypatch):
    state, _ = isolated
    local = store.understand("vault notes", k=1)
    state["context_backend"] = "shadow"
    monkeypatch.setattr(cs, "observe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert store.understand("vault notes", k=1) == local


def test_the_turn_injection_tags_its_reads_as_context():
    import inspect
    from src import agent_loop
    assert 'understand(_last_user or "", k=_pc_k, shadow_op="context")' in inspect.getsource(agent_loop)


# -- the routes -------------------------------------------------------------

def test_brain_routes_edit_the_setting_and_report_the_lane(isolated, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import brain_routes
    from src import constants as constants_mod

    state, _ = isolated
    state.pop("context_backend")  # read the value the route writes
    monkeypatch.setattr(constants_mod, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setattr(brain_routes, "effective_user", lambda request: "ada")
    app = FastAPI()
    app.include_router(brain_routes.setup_brain_routes())
    client = TestClient(app)
    assert client.put("/api/brain/settings", json={"context_backend": "cloud"}).status_code == 400
    resp = client.put("/api/brain/settings", json={"context_backend": "shadow"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["context_backend"] == "shadow"
    lanes = client.get("/api/brain/status").json()["mopple_lanes"]
    assert set(lanes) == {"brain", "rag", "memory", "context"}
    assert lanes["context"]["setting"] == "context_backend" and lanes["context"]["effective"] == "shadow"
    assert lanes["context"]["comparisons"] == 0