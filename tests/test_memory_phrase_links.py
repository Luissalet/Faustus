"""Phrase linking must only reorder existing, eligible hits."""
from datetime import timedelta

import pytest

from src import memory_engine as engine
from src.bench import memory_recall


QUERY = "Who repairs the lighthouse visitor centre exhibits?"
TEXTS = (
    "The lighthouse visitor centre exhibits are on loan from Harbour Museum.",
    "Harbour Museum uses the Beacon Workshop for all maintenance.",
    "Nell repairs the clocks and models at Beacon Workshop.",
    "The lighthouse visitor centre opens on Fridays.",
    "Photography of lighthouse exhibits is permitted.",
    "The visitor centre has lockers.",
    "The lighthouse guide repairs the roof.",
    "A visitor survey asks about the exhibits.",
)


def test_real_lexical_and_readonly_queries_recover_both_supports(tmp_path, monkeypatch):
    now = memory_recall.ANCHOR
    monkeypatch.setattr(engine, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(engine, "memory_conflict_detection_enabled", lambda: False)
    monkeypatch.setattr(engine, "_index", lambda *_: None)
    rows = [engine.add_item(text, owner="demo", project="museum", now=now,
                            valid_from=now.isoformat()) for text in TEXTS]
    ids = [row["id"] for row in rows]
    args = dict(owner="demo", project="museum", now=now, semantic_enabled=False)
    hits = engine.search(QUERY, **args, touch_hits=False)
    assert engine.context_search(QUERY, **args) == hits
    assert hits[0]["id"] == ids[0] and "phrase_link" not in hits[0]
    assert {row["id"] for row in hits[1:3]} == set(ids[1:3])
    assert {row["id"] for row in hits} == set(ids)
    for row in hits[1:3]:
        assert row["phrase_link"] > 0
        assert row["score"] < hits[0]["score"]
        assert row["score"] == pytest.approx(row["relevance"] * row["effective_score"], abs=1e-6)
    assert hits[:3] == engine.context_search(QUERY, k=3, **args)

    # A future bridge is invisible. The original, visible one is now expired.
    engine.add_item(TEXTS[1] + " Next season.", owner="demo", project="museum",
                    now=now, valid_from=(now + timedelta(days=5)).isoformat())
    with engine._db() as conn:
        conn.execute("UPDATE items SET valid_until=? WHERE id=?", (now.isoformat(), ids[1]))
    later = engine.context_search(QUERY, as_of=now + timedelta(days=1), **args)
    assert ids[1] not in {r["id"] for r in later}
    assert not any("phrase_link" in row for row in later)


def _candidate(i, **changes):
    row = dict(id=str(i), text=TEXTS[i], status="active", sensitivity="normal", level="semantic",
               owner="demo", project="museum", scope="project:museum", suppressed=False,
               open_conflict=False, harmful_count=0, lexical=1.0, effective_score=0.5, score=1/(i+2))
    return {**row, **changes}


@pytest.mark.parametrize("changes", [
    {"owner": "other"}, {"project": ""}, {"scope": "session:other"}, {"level": "episodic"},
    {"status": "anti_pattern"}, {"sensitivity": "secret"}, {"open_conflict": True},
    {"suppressed": True}, {"harmful_count": 1}, {"effective_score": -1},
    {"text": "Harbour Hotels uses the Beacon Workshop."},
])
def test_no_cross_scope_or_unsafe_chain(changes):
    rows = [_candidate(i) for i in range(3)]
    assert engine._phrase_chain(rows, QUERY)
    rows[1].update(changes)
    assert not engine._phrase_chain(rows, QUERY)


def test_ambiguous_alternatives_and_direct_answers_keep_their_order():
    rows = [_candidate(i) for i in range(3)]
    for alternative in (
        "Harbour Museum also relies on Beacon Workshop for cleaning.",
        "Olive repairs the equipment at Beacon Workshop.",
        "Zoe repairs the visitor centre exhibits.",
    ):
        assert not engine._phrase_chain([*rows, _candidate(3, text=alternative)], QUERY)
    assert not engine._phrase_chain(rows, QUERY + " tools.py")
    assert not engine._phrase_chain(rows, QUERY + " ERR_NO_FILE")
    assert not engine._phrase_chain(rows, "Who repairs clocks?")
    assert not engine._phrase_chain([dict(row, level="procedural") for row in rows], QUERY)
    rows[1]["score"] = rows[0]["score"]
    assert not engine._phrase_chain(rows, QUERY)


def test_dated_spanish_probes_recover_every_required_fact():
    report = memory_recall.run_sessions()
    assert report["complete"]["3"] == len(report["cases"])
    assert report["leaks"] == 0
