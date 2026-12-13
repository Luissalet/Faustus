"""What a compaction keeps is measured: instructions, citations, tool exchanges, orphans, tokens and time."""
from src import context_compactor as cc
from src.context_engine import compaction_pins, compaction_retention, store


def _trace(batches: int = 6) -> list:
    messages = [{"role": "system", "content": "You are a test assistant (prueba)."},
                {"role": "user", "content": "Build the invented widget report. Never delete files in the prueba folder."}]
    for n in range(batches):
        messages.append({"role": "user", "content": f"Batch {n}: always cite https://example.org/widget/{n} in the answer."})
        messages.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": f"call_{n}_a", "type": "function", "function": {"name": "read_file", "arguments": f'{{"path": "docs/widget_{n}.md"}}'}},
            {"id": f"call_{n}_b", "type": "function", "function": {"name": "web_fetch", "arguments": f'{{"url": "https://example.org/widget/{n}"}}'}},
        ]})
        messages.append({"role": "tool", "tool_call_id": f"call_{n}_a", "content": f"widget {n} notes"})
        messages.append({"role": "tool", "tool_call_id": f"call_{n}_b", "content": f"widget {n} page"})
        messages.append({"role": "assistant", "content": f"Batch {n} done, see https://example.org/widget/{n}."})
    messages.append({"role": "user", "content": "Now summarise everything."})
    return messages


def test_measure_counts_what_survives_and_never_returns_text():
    before = _trace()
    report = compaction_retention.measure(before, before, tokens_before=10, tokens_after=10, ms=1.5)
    assert report["tool_pairs"] == {"before": 12, "kept": 12} and report["orphans"] == {"before": 0, "after": 0}
    assert report["instructions"]["before"] == report["instructions"]["kept"] >= 2
    assert report["citations"]["before"] == report["citations"]["kept"] >= 6
    assert report["ms"] == 1.5
    assert "example.org" not in repr(report) and "Never delete" not in repr(report)

    cut = [m for m in before if m.get("tool_call_id") != "call_0_b"]
    assert compaction_retention.measure(before, cut)["orphans"]["after"] == 1


def test_deterministic_fold_records_retention_and_measuring_records_nothing(tmp_path):
    store.use_path(str(tmp_path / "ctx.sqlite3"))
    try:
        messages = _trace()
        report = compaction_retention.measure_session(messages, keep_recent=4, owner_id="prueba", session_id="s-prueba")
        assert report["folded"] and report["messages"]["after"] < report["messages"]["before"]
        assert report["orphans"]["after"] == 0
        assert report["instructions"]["kept"] == report["instructions"]["before"]
        assert report["citations"]["kept"] == report["citations"]["before"]
        assert report["tool_pairs"]["kept"] < report["tool_pairs"]["before"]
        assert compaction_pins.last_event("prueba", "s-prueba") is None   # a measurement leaves no event

        cc.compact_with_integrity(messages, owner_id="prueba", session_id="s-prueba", keep_recent=4)
        event = compaction_pins.last_event("prueba", "s-prueba")
        kept = event["retention"]
        assert kept["tool_pairs"] == report["tool_pairs"] and kept["instructions"] == report["instructions"]
        assert kept["tokens"] == report["tokens"] and kept["tokens"]["before"] > kept["tokens"]["after"] > 0 and "ms" in kept
    finally:
        store.use_path(None)


def test_a_failed_measurement_still_records_the_compaction(tmp_path, monkeypatch):
    store.use_path(str(tmp_path / "ctx.sqlite3"))
    try:
        def broken(*args, **kwargs):
            raise RuntimeError("prueba")
        monkeypatch.setattr(compaction_retention, "measure", broken)
        cc.compact_with_integrity(_trace(), owner_id="prueba", session_id="s-fallo", keep_recent=4)
        event = compaction_pins.last_event("prueba", "s-fallo")
        assert event is not None and event["folded_count"] > 0 and event["retention"] is None
    finally:
        store.use_path(None)
