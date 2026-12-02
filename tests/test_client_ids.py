"""Client ids for sends and steers are optional, additive fields.

A send's ``client_message_id`` is kept in the saved user message's metadata and
a steer's ``client_steer_id`` travels from ``POST /api/chat/steer`` to the run's
steer queue and the ``steer`` stream event. Without an id every shape is the
one older clients already get.
"""
import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import agent_runs
from tests.test_steer_routes import _Req, _start_run, routes, _isolated_runs  # noqa: F401


def _added(meta_attachments=None, **kwargs):
    from routes.chat_helpers import add_user_message
    saved = []
    sess = SimpleNamespace(add_message=saved.append)
    handler = SimpleNamespace(update_session_name_if_needed=lambda *a, **kw: None)
    pre = SimpleNamespace(attachment_meta=meta_attachments, user_content="hello", text_for_context="hello")
    add_user_message(sess, handler, pre, **kwargs)
    return saved


def test_send_id_is_saved_in_the_user_message_metadata():
    assert _added(client_message_id="cid-1")[0].metadata == {"client_message_id": "cid-1"}
    with_files = _added([{"id": "u1"}], client_message_id="cid-2")[0].metadata
    assert with_files == {"attachments": [{"id": "u1"}], "client_message_id": "cid-2"}


def test_without_a_send_id_the_metadata_is_unchanged():
    assert _added()[0].metadata in (None, {})
    assert _added([{"id": "u1"}])[0].metadata == {"attachments": [{"id": "u1"}]}
    assert _added(incognito=True, client_message_id="cid-3") == []


@pytest.mark.asyncio
async def test_steer_id_reaches_the_run_queue(routes):
    steer = routes("/api/chat/steer/{session_id}", "POST")
    run = await _start_run("ids1")
    await steer(_Req(body={"text": "check the logs", "client_steer_id": "st-1"}, run_id=run.run_id), "ids1")
    await steer(_Req(body={"text": "check the logs"}, run_id=run.run_id), "ids1")
    assert agent_runs.take_steers("ids1") == [
        {"text": "check the logs", "source": "user", "client_steer_id": "st-1"},
        {"text": "check the logs", "source": "user"},
    ]
    run.task.cancel()
    await asyncio.gather(run.task, return_exceptions=True)


def test_steer_event_carries_the_id_only_when_given():
    from src.agent_loop import _apply_steers_to_messages
    messages = []
    _, _, _, _, _ = _apply_steers_to_messages(messages, [
        {"text": "same words", "source": "user", "client_steer_id": "st-1"},
        {"text": "same words", "source": "user"},
    ])
    events = _apply_steers_to_messages([], [
        {"text": "same words", "source": "user", "client_steer_id": "st-1"},
        {"text": "same words", "source": "user"},
    ])[0]
    assert events[0]["client_steer_id"] == "st-1"
    assert "client_steer_id" not in events[1]
    assert [m["content"] for m in messages] == ["same words", "same words"]
    assert all("client_steer_id" not in m for m in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("incognito", [True, False])
async def test_chat_steer_id_respects_run_journal_privacy(tmp_path, monkeypatch, incognito):
    from routes import chat_routes

    # Run the route's non-agent SSE producer without a model, then send its
    # actual frames through the detached run's publisher and JSONL writer.
    path = Path(chat_routes.__file__)
    source = ast.parse(path.read_text(encoding="utf-8"))
    loop, = (
        node for node in ast.walk(source)
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Name)
        and node.iter.id == "_live_steers"
    )
    producer = ast.parse("async def produce():\n    pass")
    producer.body[0].body = [loop]
    saved = []
    scope = {
        "json": json, "agent_runs": agent_runs, "ChatMessage": chat_routes.ChatMessage,
        "sess": SimpleNamespace(add_message=saved.append), "messages": [], "incognito": incognito,
        "_live_steers": [{"text": "synthetic instruction", "client_steer_id": "journal-probe"}],
    }
    exec(compile(producer, str(path), "exec"), scope)

    journal = tmp_path / "run.jsonl"
    monkeypatch.setattr(agent_runs, "_run_log_path", lambda *args: str(journal))
    monkeypatch.setattr(agent_runs, "persistence_enabled", lambda: True)

    async def drain(sid, run, stream, previous, initial_wait):
        async for event in stream:
            agent_runs._publish(run, event)
        run.log.finish("done")

    monkeypatch.setattr(agent_runs, "_drain", drain)
    run = agent_runs.start("journal-probe", scope["produce"]())
    await run.task

    assert len(saved) == (0 if incognito else 1)
    wire, = run.buffer
    assert json.loads(wire.removeprefix("data: "))["client_steer_id"] == "journal-probe"
    records = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
    frame, = (json.loads(record["ev"].removeprefix("data: ")) for record in records if "ev" in record)
    assert frame["text"] == "synthetic instruction"
    assert frame.get("client_steer_id") == (None if incognito else "journal-probe")
