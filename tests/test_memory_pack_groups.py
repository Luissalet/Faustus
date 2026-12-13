"""Query packs diversify repeated facts while keeping per-item provenance."""
from datetime import datetime, timezone

import pytest

from src import memory_engine as engine

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def memory(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "DATA_DIR", str(tmp_path))
    engine.set_vector_store(None)
    yield
    engine.reset_vector_store()


def fact(text, **kw):
    kw.setdefault("owner", "demo")
    return engine.add_item(text, trust_class="human_explicit", now=NOW, **kw)["id"]


def pack(query="Faro Olmo", **kw):
    return engine.pack_detail("demo", "", query, now=NOW, **kw)


def test_same_fact_does_not_consume_the_eight_places():
    repeated = "Faro Olmo, rodaje del faro Olmo en la sala Olmo."
    copies = [fact(repeated, session_id=f"s{i}") for i in range(10)]
    unique = [fact(t, session_id="hours") for t in
              ("Faro abre a las 18.", "Faro cierra a las 22.", "Faro no abre los lunes.")]
    detail = pack()
    assert detail["folded_count"] == 9
    assert detail["text"].count(repeated) == 1
    assert len(set(copies) & set(detail["ids"])) == 1
    assert set(unique) <= set(detail["ids"])
    assert len(detail["fact_groups"]) == 2
    assert any(set(group) == set(unique) for group in detail["fact_groups"])
    assert detail["ids"] == [x for g in detail["fact_groups"] for x in g]
    assert [r["id"] for r in detail["items"]] == detail["ids"]
    assert detail == pack()
    assert detail["dropped_count"] == 0
    assert len(engine.search("Faro Olmo", "demo", "", k=20, touch_hits=False, now=NOW)) == 13
    assert all(not engine.get_item(mid)["access_count"] for mid in copies)


def test_different_names_numbers_and_negation_are_not_duplicates():
    ids = {fact("Faro " + t, category="hours") for t in
           ("abre el 12", "abre el 21", "no abre el 12", "ID X2", "ID x2")}
    detail = pack()
    assert detail["folded_count"] == 0
    assert set(detail["ids"]) == ids == set(detail["fact_groups"][0])


def test_pin_and_scope_survive_grouping():
    pinned = [fact("Faro Olmo") for _ in range(2)]
    for mid in pinned:
        engine.set_pinned(mid, True, now=NOW)
    fact("Faro Olmo")
    fact("Faro Olmo", owner="elsewhere")
    fact("Faro Olmo", project="other")
    fact("Faro Olmo", sensitivity="secret")
    assert set(pack()["ids"]) == set(pinned)
    assert pack()["folded_count"] == 1


def test_separate_topics_conflicts_and_multi_source_facts():
    rows = [{"id": str(i), "category": topic, "evidence": ev}
            for i, (topic, ev) in enumerate([
                ("", [{"session_id": "s1"}]), ("art", []),
                ("", [{"session_id": "s1"}, {"session_id": "s2"}]),
                ("", [{"session_id": "s1"}]), ("art", []), ("", [])])]
    blocks = engine._fact_blocks(rows)
    assert [[r["id"] for r in b] for b in blocks] == [["0", "3"], ["1", "4"], ["2"], ["5"]]


def test_short_budget_never_folds_truncated_originals_or_attributes_hidden_rows():
    for i in range(3):
        fact("Faro Olmo " + "x" * engine.MAX_TEXT_CHARS + str(i), session_id="s")
    d = pack(char_budget=100)
    assert d["folded_count"] == 0 and d["truncated_item"]
    assert len(d["text"]) <= 100 and d["fact_groups"] == [d["ids"]]
    assert len(d["ids"]) == 1 and len(d["dropped_ids"]) == 2


def test_rules_not_grouped_with_facts():
    ids = [fact("Faro Olmo", level="procedural"), fact("Faro Olmo")]
    d = pack()
    assert d["ids"] == ids
    assert d["fact_groups"] == [[ids[1]]]
    assert pack("")["ids"] == ids[:1]


def test_preview_matches_mcp_and_never_touches_hits(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core.middleware import require_admin
    from routes import memory_engine_routes
    from mcp_servers.workers_server import render_pack

    monkeypatch.setattr(memory_engine_routes, "effective_user", lambda request: "demo")
    app = FastAPI()
    app.include_router(memory_engine_routes.setup_memory_engine_routes())
    app.dependency_overrides[require_admin] = lambda: None
    ids = {fact("Faro Olmo", session_id=s) for s in ("s1", "s2")}
    with TestClient(app) as c:
        data = c.get("/api/memory-engine/pack", params={"query": "Faro", "project": ""}).json()
    assert data["folded_count"] == 1
    assert len(data["ids"]) == 1 and data["ids"][0] in ids
    assert data["fact_groups"] == [data["ids"]]
    output = render_pack(data)
    assert "1 repeated fact combined" in output and output.endswith(data["pack"])
    assert all(not engine.get_item(mid)["access_count"] for mid in ids)


@pytest.mark.parametrize("limit", [100, 160, 300, 700])
def test_regrouping_keeps_the_first_sentence_shortened_to_budget(limit):
    first = fact("Faro Olmo. " + "Faro Olmo " * 70, session_id="shared")
    next_fact = fact("Faro abre a las 16 horas.", session_id="shared")
    detail = pack(char_budget=limit)
    assert detail["truncated_item"]
    assert detail["fact_groups"] == [[first, next_fact]]
    assert len(detail["text"]) <= limit
    assert detail["text"].count("Faro Olmo") == 1
    assert "Faro abre a las 16 horas." in detail["text"]
