"""`<lane>_backend = mopple`: memory recall and project concepts read from Mopple for real (src/mopple_read.py).

Mopple is never reached: `mopple_shadow.mopple_call` is replaced by fakes with the Hub transport's contract
(``{"ok", "data", "error", "kind"}``); the concept embeddings by a small deterministic bag of words. All data is
invented.
"""

import json
import os
import subprocess
import sys
import threading
import time

import numpy as np
import pytest

from src import context_shadow as cs
from src import knowledge_shadow as ks
from src import mopple_read as mr
from src import project_concepts as pc
from src import settings as app_settings
from src.brain import db as brain_db
from src.brain import mopple_shadow as core
from src.memory import MemoryManager, recall_from_mopple

OWNER = "ada"
OTHER = "bob"
PROJECT = "proj-demo"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    brain_db.use_dir(str(tmp_path / "brain"))
    state = {"memory_backend": "mopple", "context_backend": "mopple", "rag_backend": "local",
             "brain_backend": "local", "mopple_read_timeout_ms": 800, "mopple_read_breaker_failures": 3,
             "mopple_read_breaker_cooldown_s": 60}
    real = app_settings.load_settings
    monkeypatch.setattr(app_settings, "load_settings", lambda: {**real(), **state})
    mr._reset()
    ks.reset()
    cs.reset()
    fake = Fake()
    monkeypatch.setattr(core, "mopple_call", fake)
    yield state, fake
    core.wait_idle(2.0)
    ks.reset()
    cs.reset()
    mr._reset()
    brain_db.use_dir(None)


class Fake:
    """A scripted `mopple_call`: an envelope, an exception, or a delay before the envelope."""

    def __init__(self):
        self.calls = []
        self.envelope = {"ok": True, "data": {"hits": []}}
        self.delay = 0.0
        self.raises = None

    def __call__(self, tool, args, timeout_s):
        self.calls.append((tool, json.loads(json.dumps(args)), timeout_s))
        if self.delay:
            time.sleep(self.delay)
        if self.raises:
            raise self.raises
        return self.envelope

    def hits(self, *uris, scope=None):
        rows = [{"uri": u, "kind": "x", "score": round(1.0 - i / 10, 2)} for i, u in enumerate(uris)]
        if scope is not None:
            for row in rows:
                row["scope"] = scope
        self.envelope = {"ok": True, "data": {"ok": True, "hits": rows}}


def _memories(owner=OWNER):
    texts = ["the pottery class starts at seven on thursdays", "likes green tea in the morning",
             "the bike needs new brakes", "the pottery studio is on elm street", "prefers trains to planes"]
    return [{"id": f"{owner}-m{i}", "text": t, "owner": owner, "category": "fact", "timestamp": 1000 + i}
            for i, t in enumerate(texts)]


def _records(lane):
    path = mr.log_path(lane)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


@pytest.fixture
def manager(tmp_path):
    return MemoryManager(str(tmp_path))


# -- memory lane: shape ------------------------------------------------------

def test_memory_answer_is_the_local_shape_and_budget(isolated, manager):
    state, fake = isolated
    pool = _memories()
    local = manager._relevant_memories_local("pottery class", pool, 0.05, 2)
    assert local  # the invented data has a local answer
    fake.hits("hoard://faustus/memory/learned-x", *[ks.memory_uri(m["id"]) for m in local],
              ks.memory_uri(pool[4]["id"]))
    served = manager.get_relevant_memories("pottery class", pool, max_items=2)
    assert served == local and all(any(s is m for m in pool) for s in served)  # the very same dicts
    assert len(served) <= 2
    tool, args, timeout_s = fake.calls[0]
    assert tool == "mopple_recall" and args["kinds"] == ["memory"] and args["source_app"] == "faustus"
    assert args["scope"] == ks.owner_scope(OWNER) and args["query"] == "pottery class"
    assert timeout_s == pytest.approx(0.8)
    rec = _records("memory")[-1]
    assert rec["outcome"] == "mopple" and rec["count"] == len(local) and rec["op"] == "search"


def test_memory_order_is_mopples(isolated, manager):
    _, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[3]["id"]), ks.memory_uri(pool[1]["id"]), ks.memory_uri(pool[0]["id"]))
    assert [m["id"] for m in manager.get_relevant_memories("anything", pool, max_items=2)] == [pool[3]["id"], pool[1]["id"]]


