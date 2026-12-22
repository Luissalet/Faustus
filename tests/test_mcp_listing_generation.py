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


def test_the_listing_is_made_once_and_given_in_copies(manager, monkeypatch):
    made = []
    real = McpManager._tool_rows
    monkeypatch.setattr(McpManager, "_tool_rows", staticmethod(lambda *a: made.append(a[0]) or real(*a)))
    first = manager.get_all_tools()
    first[0]["name"] = "changed by whoever asked"
    again = manager.get_all_tools()
    assert sorted(made) == ["kitchen", "papers"] and again[0]["name"] == "kitchen_list"
    off = {row["name"] for row in manager.get_all_tools({"kitchen": {"kitchen_add"}}) if row["is_disabled"]}
    assert off == {"kitchen_add"} and sorted(made) == ["kitchen", "kitchen", "papers"]
    manager._tools["papers"] = manager._tools["papers"][:1]
    assert [r["name"] for r in manager.get_all_tools() if r["server_id"] == "papers"] == ["papers_list"]


def test_a_module_that_was_renamed_keeps_its_former_names_in_the_listing(manager):
    manager._tools["papers"] = [{**tool(f"{prefix}_{verb}", what="string"), "description": f"Do {verb}"}
                                for prefix in ("pdf", "oldpdf") for verb in ("move", "cut", "join")]
    rows = {row["name"]: row for row in manager.get_all_tools() if row["server_id"] == "papers"}
    assert set(rows) == {"pdf_move", "pdf_cut", "pdf_join"} and rows["pdf_cut"]["former_names"]
    aliases = {row["name"] for row in manager.get_all_tools(include_aliases=True) if row.get("alias_of")}
    assert aliases == {"oldpdf_move", "oldpdf_cut", "oldpdf_join"}
    assert {s["function"]["name"].split("__")[-1] for s in manager.get_all_openai_schemas({}) if "papers" in s["function"]["name"]} == set(rows)


def test_git_is_asked_for_the_root_of_a_folder_once(tmp_path, monkeypatch):
    from src import git_panel
    asked = []
    monkeypatch.setattr(git_panel, "_known_tops", {})
    monkeypatch.setattr(git_panel, "repo_toplevel", lambda path: asked.append(path) or (
        str(tmp_path / "repo") if (tmp_path / "repo" / ".git").exists() and str(path).startswith(str(tmp_path / "repo")) else None))
    inside = tmp_path / "repo" / "src"
    inside.mkdir(parents=True)
    for _ in range(3):
        assert git_panel.known_toplevel(str(inside)) is None
    assert len(asked) == 1
    (tmp_path / "repo" / ".git").mkdir()                         # it becomes a repository
    for _ in range(3):
        assert git_panel.known_toplevel(str(inside)) == str(tmp_path / "repo")
    assert len(asked) == 2 and git_panel.known_toplevel(str(tmp_path / "missing")) is None


def test_the_encoder_reads_the_same_words_once():
    import numpy as np
    from src.tool_router import Encoder

    encoder = Encoder.__new__(Encoder)
    import threading
    from collections import OrderedDict
    encoder._lock, encoder._recent, encoder.info = threading.Lock(), OrderedDict(), {"dims": 2}
    read = []
    encoder._encode = lambda texts, normalize, batch: read.append(list(texts)) or np.asarray([[len(t), 1] for t in texts], dtype=np.float32)
    assert encoder.encode(["one", "three"]).tolist() == [[3, 1], [5, 1]]
    assert encoder.encode(["three", "seven!", "one", "seven!"]).tolist() == [[5, 1], [6, 1], [3, 1], [6, 1]]
    assert read == [["one", "three"], ["seven!"]]
    encoder.encode(["x"] * 9)                                     # the catalogue goes straight to the model
    assert len(read) == 3 and len(encoder._recent) == 3
