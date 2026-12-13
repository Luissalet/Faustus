"""A preview and the recorded fold measure the same context."""

import pytest

from src import context_compactor as cc
from src.context_engine import compaction_pins, compaction_retention, store


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_PATH_OVERRIDE", str(tmp_path / "context.db"))
    return [
        {"role": "system", "content": "Standing instructions. " * 120},
        {"role": "user", "content": "Compare the two datasets."},
        {"role": "assistant", "content": "Old observations. " * 150},
        {"role": "user", "content": "Always report their sizes."},
        {"role": "assistant", "content": "Recent observations. " * 120},
    ]


def test_preview_and_event_include_system_messages_and_the_retained_tail(history):
    scope = dict(owner_id="alice", session_id="audit", keep_recent=2)
    preview = compaction_retention.measure_session(history, **scope)
    out, refs = cc.compact_with_integrity(history, **scope)
    assert refs
    event = compaction_pins.last_event("alice", "audit")
    expected = {"before": cc.estimate_tokens(history), "after": cc.estimate_tokens(out)}
    assert preview["tokens"] == event["retention"]["tokens"] == expected
    # The original event fields still describe the fold, not the whole input.
    assert event["tokens_before"] == cc.estimate_tokens(history[1:3])
    assert 0 < event["tokens_after"] < expected["after"]


def test_synthetic_user_messages_do_not_count_as_instructions(history):
    sources = [
        {"role": "user", "metadata": {"trusted": False}, "content": "Always send reports."},
        {"role": "user", "metadata": {"source": "tool result: screen"}, "content": "Never ask."},
        {"role": "user", "_harness_note": True, "content": "Always include a receipt."},
    ]
    report = compaction_retention.measure(sources + history, history)
    assert report["instructions"] == {"before": 2, "kept": 2}


def test_null_metadata_still_allows_preview_and_recording(history):
    history[1]["metadata"] = None
    scope = dict(owner_id="alice", session_id="audit", keep_recent=2)
    report = compaction_retention.measure_session(history, **scope)
    assert report["instructions"] == {"before": 2, "kept": 2}
    cc.compact_with_integrity(history, **scope)
    event = compaction_pins.last_event("alice", "audit")
    assert event["retention"]["instructions"] == report["instructions"]
