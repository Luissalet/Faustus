"""A family app hears which conversation makes each call: its proposals and its undo go by conversation."""
import asyncio
from types import SimpleNamespace

from src.mcp_manager import McpManager, calls_of


class Session:
    def __init__(self):
        self.seen = []

    async def call_tool(self, name, arguments=None, read_timeout_seconds=None, progress_callback=None, *, meta=None):
        self.seen.append(meta)
        return SimpleNamespace(content=[SimpleNamespace(text="{}")], isError=False)


class OldSession(Session):
    async def call_tool(self, name, arguments=None):  # noqa: D102 - an SDK that cannot say it
        self.seen.append("called")
        return SimpleNamespace(content=[SimpleNamespace(text="{}")], isError=False)


def _call(monkeypatch, session, conversation, family=True):
    manager = McpManager()
    manager._sessions["srv"] = session
    manager._connections["srv"] = {"status": "connected", "name": "App"}
    manager._tools["srv"] = [{"name": "note_add", "description": "", "input_schema": {"type": "object"}}]
    monkeypatch.setattr(McpManager, "_is_family", lambda self, _sid: family)
    monkeypatch.setattr(McpManager, "_stdio_owner_alive", lambda self, _sid: True)

    async def go():
        with calls_of(conversation):
            return await manager._call_tool_once("mcp__srv__note_add", {})

    return asyncio.run(go())


def test_each_conversation_is_said_to_the_family(monkeypatch):
    session = Session()
    for talk in ("talk-1", "talk-2", ""):
        assert _call(monkeypatch, session, talk).get("exit_code") in (0, None)
    assert [m and m.get("hoard/session") for m in session.seen] == ["talk-1", "talk-2", None]
    assert session.seen[0]["hoard/agent"] == "faustus"


def test_a_server_outside_the_family_hears_nothing(monkeypatch):
    session = Session()
    _call(monkeypatch, session, "talk-1", family=False)
    assert session.seen == [None]


def test_a_client_that_cannot_say_it_still_calls(monkeypatch):
    session = OldSession()
    _call(monkeypatch, session, "talk-1")
    assert session.seen == ["called"]