def test_turn_context_hook_serves_and_falls_back(isolated):
    _, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[2]["id"]))
    assert recall_from_mopple("context", OWNER, "brakes", pool, 3, lambda: ["local"]) == [pool[2]]
    fake.envelope = {"ok": False, "kind": "hub_down", "error": "hub unreachable", "data": None}
    assert recall_from_mopple("context", OWNER, "brakes", pool, 3, lambda: ["local"]) == ["local"]
    assert [r["outcome"] for r in _records("memory")] == ["mopple", "fallback"]
    assert _records("memory")[-1]["reason"] == "hub_down"


# -- memory lane: falling back -----------------------------------------------

@pytest.mark.parametrize("setup, reason", [
    (lambda f: setattr(f, "envelope", {"ok": False, "kind": "tool_error", "error": "boom", "data": None}), "tool_error"),
    (lambda f: setattr(f, "envelope", {"ok": False, "kind": "hub_down", "error": "hub unreachable", "data": None}), "hub_down"),
    (lambda f: setattr(f, "envelope", {"ok": True, "data": {"nothing": 1}}), "bad_answer"),
    (lambda f: setattr(f, "raises", RuntimeError("socket")), "client_error: RuntimeError"),
    (lambda f: f.hits(), "empty"),
    (lambda f: f.hits("hoard://faustus/memory/personal-unknown"), "unmapped"),
])
def test_memory_falls_back_to_the_local_answer(isolated, manager, setup, reason):
    _, fake = isolated
    pool = _memories()
    setup(fake)
    local = manager._relevant_memories_local("pottery class", pool, 0.05, 3)
    assert manager.get_relevant_memories("pottery class", pool, max_items=3) == local
    rec = _records("memory")[-1]
    assert rec["outcome"] == "fallback" and rec["reason"] == reason and rec["count"] == len(local)


def test_memory_deadline_is_strict(isolated, manager):
    state, fake = isolated
    state["mopple_read_timeout_ms"] = 150
    fake.hits(ks.memory_uri(_memories()[0]["id"]))
    fake.delay = 1.5
    pool = _memories()
    started = time.perf_counter()
    served = manager.get_relevant_memories("pottery class", pool, max_items=3)
    elapsed = time.perf_counter() - started
    assert served == manager._relevant_memories_local("pottery class", pool, 0.05, 3)
    assert elapsed < 0.9, elapsed  # never waits for the slow answer
    rec = _records("memory")[-1]
    assert rec["outcome"] == "fallback" and rec["reason"] == "timeout"


def test_empty_everywhere_counts_as_served(isolated, manager):
    _, fake = isolated
    fake.hits()
    assert manager.get_relevant_memories("zzzz qqqq", _memories(), max_items=3) == []
    assert _records("memory")[-1]["outcome"] == "mopple"


def test_blank_query_stays_local_without_asking(isolated, manager):
    _, fake = isolated
    assert recall_from_mopple("context", OWNER, "   ", _memories(), 3, lambda: []) == []
    assert fake.calls == [] and _records("memory")[-1]["outcome"] == "local_only"


def test_busy_falls_back(isolated, monkeypatch):
    _, fake = isolated
    fake.hits(ks.memory_uri(_memories()[0]["id"]))
    for _ in range(mr.MAX_IN_FLIGHT):
        assert mr._slots["memory"].acquire(blocking=False)
    assert recall_from_mopple("context", OWNER, "pottery", _memories(), 3, lambda: ["local"]) == ["local"]
    assert fake.calls == [] and _records("memory")[-1]["reason"] == "busy"


# -- the circuit breaker -----------------------------------------------------

def test_breaker_opens_after_n_failures_and_probes_after_the_cooldown(isolated, monkeypatch):
    state, fake = isolated
    state["mopple_read_breaker_failures"] = 2
    state["mopple_read_breaker_cooldown_s"] = 30
    now = [1000.0]
    mr._breakers["memory"] = mr.Breaker(clock=lambda: now[0])
    pool = _memories()
    fake.envelope = {"ok": False, "kind": "app_down", "error": "down", "data": None}
    ask = lambda: recall_from_mopple("context", OWNER, "pottery", pool, 3, lambda: ["local"])  # noqa: E731
    assert ask() == ["local"] and ask() == ["local"]
    assert len(fake.calls) == 2 and mr.breaker("memory").state() == "open"
    assert ask() == ["local"]
    assert len(fake.calls) == 2 and _records("memory")[-1]["reason"] == "breaker_open"  # not asked
    now[0] += 31
    assert mr.breaker("memory").state() == "half_open"
    fake.hits(ks.memory_uri(pool[0]["id"]))
    assert ask() == [pool[0]]  # the probe goes through and closes it
    assert len(fake.calls) == 3 and mr.breaker("memory").state() == "closed"
    fake.envelope = {"ok": False, "kind": "app_down", "error": "down", "data": None}
    ask()
    assert mr.breaker("memory").state() == "closed"  # one failure after closing is below the threshold


