"""One entry per tool in the catalogue: folded apps, tools every app carries,
kept definitions and the connectors family apps get on their own."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src import mcp_family, mcp_saved_tools
from src.mcp_manager import McpManager


def tool(name, description="Does it.", required=(), **params):
    schema = {"type": "object", "properties": params}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "input_schema": schema, "annotations": None}


TEXT = {"type": "string"}
INT = {"type": "integer"}


# --- which tool is which ------------------------------------------------------

def test_same_name_is_not_enough():
    old = [tool("model_compare", "Compare two builds of a map model.", ["model_id"], model_id=TEXT)]
    host = [tool("model_compare", "Compare two files of the library.", ["model_a"], model_a=INT),
            tool("gulliver_model_compare", "Compare two builds of a map model.", ["model_id"], model_id=TEXT)]
    assert mcp_family.match_tools(old, host, ["gulliver"]) == {"model_compare": "gulliver_model_compare"}
    assert mcp_family.match_tools(old, host[:1], ["gulliver"]) == {}


def test_a_tool_without_parameters_needs_the_same_words():
    old = [tool("settings_get", "Judges, quiet hours and route policy of the bench.")]
    host = [tool("settings_get", "Training folders and publishing account.")]
    assert mcp_family.match_tools(old, host) == {}
    assert mcp_family.match_tools(old, [tool("settings_get", "Settings of the bench: judges, quiet hours, route policy.")])


def test_a_host_that_takes_more_still_counts_and_one_that_takes_less_does_not():
    old = [tool("set_module", "Switch a module on or off.", ["module"], module={"type": "string", "enum": ["a", "b"]})]
    wider = [tool("set_module", "Switch a module on or off.", ["module"],
                  module={"type": "string", "enum": ["a", "b", "c"]}, note=TEXT)]
    narrower = [tool("set_module", "Switch a module on or off.", ["module"], module={"type": "string", "enum": ["a"]})]
    stricter = [tool("set_module", "Switch a module on or off.", ["module", "note"],
                     module={"type": "string", "enum": ["a", "b"]}, note=TEXT)]
    assert mcp_family.match_tools(old, wider) == {"set_module": "set_module"}
    assert mcp_family.match_tools(old, narrower) == {}
    assert mcp_family.match_tools(old, stricter) == {}


def test_parameters_called_like_prose_keys_are_compared():
    titled, described = ({"type": "object", "properties": {name: TEXT}} for name in ("title", "description"))
    assert mcp_family.shape(titled) != mcp_family.shape(described)


# --- the manager ----------------------------------------------------------------

def plugin(name, absorbed_by=None):
    family = {"absorbed_by": absorbed_by} if absorbed_by else {}
    return SimpleNamespace(name=name, family=family)


@pytest.fixture
def manager(monkeypatch, tmp_path):
    from src import connector_sidecar, plugins, tool_utils

    monkeypatch.setattr(mcp_saved_tools, "DATA_DIR", str(tmp_path))
    mcp_saved_tools._written.clear()
    monkeypatch.setattr(connector_sidecar, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(plugins, "load_plugins", lambda: {
        "writer": plugin("Writer's Hoard"),
        "borges": plugin("Borges's Hoard · Writer's Hoard", {"id": "writer", "module": "borges"}),
        "kafka": plugin("Kafka's Hoard"), "cicero": plugin("Cicero's Hoard"),
    })
    m = McpManager()
    monkeypatch.setattr(m, "_is_configured", lambda sid: True)
    monkeypatch.setattr(tool_utils, "get_mcp_manager", lambda: m)

    def add(sid, name, *tools, status="connected"):
        m._tools[sid] = list(tools)
        m._connections[sid] = {"status": status, "name": name, "tool_count": len(tools)}
        m._generation += 1
    m.add = add
    add("w1", "Writer's Hoard", tool("wh_open", "Open a project.", ["id"], id=TEXT),
        tool("library_search", "Search the library.", ["query"], query=TEXT))
    add("b1", "Borges's Hoard", tool("library_search", "Search the library.", ["query"], query=TEXT),
        tool("borges_only", "Only here.", ["x"], x=INT))
    return m


def names(m):
    return {t["qualified_name"] for t in m.get_all_tools()}


def test_a_folded_tool_is_listed_once_and_its_old_name_answers(manager):
    assert names(manager) == {"mcp__w1__wh_open", "mcp__w1__library_search", "mcp__b1__borges_only"}
    offered = {s["function"]["name"] for s in manager.get_all_openai_schemas()}
    assert offered == names(manager)
    row = next(t for t in manager.get_all_tools() if t["name"] == "library_search")
    assert row["former_names"] == ["Borges's Hoard"] and mcp_family.served_as(row, "borges")
    aliases = [t for t in manager.get_all_tools(include_aliases=True) if t.get("alias_of")]
    assert [(t["qualified_name"], t["alias_of"]) for t in aliases] == [
        ("mcp__b1__library_search", "mcp__w1__library_search")]

    called = []

    async def once(name, args):
        called.append((name, args))
        return {"stdout": "ok", "exit_code": 0}
    manager._call_tool_once = once
    asyncio.run(manager.call_tool("mcp__b1__library_search", {"query": "x"}))
    asyncio.run(manager.call_tool("mcp__b1__borges_only", {"x": 1}))
    assert called == [("mcp__w1__library_search", {"query": "x"}), ("mcp__b1__borges_only", {"x": 1})]


def test_the_old_connector_serves_when_the_host_is_not_there(manager):
    manager._tools.pop("w1"), manager._connections.pop("w1")
    manager._generation += 1
    assert "mcp__b1__library_search" in names(manager)


def test_saved_names_reach_the_tool_everywhere(manager):
    from src import connector_policy, subagent_permissions, tool_arg_policy, tool_serve
    from src.named_tool_names import named_tools_in_request
    from src.tool_schemas import function_call_to_tool_block

    old, new = "mcp__b1__library_search", "mcp__w1__library_search"
    assert tool_serve.schema_for(old)["function"]["name"] == new
    assert tool_serve.resolve_bare_name(old) == [new]
    assert function_call_to_tool_block(old, '{"query": "x"}').tool_type == new
    assert named_tools_in_request(f"usa {old} para buscar", names(manager)) == {new}
    # An allowlist, a definition and a rule written for the old connector.
    assert connector_policy.is_tool_allowed(new, {"b1"})
    assert not connector_policy.is_tool_allowed("mcp__w1__wh_open", {"b1"})
    assert subagent_permissions.tool_name_matches("mcp__b1__*", new)
    assert not subagent_permissions.tool_name_matches("mcp__b1__*", "mcp__w1__wh_open")
    rule = [{"id": "r", "tool": old, "arg": "query", "op": "equals", "value": "x", "action": "deny"}]
    ops = tool_arg_policy.VALID_OPS
    rule[0]["op"] = "equals" if "equals" in ops else next(o for o in ops if o in ("eq", "=="))
    assert bool(tool_arg_policy.evaluate_rules(new, {"query": "x"}, rule)) == bool(
        tool_arg_policy.evaluate_rules(old, {"query": "x"}, rule))


def test_tools_every_app_carries_are_listed_once_with_the_app_as_argument(manager):
    for sid, name in (("k1", "Kafka's Hoard"), ("c1", "Cicero's Hoard")):
        manager.add(sid, name, {**tool("proposal_list", f"Proposals of {name}.", uri=TEXT), "x-common": "proposals"},
                    tool("own_" + sid, "Its own.", ["a"], a=TEXT))
    listed = names(manager)
    assert "mcp__family__proposal_list" in listed and not {n for n in listed if n.endswith("1__proposal_list")}
    schema = next(s["function"] for s in manager.get_all_openai_schemas()
                  if s["function"]["name"] == "mcp__family__proposal_list")
    assert schema["parameters"]["properties"]["app"]["enum"] == ["cicero", "kafka"]
    assert schema["parameters"]["required"] == ["app"]

    called = []

    async def once(name, args):
        called.append((name, args))
        return {"stdout": "ok", "exit_code": 0}
    manager._call_tool_once = once
    asyncio.run(manager.call_tool("mcp__family__proposal_list", {"app": "Kafka's Hoard"}))
    asyncio.run(manager.call_tool("mcp__family__proposal_list", {"uri": "hoard://cicero/deck/1"}))
    asyncio.run(manager.call_tool("mcp__c1__proposal_list", {}))
    assert called == [("mcp__k1__proposal_list", {}),
                      ("mcp__c1__proposal_list", {"uri": "hoard://cicero/deck/1"}), ("mcp__c1__proposal_list", {})]
    lost = asyncio.run(manager.call_tool("mcp__family__proposal_list", {}))
    assert lost["exit_code"] == 1 and "cicero, kafka" in lost["error"] and len(called) == 3
    # Switched off in one app: that app is no longer a choice.
    off = manager.get_all_openai_schemas({"k1": {"proposal_list"}})
    only = next(s["function"] for s in off if s["function"]["name"] == "mcp__family__proposal_list")
    assert only["parameters"]["properties"]["app"]["enum"] == ["cicero"]
    assert mcp_family.routed_call("mcp__family__proposal_list", '{"app": "kafka"}') == ("mcp__k1__proposal_list", "{}")


# --- kept definitions -------------------------------------------------------------

def test_a_server_without_a_session_keeps_its_tools_and_connects_on_the_first_call(manager):
    kept = [tool("wh_open", "Open a project.", ["id"], id=TEXT)]
    assert mcp_saved_tools.save("w9", kept, "v1") and not mcp_saved_tools.save("w9", kept, "v1")
    assert not mcp_saved_tools.save("w9", [], "v2")
    manager.drop_saved_tools("w9")
    assert manager.note_saved_tools("w9", "Other app")
    assert "mcp__w9__wh_open" in names(manager)

    asked = []

    async def reconnect(sid, failed, **_):
        asked.append(sid)
        return False
    manager._reconnect_configured = reconnect
    out = asyncio.run(manager.call_tool("mcp__w9__wh_open", {"id": "1"}))
    assert asked == ["w9"] and out["exit_code"] == 1
    manager.drop_saved_tools("w9")
    assert "mcp__w9__wh_open" not in names(manager)


def test_a_folded_connector_gives_its_bridge_back(manager):
    mcp_saved_tools.save("b1", manager._tools["b1"], "v1")
    assert asyncio.run(manager.settle_folded_connectors()) == ["b1"]
    assert manager.get_server_status("b1")["status"] == "on_demand"
    assert names(manager) == {"mcp__w1__wh_open", "mcp__w1__library_search", "mcp__b1__borges_only"}


# --- connectors family apps get on their own ----------------------------------------

def test_installed_apps_without_a_connector_get_one():
    from src import family_connectors, plugins

    def manifest(pid, name, **family):
        return plugins.parse_manifest({
            "schema": 1, "id": pid, "name": name, "placeholders": ["X_DIR", "APP_URL"],
            "defaults": {"APP_URL": "http://127.0.0.1:5999"}, "app": {"url_default": "http://127.0.0.1:5999"},
            "mcp": {"command": "{X_DIR}/python", "args": ["{X_DIR}/mcp_server.py"], "env": {"URL": "{APP_URL}"}},
            "x-family": family})
    loaded = {"seurat": manifest("seurat", "Seurat's Hoard"), "gamerhoard": manifest("gamerhoard", "GamerHoard"),
              "ledger": manifest("ledger", "Ledger's Hoard"), "hyde": manifest("hyde", "Hyde's Hoard"),
              "nikias": manifest("nikias", "Nikias's Hoard"), "gone": manifest("gone", "Gone's Hoard"),
              "borges": manifest("borges", "Borges's Hoard · Writer", absorbed_by={"id": "writer", "module": "borges"})}
    installed = {p: {"folder": "E:/apps/" + p, "app_url": "http://127.0.0.1:6001"} for p in loaded if p != "gone"}
    steps = family_connectors.plan(
        {"g1": "GamerHoard", "l1": "Ledger's Hoard"},
        [{"preset_id": "ledger", "server_id": "l1"}, {"preset_id": "nikias", "server_id": "removed"}],
        loaded, installed, ["hyde"])
    by = {s["preset_id"]: s for s in steps}
    assert {p: s["do"] for p, s in by.items()} == {"seurat": "add", "gamerhoard": "link", "hyde": "skip", "nikias": "skip"}
    assert by["seurat"]["args"] == ["E:/apps/seurat/mcp_server.py"]
    assert by["seurat"]["env"] == {"URL": "http://127.0.0.1:6001"} and by["seurat"]["name"] == "Seurat's Hoard"


def test_node_beside_the_install_is_put_on_path(monkeypatch, tmp_path):
    import os
    import shutil
    from src import builtin_mcp, node_runtime

    folder = tmp_path / "node" / "bin"
    folder.mkdir(parents=True)
    for exe in ("node", "npx"):
        (folder / exe).write_text("#!/bin/sh\n")
        (folder / exe).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(node_runtime, "candidates", lambda: [str(folder / "node")])
    if os.name == "nt":
        pytest.skip("POSIX layout")
    assert builtin_mcp._find_npx() == str(folder / "npx")
    assert shutil.which("node") == str(folder / "node")


def test_a_module_that_changed_its_prefix_is_listed_once():
    pairs = [tool(f"{prefix}_{act}", f"Page {act}.", ["page"], page=INT)
             for act in ("move", "delete", "rotate") for prefix in ("printcraft", "pdf")]
    assert mcp_family.renamed_twins(pairs) == {f"printcraft_{a}": f"pdf_{a}" for a in ("move", "delete", "rotate")}
    assert mcp_family.renamed_twins(pairs[:4]) == {}


def test_an_app_that_never_answered_is_listed_from_the_shipped_definitions(manager, monkeypatch):
    monkeypatch.setattr(manager, "_family_preset", lambda sid: "seurat" if sid == "s1" else "")
    assert manager.note_saved_tools("s1", "Seurat's Hoard") and not manager.note_saved_tools("s2", "Unknown")
    assert "mcp__s1__model_create" in names(manager)


@pytest.mark.parametrize("text, closed", [
    ("hermes_unavailable: start Hermes's Hoard explicitly from Hoard Hub.", True),
    ('{"error": "refused", "code": "hermes_unavailable"}', True),
    ("Hermes's Hoard is not running. Start it from Faustus (Apps)", True),
    ("voice_unavailable: no voice model is loaded", False),
])
def test_a_closed_app_is_told_from_a_tool_that_failed(text, closed):
    from src.mcp_manager import _says_own_app_closed
    assert _says_own_app_closed({"exit_code": 1, "stderr": text}, "hermes", "Hermes's Hoard") is closed
    assert not _says_own_app_closed({"exit_code": 0, "stdout": text}, "hermes", "Hermes's Hoard")


def test_a_closed_app_is_opened_and_asked_again(manager, monkeypatch):
    answers = [{"exit_code": 1, "stderr": "writer_unavailable: closed"}, {"exit_code": 0, "stdout": "ok"}]
    opened = []

    async def once(name, args):
        return answers.pop(0)

    async def closed(pid):
        return True

    async def start(sid, name):
        opened.append(name)
        return True
    manager._call_tool_once = once
    monkeypatch.setattr(manager, "_family_preset", lambda sid: "writer")
    monkeypatch.setattr(manager, "_family_app_closed", closed)
    monkeypatch.setattr(manager, "_start_closed_app", start)
    out = asyncio.run(manager.call_tool("mcp__w1__wh_open", {"id": "1"}))
    assert out["stdout"] == "ok" and out["auto_started_app"] == "Writer's Hoard" and opened == ["Writer's Hoard"]


def test_a_folded_app_is_still_found_by_its_name(manager):
    from src import tool_serve
    assert "mcp__w1__library_search" in tool_serve._explicit_mcp_hits("busca en Borges")
    assert tool_serve._explicit_mcp_hits("find a writer for the magazine") == []
    assert tool_serve._current_category("mcp:b1") == "mcp:w1"
    assert manager.app_servers()["borges"] == "w1"


def test_the_offered_schema_drops_only_what_says_nothing():
    from src.mcp_manager import offered_tool_schema
    schema = {"type": "object", "title": "SlideArgs", "required": ["title"], "properties": {
        "title": {"type": "string", "title": "Title", "description": "Heading."},
        "size": {"anyOf": [{"type": "integer", "maximum": 96}, {"type": "null"}], "default": None, "title": "Size"},
        "keep": {"anyOf": [{"type": "integer"}, {"type": "null"}], "description": "null clears it"},
        "ref": {"anyOf": [{"$ref": "#/$defs/title"}, {"type": "null"}], "default": None}},
        "$defs": {"title": {"title": "Title", "type": "object", "properties": {}}}}
    before = json.dumps(schema)
    assert offered_tool_schema(schema) == {"type": "object", "required": ["title"], "properties": {
        "title": {"type": "string", "description": "Heading."},
        "size": {"type": "integer", "maximum": 96},
        "keep": {"anyOf": [{"type": "integer"}, {"type": "null"}], "description": "null clears it"},
        "ref": {"anyOf": [{"$ref": "#/$defs/title"}, {"type": "null"}], "default": None}},
        "$defs": {"title": {"type": "object", "properties": {}}}}
    assert json.dumps(schema) == before


def test_a_closed_family_app_is_not_counted_as_a_failing_server(manager, monkeypatch):
    from src import connector_relay, safe_mode

    async def relay(*_):
        raise RuntimeError("MCP bridge exited before responding")
    counted = []
    monkeypatch.setattr(connector_relay, "for_server", relay)
    monkeypatch.setattr(safe_mode, "record_mcp_connection", lambda sid, status: counted.append(sid))
    monkeypatch.setattr(manager, "_family_preset", lambda sid: "seurat" if sid == "s1" else "")
    manager.note_saved_tools("s1", "Seurat's Hoard")
    for sid in ("s1", "other"):
        assert not asyncio.run(manager.connect_server(sid, sid, "stdio", command="python"))
    assert counted == ["other"]
