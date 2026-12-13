"""One score and one decay for instincts and fix memory.

`src.instincts.decayed` is the shared curve; `fix_memory.standing` starts a
past fix at its outcome's confidence and decays it with that curve, and
`fix_memory.recall` weighs relevance by it.
"""
from __future__ import annotations

import time

import pytest

from src import fix_memory, instincts

WEEK = 7 * 86400


def test_effective_confidence_is_the_shared_curve():
    now = time.time()
    item = {"confidence": 0.7, "last_observed": now - 10 * WEEK}
    assert instincts.effective_confidence(item, now) == pytest.approx(instincts.decayed(0.7, now - 10 * WEEK, now))
    assert instincts.effective_confidence(item, now) == pytest.approx(0.5)


def test_decayed_clamps_and_treats_missing_time_as_now():
    now = time.time()
    assert instincts.decayed(0.99, now, now) == instincts.CONFIDENCE_CEILING
    assert instincts.decayed(0.5, now - 500 * WEEK, now) == instincts.CONFIDENCE_FLOOR
    assert instincts.decayed(0.5, None, now) == pytest.approx(0.5)
    assert instincts.decayed(0.5, "not a time", now) == pytest.approx(0.5)


def test_standing_starts_from_outcome_and_decays_like_an_instinct():
    now = time.time()
    fresh_fixed = {"outcome": "fixed", "ts": now}
    old_fixed = {"outcome": "fixed", "ts": now - 20 * WEEK}
    partial = {"outcome": "partial", "ts": now}
    assert fix_memory.standing(fresh_fixed, now) == pytest.approx(0.85)
    assert fix_memory.standing(old_fixed, now) == pytest.approx(instincts.decayed(0.85, now - 20 * WEEK, now))
    assert fix_memory.standing(partial, now) < fix_memory.standing({"outcome": "unverified", "ts": now}, now)


def test_recall_ranks_a_stale_partial_fix_below_a_fresh_verified_one(tmp_path, monkeypatch):
    monkeypatch.setattr(fix_memory, "DATA_DIR", str(tmp_path), raising=False)
    now = time.time()
    common = {"project": "p", "files": ["a.py"], "symbols": [], "errors": [], "tests": None, "tags": []}
    old = dict(common, id="fix-old", ts=now - 30 * WEEK, task="prueba parser crash on empty input",
               solution="guard empty input", outcome="partial")
    new = dict(common, id="fix-new", ts=now - WEEK, task="prueba parser crash on empty input again",
               solution="return early on empty input", outcome="fixed")
    fix_memory._save_entries("owner", "p", [old, new])
    got = fix_memory.recall("owner", "p", "parser crash on empty input", k=2)
    assert [g["id"] for g in got] == ["fix-new", "fix-old"]
    for g in got:
        assert g["score"] == pytest.approx(g["relevance"] * g["standing"], abs=1e-4)
    assert got[1]["standing"] < got[0]["standing"]