def test_a_failed_probe_reopens(isolated):
    state, fake = isolated
    state["mopple_read_breaker_failures"] = 1
    now = [0.0]
    mr._breakers["memory"] = mr.Breaker(clock=lambda: now[0])
    fake.envelope = {"ok": False, "kind": "hub_down", "error": "x", "data": None}
    recall_from_mopple("context", OWNER, "pottery", _memories(), 3, lambda: [])
    now[0] += 61
    recall_from_mopple("context", OWNER, "pottery", _memories(), 3, lambda: [])
    assert len(fake.calls) == 2 and mr.breaker("memory").state() == "open"


def test_empty_answers_do_not_open_the_breaker(isolated):
    state, fake = isolated
    state["mopple_read_breaker_failures"] = 1
    fake.hits()
    for _ in range(3):
        recall_from_mopple("context", OWNER, "pottery", _memories(), 3, lambda: ["local"])
    assert len(fake.calls) == 3 and mr.breaker("memory").state() == "closed"


# -- scopes never mix --------------------------------------------------------

def test_another_owners_memory_is_never_served(isolated):
    _, fake = isolated
    mine, theirs = _memories(OWNER), _memories(OTHER)
    fake.hits(ks.memory_uri(theirs[0]["id"]), ks.memory_uri(mine[1]["id"]))
    out = recall_from_mopple("context", OWNER, "tea", mine + theirs, 5, lambda: ["local"])
    assert out == [mine[1]]  # the other owner's candidate never maps, even when the caller passed it
    fake.hits(ks.memory_uri(theirs[0]["id"]))
    assert recall_from_mopple("context", OWNER, "tea", mine + theirs, 5, lambda: ["local"]) == ["local"]
    assert _records("memory")[-1]["reason"] == "unmapped"


def test_mixed_owner_candidates_are_never_sent_to_one_scope(isolated, manager):
    _, fake = isolated
    pool = _memories(OWNER) + _memories(OTHER)
    fake.hits(ks.memory_uri(pool[0]["id"]))
    local = manager._relevant_memories_local("pottery", pool, 0.05, 3)
    assert manager.get_relevant_memories("pottery", pool, max_items=3) == local
    assert fake.calls == [] and _records("memory")[-1]["reason"] == "mixed_owners"


def test_owner_comes_from_the_candidates(isolated):
    _, fake = isolated
    pool = _memories(OTHER)
    fake.hits(ks.memory_uri(pool[0]["id"]))
    assert recall_from_mopple("search", None, "pottery", pool, 3, lambda: []) == [pool[0]]
    assert fake.calls[0][1]["scope"] == ks.owner_scope(OTHER)


def test_a_hit_from_another_scope_is_dropped(isolated):
    _, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[0]["id"]), scope={"sphere": "work", "project": "p", "world": None})
    assert recall_from_mopple("context", OWNER, "pottery", pool, 3, lambda: ["local"]) == ["local"]
    fake.hits(ks.memory_uri(pool[0]["id"]), scope=ks.owner_scope(OWNER))
    assert recall_from_mopple("context", OWNER, "pottery", pool, 3, lambda: ["local"]) == [pool[0]]


# -- switching -----------------------------------------------------------------

def test_hot_switch_between_values(isolated, manager):
    state, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[4]["id"]))
    local = manager._relevant_memories_local("pottery class", pool, 0.05, 2)
    state["memory_backend"] = "local"
    assert manager.get_relevant_memories("pottery class", pool, max_items=2) == local and fake.calls == []
    state["memory_backend"] = "mopple"
    assert manager.get_relevant_memories("pottery class", pool, max_items=2) == [pool[4]] and len(fake.calls) == 1
    state["memory_backend"] = "shadow"
    assert manager.get_relevant_memories("pottery class", pool, max_items=2) == local  # local answers
    assert core.wait_idle(3.0)
    assert len(fake.calls) == 2 and os.path.exists(ks.log_path("memory"))  # compared in the background
    state["memory_backend"] = "local"
    assert recall_from_mopple("context", OWNER, "pottery", pool, 3, lambda: ["x"]) is None
    assert [r["outcome"] for r in _records("memory")] == ["mopple"]  # only the mopple read was a real read


