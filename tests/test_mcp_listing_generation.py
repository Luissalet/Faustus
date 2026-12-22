"""What the connectors offer is worked out again only when it changes.

Every turn closes its chat's browser, most often one that was never opened.
That moved the manager's generation, and with thousands of tools connected the
next turn spent three seconds remaking what is kept from the listing."""
import asyncio

import pytest

from src import mcp_family
from src.mcp_manager import BROWSER_MCP_SERVER_ID, McpManager

CHAT = f"{BROWSER_MCP_SERVER_ID}:owner:chat"


def tool(name, **properties):
    return {"name": name, "description": f"What {name} does", "input_schema": {
        "type": "object", "properties": {k: {"type": v} for k, v in properties.items()}}}


@pytest.fixture
def manager():
    m = McpManager()
    for sid in ("kitchen", "papers"):
        m._tools[sid] = [tool(f"{sid}_{verb}", what="string") for verb in ("list", "add", "drop")]
        m._connections[sid] = {"status": "connected", "name": sid.title()}
    return m


def test_closing_a_server_that_was_not_there_changes_nothing(manager):
    before = manager._generation
    asyncio.run(manager.disconnect_server(CHAT))
    asyncio.run(manager.disconnect_server("nobody"))
    assert manager._generation == before
    asyncio.run(manager.disconnect_server("papers"))
    assert manager._generation == before + 1 and "papers" not in manager._tools


def test_the_browser_of_a_chat_comes_and_goes_without_touching_the_listing(manager, monkeypatch):
    async def connected(server_id, name, *args, **kwargs):
        manager._tools[server_id] = [tool("browser_navigate", url="string")]
        manager._connections[server_id] = {"status": "connected", "name": name}
        return True
    monkeypatch.setattr(manager, "_connect_stdio", connected)
    before, book = manager._generation, manager.alias_book()
    text = manager.get_tool_descriptions_for_prompt({})
    assert asyncio.run(manager.connect_server(CHAT, "Browser", "stdio", command="x"))
    assert manager._generation == before and manager.alias_book() is book
    assert manager.get_tool_descriptions_for_prompt({}) is text and CHAT not in text
    asyncio.run(manager.disconnect_server(CHAT))
    assert manager._generation == before and CHAT not in manager._tools
    assert asyncio.run(manager.connect_server("third", "Third", "stdio", command="x"))
    assert manager._generation == before + 1


def test_the_aliases_are_made_again_only_from_something_else(manager, monkeypatch):
    built = []
    real = mcp_family.build
    monkeypatch.setattr(mcp_family, "build", lambda *a, **k: built.append(1) or real(*a, **k))
    book = manager.alias_book()
    manager._generation += 1
    assert manager.alias_book() is book and len(built) == 1
    manager._tools["papers"] = [tool("papers_list", what="string")]
    assert manager.alias_book() is not book and len(built) == 2
    manager._connections["papers"]["name"] = "Archive"
    manager.alias_book()
    assert len(built) == 3


def test_the_shape_of_a_schema_is_worked_out_once(monkeypatch):
    done = []
    real = mcp_family._shape
    monkeypatch.setattr(mcp_family, "_shape", lambda s: done.append(1) or real(s))
    one, same = tool("a", x="string")["input_schema"], tool("a", x="string")["input_schema"]
    assert mcp_family.shape(one) == mcp_family.shape(one) == mcp_family.shape(same)
    assert len(done) == 2 and mcp_family.shape(None) == mcp_family.shape({}) != mcp_family.shape(one)
