"""Client ids for sends and steers are optional, additive fields.

A send's ``client_message_id`` is kept in the saved user message's metadata and
a steer's ``client_steer_id`` travels from ``POST /api/chat/steer`` to the run's
steer queue and the ``steer`` stream event. Without an id every shape is the
one older clients already get.
"""
import asyncio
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