# -- project concepts lane -----------------------------------------------------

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


def _strip_scores(result):
    return {**result, "concepts": [{k: v for k, v in c.items() if k != "score"} for c in result["concepts"]]}


def test_concepts_answer_is_the_local_shape(isolated, store):
    _, fake = isolated
    local = store._understand_local("fetch web pages", 2)
    fake.hits("hoard://faustus/note/x", *[cs.concept_uri(PROJECT, c["id"]) for c in local["concepts"]])
    served = store.understand("fetch web pages", k=2)
    assert _strip_scores(served) == _strip_scores(local)  # same concepts, same neighbours, same keys
    assert [list(c) for c in served["concepts"]] == [list(c) for c in local["concepts"]]
    assert all(isinstance(c["score"], float) for c in served["concepts"])
    tool, args, _ = fake.calls[0]
    assert args["kinds"] == ["concept"] and args["scope"] == cs.project_scope(PROJECT)
    assert _records("context")[-1]["outcome"] == "mopple"


def test_concepts_budget_and_neighbours(isolated, store):
    _, fake = isolated
    fake.hits(*[cs.concept_uri(PROJECT, i) for i in ("web-fetch", "fetch-cache", "vault-sync")])
    served = store.understand("anything", k=1)
    assert [c["id"] for c in served["concepts"]] == ["web-fetch"]
    assert [n["id"] for n in served["neighbors"]] == ["vault-sync"]
    assert served["concepts"][0]["score"] == 1.0 and served["query"] == "anything"


def test_another_projects_concepts_never_map(isolated, store):
    _, fake = isolated
    fake.hits(cs.concept_uri("proj-other", "web-fetch"))
    local = store._understand_local("fetch web pages", 2)
    assert store.understand("fetch web pages", k=2) == local
    assert _records("context")[-1]["reason"] == "unmapped"


def test_a_concept_hit_from_another_scope_is_dropped(isolated, store):
    _, fake = isolated
    fake.hits(cs.concept_uri(PROJECT, "vault-sync"), scope=cs.project_scope("proj-other"))
    assert store.understand("fetch web pages", k=2) == store._understand_local("fetch web pages", 2)
    assert _records("context")[-1]["reason"] == "unmapped"
    fake.hits(cs.concept_uri(PROJECT, "vault-sync"), scope=cs.project_scope(PROJECT))
    assert [c["id"] for c in store.understand("fetch web pages", k=2)["concepts"]] == ["vault-sync"]


def test_concepts_fall_back_when_the_hub_is_down(isolated, store):
    _, fake = isolated
    fake.envelope = {"ok": False, "kind": "hub_down", "error": "hub unreachable", "data": None}
    assert store.understand("fetch web pages", k=2) == store._understand_local("fetch web pages", 2)
    assert _records("context")[-1]["reason"] == "hub_down"


def test_concepts_local_and_shadow_are_unchanged(isolated, store):
    state, fake = isolated
    state["context_backend"] = "local"
    local = store.understand("fetch web pages", k=2)
    assert fake.calls == [] and local == store._understand_local("fetch web pages", 2)
    state["context_backend"] = "shadow"
    assert store.understand("fetch web pages", k=2) == local
    assert core.wait_idle(3.0) and len(fake.calls) == 1 and _records("context") == []


# -- status, log ---------------------------------------------------------------

def test_status_counters_and_available_lanes(isolated, manager):
    _, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[0]["id"]))
    manager.get_relevant_memories("pottery class", pool, max_items=2)
    fake.envelope = {"ok": False, "kind": "hub_down", "error": "x", "data": None}
    manager.get_relevant_memories("pottery class", pool, max_items=2)
    st = mr.lane_status("memory")
    assert st["read_available"] is True
    read = st["read"]
    assert read["served_by_mopple"] == 1 and read["fallbacks"] == 1 and read["last_fallback_reason"] == "hub_down"
    assert read["timeout_ms"] == 800 and read["breaker"] == "closed" and read["breaker_streak"] == 1
    assert read["mopple_ms_p50"] is not None and read["fallback_reasons"] == {"hub_down": 1}
    assert mr.lane_status("unknown")["read_available"] is False
    lanes = mr.decorate({**ks.all_status(), "context": cs.status()})
    assert set(lanes) == {"brain", "rag", "memory", "context"}
    assert lanes["memory"]["effective"] == "mopple" and lanes["memory"]["read"]["served_by_mopple"] == 1
    assert all(lane["read_available"] for lane in lanes.values())


