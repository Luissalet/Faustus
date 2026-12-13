"""A partial or stale summary must not replace the live conversation."""
import asyncio
import json

import pytest

from src import context_compactor as cc


@pytest.fixture
def history(monkeypatch):
    async def window(*args):
        return 4096

    monkeypatch.setattr(cc, "warm_context_length", window)
    monkeypatch.setattr(cc, "compaction_summary_mode", lambda: "model")
    monkeypatch.setattr(cc, "post_compact_reminder", lambda *a: None)
    return [
        {"role": "user", "content": "Check both datasets."},
        {"role": "assistant", "content": "Starting."},
        {"role": "user", "content": "Compare counts."},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": key, "type": "function", "function": {"name": "count", "arguments": "{}"}}
            for key in ("a", "b")
        ]},
        {"role": "tool", "content": "8", "tool_call_id": "b"},
        {"role": "tool", "content": "6", "tool_call_id": "a"},
        {"role": "assistant", "content": "Counts differ."},
        {"role": "user", "content": "Explain."},
    ]


def compact(monkeypatch, rows, summarize, state):
    monkeypatch.setattr(cc, "summarize_rows", summarize)
    return asyncio.run(cc.maybe_compact(
        None, "http://localhost", "fixture", rows, force=True, persist=False,
        compaction_state=state,
    ))


@pytest.mark.parametrize("extra", [0, 2])
@pytest.mark.parametrize("mode", ["model", "extract"])
def test_parallel_calls_stay_with_all_results(monkeypatch, history, extra, mode):
    async def summary(rows, **kwargs):
        assert rows == history[:3]
        return "Compare datasets."

    monkeypatch.setattr(cc, "compaction_summary_mode", lambda: mode)
    history.extend([{"role": "user", "content": "Continue."}] * extra)
    state = {}
    out, _, changed = compact(monkeypatch, history, summary, state)
    assert changed and state["split_point"] == 3
    assert out[1:] == history[3:]


@pytest.mark.parametrize("reason", ["tail", "pin"])
def test_integrity_keeps_a_whole_batch_even_for_a_single_pinned_result(monkeypatch, history, reason):
    from src.context_engine import compaction_pins

    history.insert(5, {"role": "user", "content": "Image", "metadata": {"source": "tool result: count"}})
    pins = {cc._row_fingerprint("tool", "6")} if reason == "pin" else set()
    monkeypatch.setattr(compaction_pins, "pinned_fingerprints", lambda *a: pins)
    out, refs = cc.compact_with_integrity(history, keep_recent=3 if reason == "tail" else 2)
    assert refs
    assert out[1:] == history[3:]


@pytest.mark.parametrize("case", ["empty", "replace", "edit", "append", "error_after_edit"])
def test_discard_invalid_summary(monkeypatch, history, case):
    async def summary(*args, **kwargs):
        if case == "empty":
            return "   "
        if case == "replace":
            history[0] = {"role": "user", "content": "Wait."}
        if case == "edit":
            history[0]["content"] = "Revised request."
        if case in {"append", "error_after_edit"}:
            history.append({"role": "user", "content": "One more dataset."})
        if case == "error_after_edit":
            raise OSError("Unavailable")
        return "Old summary."

    state = {}
    out, _, changed = compact(monkeypatch, history, summary, state)
    assert not changed and out == history and state == {}


def test_summary_counts_match_the_prompt_and_mcp_omits_text(monkeypatch, history):
    pytest.importorskip("mcp")
    from mcp_servers import context_engine_server as server
    from src.context_engine import compaction_pins

    async def summary(*args, **kwargs):
        return "Internal details."

    monkeypatch.setattr(cc, "summarize_rows", summary)
    monkeypatch.setattr(cc, "estimate_tokens_for", lambda rows, model: len(rows) * 7 if model == "fixture" else 0)
    monkeypatch.setattr(cc, "post_compact_reminder", lambda *a: {"role": "system", "content": "Reminder"})
    out, _, changed = asyncio.run(cc.maybe_compact(
        {"id": "boundary"}, "http://localhost", "fixture", history,
        owner="alice", force=True, persist=False,
    ))
    assert changed
    event = compaction_pins.last_event("alice", "boundary")
    assert event["tokens_before"] == len(history) * 7
    assert event["tokens_after"] == len(out) * 7 > 0
    result = server._tool_prompt_audit("alice", {"session_id": "boundary"})[0].text
    assert json.loads(result)["last_compaction"]["tokens_after"] == event["tokens_after"]
    assert "Internal details" not in result and "marker_text" not in result
    other = server._tool_prompt_audit("bob", {"session_id": "boundary"})[0].text
    assert json.loads(other)["last_compaction"] is None