def test_the_log_keeps_no_query_owner_or_text(isolated, manager):
    _, fake = isolated
    pool = _memories()
    fake.hits(ks.memory_uri(pool[0]["id"]))
    manager.get_relevant_memories("secret pottery question", pool, max_items=2)
    with open(mr.log_path("memory"), "r", encoding="utf-8") as fh:
        raw = fh.read()
    for needle in ("secret", "pottery", OWNER, "thursdays"):
        assert needle not in raw
    rec = json.loads(raw.splitlines()[-1])
    assert rec["query_chars"] == len("secret pottery question") and len(rec["query_sha"]) == 12


def test_timeout_setting_is_clamped(isolated):
    state, _ = isolated
    state["mopple_read_timeout_ms"] = 5
    assert mr.timeout_ms() == mr.MIN_TIMEOUT_MS
    state["mopple_read_timeout_ms"] = 99999
    assert mr.timeout_ms() == mr.MAX_TIMEOUT_MS
    state["mopple_read_timeout_ms"] = "bad"
    assert mr.timeout_ms() == mr.DEFAULT_TIMEOUT_MS


def test_new_settings_are_registered():
    assert app_settings.DEFAULT_SETTINGS["mopple_read_timeout_ms"] == 800
    assert app_settings.DEFAULT_SETTINGS["mopple_read_breaker_failures"] == 3
    assert app_settings.DEFAULT_SETTINGS["mopple_read_breaker_cooldown_s"] == 60
    assert app_settings._validate_patch({"mopple_read_timeout_ms": 500}) == {"mopple_read_timeout_ms": 500}
    with pytest.raises(app_settings.SettingsError):
        app_settings._validate_patch({"mopple_read_timeout_ms": "fast"})


def test_local_never_imports_the_read_module(tmp_path):
    code = (
        "import sys, numpy as np\n"
        "from src import project_concepts as pc, settings\n"
        "pc._embed_texts = lambda texts: np.ones((len(texts), 4), dtype='float32')\n"
        "real = settings.load_settings\n"
        "settings.load_settings = lambda: {**real(), 'context_backend': 'local', 'memory_backend': 'local'}\n"
        f"st = pc.Store('p', path={str(tmp_path / 'p.db')!r})\n"
        "st.upsert_concept(name='A', kind='feature', summary='a')\n"
        "assert st.understand('a', k=1)['concepts']\n"
        "from src.memory import MemoryManager\n"
        f"mm = MemoryManager({str(tmp_path)!r})\n"
        "mm.get_relevant_memories('tea', [{'id': 'm1', 'text': 'green tea', 'owner': 'x'}])\n"
        "assert 'src.mopple_read' not in sys.modules\n"
        "print('clean')\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "clean" in out.stdout, out.stderr[-2000:]


def test_brain_uses_mopple_order_and_live_vault_only(isolated):
    from src.brain import notes
    state, fake = isolated
    state["brain_backend"] = "mopple"
    core._index.clear()
    a = notes.create_note(OWNER, "Apple", content="Crisp red fruit")
    b = notes.create_note(OWNER, "Pear", content="Seasonal green fruit")
    foreign = notes.create_note(OTHER, "Private", content="secret")
    fake.hits(foreign["family_uri"], b["family_uri"], a["family_uri"], b["family_uri"])
    for row in fake.envelope["data"]["hits"]:
        row.update(kind="note", snippet="obsolete contents")
    hits = notes.search(OWNER, "orchard")
    assert [h["path"] for h in hits] == [b["path"], a["path"]]
    assert hits[0]["snippet"] == "Seasonal green fruit"
    assert fake.calls[0][1]["scope"]["world"] == core.legacy_world(OWNER)
    assert _records("brain")[-1]["outcome"] == "mopple"
    notes.delete_note(OWNER, b["path"])
    assert [h["path"] for h in notes.search(OWNER, "orchard", limit=1)] == [a["path"]]
    for row in fake.envelope["data"]["hits"]:
        row["scope"] = {"sphere": "personal", "world": core.legacy_world(OTHER)}
    assert notes.search(OWNER, "crisp")[0]["path"] == a["path"]
    assert _records("brain")[-1]["reason"] == "unmapped"
    fake.envelope = {"ok": False, "kind": "hub_down"}
    assert notes.search(OWNER, "crisp")[0]["path"] == a["path"]
    assert _records("brain")[-1]["reason"] == "hub_down"
    core._index.clear()


def test_ranked_documents_keep_current_owner_locator_and_thresholds(isolated, monkeypatch):
    from types import SimpleNamespace
    from src.rag_vector import VectorRAG
    state, fake = isolated
    state["rag_backend"] = "mopple"
    rag = object.__new__(VectorRAG)
    rag._healthy = True
    fallback = [{"id": "local"}]
    monkeypatch.setattr(rag, "_search_local", lambda *a, **k: fallback)

    def get(ids, where, include):
        assert where == {"owner": OWNER} and set(ids) == {"a", "b", "foreign", "renamed"}
        return {"ids": ["a", "foreign", "renamed", "b"],
                "documents": ["red apple", "private", "moved", "green pear"],
                "metadatas": [{"owner": OWNER, "source": "a", "locator": "p1"},
                              {"owner": OTHER, "source": "foreign"},
                              {"owner": OWNER, "source": "elsewhere"},
                              {"owner": OWNER, "source": "b", "locator": "p2"}],
                "embeddings": [[1, 0], [1, 0], [1, 0], [3, 4]]}

    rag._lanes = [SimpleNamespace(collection=SimpleNamespace(get=get), name="custom", encode=lambda q: [[2, 0]])]
    hits = []
    for key in ["foreign", "b", "renamed", "a", "bad-scope", "bad-uri"]:
        locator = "p1" if key == "a" else "p2"
        hits.append({"kind": "document", "uri": ks.document_uri("db", OWNER, key), "locator": locator,
                     "scope": ks.owner_scope(OWNER), "snippet": "old text", "score": 99,
                     "source": {"store": "chroma", "database": "db", "source": key,
                                "chunks": {locator: {"id": key}}}})
    hits[-2]["scope"] = ks.owner_scope(OTHER)
    hits[-1]["uri"] = "hoard://faustus/document/rag-bogus"
    fake.envelope = {"ok": True, "data": {"hits": hits}}
    results = rag.search("green fruit", k=2, owner=OWNER)
    assert [r["id"] for r in results] == ["b", "a"]
    assert results[0] == {"id": "b", "document": "green pear",
                           "metadata": {"owner": OWNER, "source": "b", "locator": "p2"},
                           "distance": .4, "vector_similarity": .6, "keyword_score": .5,
                           "similarity": .57, "embedding_lane": "custom"}
    assert _records("rag")[-1]["outcome"] == "mopple"
    assert fake.calls[0][1]["granularity"] == "passage" and fake.calls[0][1]["compact_source"]
    assert rag.search("green fruit", owner=OWNER, strict=True) == fallback
    assert rag.search("green fruit", owner=None) == fallback
    assert len(fake.calls) == 1
    hits[1]["locator"] = "stale"
    hits[1]["source"]["chunks"]["stale"] = {"id": "b"}
    assert [r["id"] for r in rag.search("green fruit", owner=OWNER)] == ["a"]
    fake.envelope = {"ok": False, "kind": "app_down"}
    assert rag.search("green fruit", owner=OWNER) == fallback
    assert _records("rag")[-1]["reason"] == "app_down"


def test_rag_mcp_search_uses_server_owner_and_keeps_citations(monkeypatch):
    import asyncio
    pytest.importorskip("mcp")
    from mcp_servers import rag_server
    from src import rag_singleton
    from types import SimpleNamespace
    rows = [{"id": "c1", "metadata": {"source": "paper.pdf", "locator": "p2"}}]
    calls = []

    def search(query, k, owner):
        calls.append((query, k, owner))
        return rows

    monkeypatch.setattr(rag_singleton, "get_rag_manager", lambda: SimpleNamespace(search=search))
    args = {"action": "search", "query": "tea", "owner": OTHER}
    monkeypatch.delenv("ODYSSEUS_MCP_RAG_OWNER", raising=False)
    assert "ODYSSEUS_MCP_RAG_OWNER" in asyncio.run(rag_server.call_tool("manage_rag", args))[0].text
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", OWNER)
    result = asyncio.run(rag_server.call_tool("manage_rag", args))[0]
    assert json.loads(result.text)["results"] == rows
    assert calls == [("tea", 5, OWNER)]
