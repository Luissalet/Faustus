"""A turn from a Hoard's panel: "this" means the app's open objects, and the app's read tools are offered."""

from types import SimpleNamespace

import pytest

from src.hoard_copilot_turn import (find_origin_server, origin_app_tools, origin_hint_message,
                                    pick_read_tools)


def ctx(**origin):
    return {"origin": origin, "view": {"page": "documents"}, "active_objects": [{"kind": "document", "object_id": "d_1"}]}


def manager(servers):
    return SimpleNamespace(_connections={sid: {"name": name} for sid, (name, _) in servers.items()},
                           _tools={sid: [{"name": n} for n in tools] for sid, (_, tools) in servers.items()})


SERVERS = {
    "a1b2c3d4": ("Kafka's Hoard", ["doc_get", "doc_update", "deadline_get", "deadlines_list", "kafka_status",
                                   "doc_delete", "deadline_add", "docs_search", "doc_extract"]),
    "e5f6a7b8": ("Phileas's Hoard", ["shipment_get", "shipments_list"]),
    "c9d0e1f2": ("Dürer's Hoard", ["sheet_get"]),
    "links": ("Links Hoard", ["link_get"]),
}


def test_the_origin_server_is_found_by_name_or_id_and_accents_do_not_matter():
    names = {sid: name for sid, (name, _) in SERVERS.items()}
    assert find_origin_server(names, ctx(app_id="kafka", app_name="Kafka's Hoard", tool_server_id="kafka")) == "a1b2c3d4"
    assert find_origin_server(names, ctx(app_id="durer")) == "c9d0e1f2"
    assert find_origin_server(names, ctx(tool_server_id="links")) == "links"
    assert find_origin_server(names, ctx(app_id="nobody")) is None
    assert find_origin_server(names, {}) is None
    assert find_origin_server({"x": "Kafka's Hoard", "y": "kafka"}, ctx(app_id="kafka")) is None  # ambiguous: offer nothing


def test_only_read_tools_are_offered_reads_first_and_capped():
    picked = pick_read_tools(SERVERS["a1b2c3d4"][1])
    assert set(picked) == {"doc_get", "deadline_get", "kafka_status", "deadlines_list", "docs_search"}
    assert not {"doc_update", "doc_delete", "deadline_add", "doc_extract"} & set(picked)
    assert len(pick_read_tools([f"thing{i}_get" for i in range(30)])) == 12
    assert pick_read_tools(["printcraft_comment_set_status", "mail_mark_read", "notes_clear"]) == []  # a write verb wins


def test_tools_about_the_open_objects_come_before_unrelated_status_tools():
    names = ["printcraft_status", "printcraft_doc_initial_view", "ocr_status", "scheduler_status", "kafka_overview",
             "doc_get", "docs_list", "deadline_get", "deadlines_list", "mail_status"]
    picked = pick_read_tools(names, limit=6, context=ctx(app_id="kafka"))
    assert picked[:2] == ["doc_get", "docs_list"]  # the open document first, its list included
    assert "kafka_overview" in picked and "printcraft_status" not in picked and "scheduler_status" not in picked
    with_deadline = {**ctx(app_id="kafka"), "active_objects": [{"kind": "document"}, {"kind": "deadline"}]}
    assert {"deadline_get", "deadlines_list"} <= set(pick_read_tools(names, limit=6, context=with_deadline))


def test_turn_tools_are_qualified_and_never_raise():
    mgr = manager(SERVERS)
    tools = origin_app_tools(mgr, ctx(app_id="kafka", app_name="Kafka's Hoard"))
    assert "mcp__a1b2c3d4__doc_get" in tools and all(t.startswith("mcp__a1b2c3d4__") for t in tools)
    assert origin_app_tools(mgr, ctx(app_id="unknown")) == set()
    assert origin_app_tools(object(), ctx(app_id="kafka")) == set()
    assert origin_app_tools(None, None) == set()


def test_the_hint_names_the_app_and_says_what_this_means():
    hint = origin_hint_message(ctx(app_id="kafka", app_name="Kafka's Hoard"))
    assert hint["role"] == "system"
    text = hint["content"]
    assert "Kafka's Hoard" in text and "what I have open" in text and "desktop windows" in text
    assert "no specific object" not in text
    empty = origin_hint_message({"origin": {"app_id": "phileas"}, "view": {"page": "settings"}, "active_objects": []})
    assert "no specific object is open" in empty["content"] and "settings" in empty["content"]
    assert origin_hint_message({}) is None


def test_active_reference_is_repeated_verbatim_in_the_action_hint():
    identifier = 'tr_01M55X3DB1FDGNPVXQE2TDZV23'
    context = {**ctx(app_id='silver'), 'active_objects': [
        {'kind': 'trainer', 'object_id': identifier, 'title': 'Current trainer'},
    ]}
    hint = origin_hint_message(context)['content']
    assert identifier in hint
    assert 'character for character' in hint
    assert 'different id' in hint


def test_two_instances_of_one_app_are_told_apart_by_data_space(monkeypatch):
    from src import hoard_copilot_turn as turn
    names = {"a9e6fd58": "tantalus", "936e1b27": "tantalus-b", "e5f6a7b8": "Phileas's Hoard"}
    panel_b = ctx(app_id="tantalus", app_name="Tantalus's Hoard", tool_server_id="tantalus", data_space_id="space-b")
    spaces = lambda ids: {"a9e6fd58": "space-a", "936e1b27": "space-b"}
    assert find_origin_server(names, panel_b, spaces) == "936e1b27"
    assert find_origin_server(names, {**panel_b, "origin": {**panel_b["origin"], "data_space_id": "space-a"}}, spaces) == "a9e6fd58"
    # Without knowing the spaces (or with an unknown one) neither instance is guessed.
    assert find_origin_server(names, panel_b) is None
    assert find_origin_server(names, {**panel_b, "origin": {**panel_b["origin"], "data_space_id": "space-z"}}, spaces) is None
    # A single instance is the panel's unless it reports another data space (a QA panel, everyday tools).
    single = {"a9e6fd58": "Tantalus's Hoard"}
    assert find_origin_server(single, panel_b, lambda ids: {}) == "a9e6fd58"
    assert find_origin_server(single, panel_b, lambda ids: {"a9e6fd58": "space-b"}) == "a9e6fd58"
    assert find_origin_server(single, panel_b, lambda ids: {"a9e6fd58": "space-prod"}) is None
    mgr = manager({"a9e6fd58": ("Tantalus's Hoard", ["watcher_get"])})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids, *a, **k: {"a9e6fd58": "space-prod"})
    note = turn.origin_server_note(mgr, panel_b)
    assert "another" in note and "mcp__a9e6fd58__*" in note
    assert origin_app_tools(mgr, panel_b) == set()


def test_data_spaces_come_from_each_app_and_are_cached(monkeypatch):
    from src import hoard_copilot_turn as turn
    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    env = {"s1": {"TANTALUS_URL": "http://127.0.0.1:5197", "TANTALUS_TOKEN_FILE": "x"},
           "s2": {"TANTALUS_URL": "http://127.0.0.1:63741/", "REST_OPENAPI_URL": "http://127.0.0.1:1/openapi.json"},
           "s3": {}}
    calls = []

    def fetch(url):
        calls.append(url)
        return {"data_space_id": {"http://127.0.0.1:5197/api/copilot/info": "prod",
                                  "http://127.0.0.1:63741/api/copilot/info": "qa"}.get(url)}

    assert turn.server_data_spaces(["s1", "s2", "s3"], env.get, fetch) == {"s1": "prod", "s2": "qa"}
    assert turn.server_data_spaces(["s1", "s2", "s3"], env.get, fetch) == {"s1": "prod", "s2": "qa"}
    assert len(calls) == 2


def test_space_lookup_reads_the_canvas_module_on_the_configured_connector(monkeypatch):
    from src import hoard_copilot_turn as turn

    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    connector = "http://127.0.0.1:63741"
    info_url = f"{connector}/design/api/copilot/info"
    fetched = []

    def fetch(url):
        fetched.append(url)
        return {"data_space_id": "qa"} if url == info_url else None

    assert turn.server_data_spaces(["canvas"], lambda _: {"VITRUVIUS_URL": connector}, fetch) == {"canvas": "qa"}
    assert fetched == [info_url]


def test_the_hint_names_the_server_of_this_panel_when_the_app_is_connected_twice(monkeypatch):
    from src import hoard_copilot_turn as turn
    mgr = manager({"a9e6fd58": ("tantalus", ["target_get", "watcher_list"]),
                   "936e1b27": ("tantalus-b", ["target_get", "watcher_list"])})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids, *a, **k: {"a9e6fd58": "space-a", "936e1b27": "space-b"})
    panel_b = ctx(app_id="tantalus", app_name="Tantalus's Hoard", tool_server_id="tantalus", data_space_id="space-b")
    hint = origin_hint_message(panel_b, mgr)["content"]
    assert "mcp__936e1b27__*" in hint and "mcp__a9e6fd58__*" in hint
    assert hint.index("mcp__936e1b27__*") < hint.index("mcp__a9e6fd58__*")
    assert origin_app_tools(mgr, panel_b) == {"mcp__936e1b27__target_get", "mcp__936e1b27__watcher_list"}
    # One instance: the hint stays as it was.
    single = manager({"a9e6fd58": ("tantalus", ["target_get"])})
    assert "connected more than once" not in origin_hint_message(panel_b, single)["content"]


def test_open_objects_are_held_by_id_not_by_title():
    hint = origin_hint_message(ctx(app_id="cicero", app_name="Cicero's Hoard"))["content"]
    assert "identified by their ids" in hint and "same title" in hint
    empty = origin_hint_message({"origin": {"app_id": "cicero"}, "active_objects": []})["content"]
    assert "identified by their ids" not in empty


CANVAS_TOOLS = [
    "app_project_canvas_view", "app_project_canvas_edit", "app_project_edit_source", "app_project_patch",
    "app_project_archive", "app_project_update", "other_write",
]


def canvas_context(data_space="qa"):
    return {
        "origin": {"app_id": "vitruvius", "tool_server_id": "vitruvius", "data_space_id": data_space},
        "view": {"route": "/canvas/project-1"},
        "active_objects": [{"kind": "app_project", "object_id": "project-1"}],
    }


def test_canvas_adds_only_published_edit_tools_from_the_matching_profile(monkeypatch):
    from src import hoard_copilot_turn as turn

    servers = manager({
        "primary": ("Vitruvius", CANVAS_TOOLS),
        "preview": ("Vitruvius QA", [n for n in CANVAS_TOOLS if n != "app_project_edit_source"]),
    })
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {"primary": "prod", "preview": "qa"})

    assert origin_app_tools(servers, canvas_context()) == {
        "mcp__preview__app_project_canvas_view",
        "mcp__preview__app_project_canvas_edit",
        "mcp__preview__app_project_patch",
    }


def test_canvas_pins_view_and_edits_even_if_read_ranking_has_no_slots(monkeypatch):
    from src import hoard_copilot_turn as turn

    single = manager({"local": ("Vitruvius", CANVAS_TOOLS)})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {"local": "qa"})

    assert origin_app_tools(single, canvas_context(), limit=0) == {
        "mcp__local__app_project_canvas_view",
        "mcp__local__app_project_canvas_edit",
        "mcp__local__app_project_edit_source",
        "mcp__local__app_project_patch",
    }


def test_canvas_rechecks_profile_when_the_same_connector_changes_url(monkeypatch):
    from src import hoard_copilot_turn as turn

    urls = ("http://127.0.0.1:63741/design", "http://127.0.0.1:63742/design")
    env = {"VITRUVIUS_URL": urls[0]}
    profiles = {urls[0] + "/api/copilot/info": "qa", urls[1] + "/api/copilot/info": "other"}
    calls = []

    def fetch(url):
        calls.append(url)
        return {"data_space_id": profiles[url]}

    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(turn, "_server_env", lambda _: env)
    monkeypatch.setattr(turn, "_fetch_info", fetch)
    servers = manager({"local": ("Vitruvius", CANVAS_TOOLS)})
    panel = canvas_context()

    expected = {
        "mcp__local__app_project_canvas_view",
        "mcp__local__app_project_canvas_edit",
        "mcp__local__app_project_edit_source",
        "mcp__local__app_project_patch",
    }
    assert origin_app_tools(servers, panel) == expected
    assert origin_app_tools(servers, panel) == expected
    assert calls == [urls[0] + "/api/copilot/info"]

    env["VITRUVIUS_URL"] = urls[1]
    assert origin_app_tools(servers, panel) == set()
    assert calls == [url + "/api/copilot/info" for url in urls]


def test_canvas_keeps_legacy_reads_when_the_connector_has_no_positive_space_match(monkeypatch):
    from src import hoard_copilot_turn as turn

    single = manager({"local": ("Vitruvius", CANVAS_TOOLS)})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {})
    assert origin_app_tools(single, canvas_context()) == {"mcp__local__app_project_canvas_view"}

    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {"local": "prod"})
    assert origin_app_tools(single, canvas_context()) == set()
    assert origin_app_tools(single, canvas_context(None)) == {"mcp__local__app_project_canvas_view"}

    two = manager({"first": ("Vitruvius", CANVAS_TOOLS), "second": ("Vitruvius QA", CANVAS_TOOLS)})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {"first": "qa", "second": "qa"})
    assert origin_app_tools(two, canvas_context()) == set()


def test_exact_profile_alone_does_not_pin_writes_outside_an_active_canvas_project(monkeypatch):
    from src import hoard_copilot_turn as turn

    single = manager({"local": ("Vitruvius", CANVAS_TOOLS)})
    monkeypatch.setattr(turn, "server_data_spaces", lambda ids: {"local": "qa"})

    panel = canvas_context()
    read_only = {"mcp__local__app_project_canvas_view"}
    assert origin_app_tools(single, {**panel, "view": {"route": "/projects"}}) == read_only
    assert origin_app_tools(single, {**panel, "active_objects": []}) == read_only
    assert origin_app_tools(single, {**panel, "active_objects": [{"kind": "app_project"}]}) == read_only


# --------------------------------------------------------------- an app whose tools are not connected (17-10-2026)
PRESETS = [{"id": "silver", "name": "Silver's Hoard"}, {"id": "kafka", "name": "Kafka's Hoard"}]


def _connect(mgr, context, *, existing=(), port=5230, clock=None, posted=None):
    import asyncio
    from src import hoard_copilot_turn as turn
    calls = posted if posted is not None else []

    async def post(path, body):
        calls.append((path, dict(body)))
        return {"connected": True} if path.split("?", 1)[0].endswith("/connect") else {"id": "conn-1"}

    async def find(preset_id):
        return SimpleNamespace(port=port) if port else None

    return asyncio.run(turn.connect_origin_app(
        mgr, context, post=post, find=find, connectors_of=lambda pid: list(existing), presets=PRESETS,
        clock=clock or (lambda: 1000.0))), calls


def test_a_panel_from_an_app_without_a_connector_adopts_the_running_app(monkeypatch):
    from src import hoard_copilot_turn as turn
    monkeypatch.setattr(turn, "_CONNECT_TRIED", {})
    panel = ctx(app_id="silver", app_name="Silver's Hoard", tool_server_id="silver")
    result, calls = _connect(manager(SERVERS), panel)
    assert result == "adopted" and calls == [("/api/app-connectors/adopt", {"port": 5230, "preset_id": "silver"})]
    # tried a moment ago: the next turn does not probe again
    again, calls2 = _connect(manager(SERVERS), panel, clock=lambda: 1000.0 + turn.CONNECT_RETRY_S - 1)
    assert again == "" and calls2 == []
    later, calls3 = _connect(manager(SERVERS), panel, clock=lambda: 1000.0 + turn.CONNECT_RETRY_S + 1)
    assert later == "adopted" and len(calls3) == 1


def test_an_available_connector_is_connected_and_a_connected_app_is_left_alone(monkeypatch):
    from src import hoard_copilot_turn as turn
    monkeypatch.setattr(turn, "_CONNECT_TRIED", {})
    panel = ctx(app_id="silver", app_name="Silver's Hoard")
    result, calls = _connect(manager(SERVERS), panel, existing=[{"id": "c-9", "preset_id": "silver"}])
    assert result == "connected" and calls == [("/api/app-connectors/c-9/connect?automatic=true", {})]
    monkeypatch.setattr(turn, "_CONNECT_TRIED", {})
    for stop in ({"is_enabled": False}, {"manually_disconnected": True}):
        stopped = [{"id": "c-9", "preset_id": "silver", **stop}]
        assert _connect(manager(SERVERS), panel, existing=stopped) == ("", [])
        assert turn._CONNECT_TRIED == {}
    kafka = ctx(app_id="kafka", app_name="Kafka's Hoard")
    assert _connect(manager(SERVERS), kafka) == ("", [])          # already connected
    assert _connect(manager(SERVERS), ctx(app_id="mybook")) == ("", [])   # no manifest installed
    monkeypatch.setattr(turn, "_CONNECT_TRIED", {})
    assert _connect(manager(SERVERS), panel, port=0)[0] == ""     # the app is not running


def test_connecting_never_breaks_a_turn(monkeypatch):
    import asyncio
    from src import hoard_copilot_turn as turn
    monkeypatch.setattr(turn, "_CONNECT_TRIED", {})

    async def boom(*a, **k):
        raise RuntimeError("down")

    panel = ctx(app_id="silver", app_name="Silver's Hoard")
    assert asyncio.run(turn.connect_origin_app(manager(SERVERS), panel, post=boom, find=boom,
                                               connectors_of=lambda pid: [], presets=PRESETS)) == ""
    assert asyncio.run(turn.connect_origin_app(None, None)) == ""


def test_the_preset_is_found_by_id_or_by_name():
    from src.hoard_copilot_turn import origin_preset
    assert origin_preset(ctx(app_id="silver"), PRESETS) == "silver"
    assert origin_preset(ctx(app_name="Silver's Hoard"), PRESETS) == "silver"
    assert origin_preset(ctx(app_id="nobody"), PRESETS) == ""
    assert origin_preset({}, PRESETS) == ""


def test_the_hint_says_when_the_app_is_not_connected_instead_of_letting_the_model_wander():
    hint = origin_hint_message(ctx(app_id="silver", app_name="Silver's Hoard"), manager(SERVERS))["content"]
    assert "not connected to Faustus" in hint and "web searches" in hint
    connected = origin_hint_message(ctx(app_id="kafka", app_name="Kafka's Hoard"), manager(SERVERS))["content"]
    assert "not connected" not in connected


@pytest.mark.asyncio
async def test_mcp_identity_preserves_unique_match_and_stops_waiting_for_a_slow_peer(monkeypatch):
    import asyncio
    from mcp.types import CallToolResult
    from src.mcp_manager import McpManager
    from src import hoard_copilot_turn as turn

    panel = canvas_context()
    fixture = manager({"one": ("Vitruvius", CANVAS_TOOLS), "two": ("Vitruvius QA", CANVAS_TOOLS)})
    mgr = McpManager()
    mgr._connections = {sid: {**conn, "status": "connected"} for sid, conn in fixture._connections.items()}
    mgr._tools = fixture._tools
    started, cancelled = [], []

    def session(sid, space):
        async def call_tool(name, arguments):
            assert name == "app_copilot_space_get" and arguments == {}
            started.append(sid)
            if space is None:
                try:
                    await asyncio.Future()
                finally:
                    cancelled.append(sid)
            return CallToolResult(content=[], structuredContent={"data_space_id": space})

        return SimpleNamespace(call_tool=call_tool)

    for rows in mgr._tools.values():
        rows.append({"name": "app_copilot_space_get", "annotations": {"readOnlyHint": True}})
    mgr._sessions = {"one": session("one", "qa"), "two": session("two", None)}
    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(turn, "_MCP_SPACE_TIMEOUT_S", 0.02)
    monkeypatch.setattr(turn, "_server_env", lambda sid: {})

    async def lookup():
        seen = await turn.prepare_origin_data_spaces(mgr, panel)
        return turn.current_origin_data_spaces(mgr, seen, seen)

    assert await lookup() == {"one": "qa"}
    assert set(started) == {"one", "two"} and cancelled == ["two"]
    assert await lookup() == {"one": "qa"}
    assert len(started) == 2  # both the successful and the timed-out destinations were cached

    mgr._sessions["two"] = session("two", "qa")
    known = await lookup()
    assert known == {"one": "qa", "two": "qa"}
    assert turn.origin_app_tools(mgr, panel, spaces=lambda ids: known) == set()
    turn.remember_origin_server(mgr, panel, offered=set(), data_spaces=lambda ids: known)
    assert turn.current_panel_tools()["reason"] == "several_servers_match"
    turn.remember_origin_server(mgr, None)

    mgr._sessions["two"] = session("two", "other-space")
    known = await lookup()
    assert known == {"one": "qa", "two": "other-space"}
    offered = turn.origin_app_tools(mgr, panel, spaces=lambda ids: known)
    assert "mcp__one__app_project_patch" in offered
    assert all(name.startswith("mcp__one__") for name in offered)


@pytest.mark.asyncio
async def test_space_cache_follows_connector_url_and_respects_the_existing_expiry(monkeypatch):
    from src import hoard_copilot_turn as turn

    now = [1000.0]
    dest = ["http://127.0.0.1:9"]
    calls = []

    def info(url):
        calls.append(url)
        return {"data_space_id": "qa" if url.startswith(dest[0] + "/") else "other"}

    mgr = manager({"one": ("Vitruvius", CANVAS_TOOLS)})
    mgr._sessions = {"one": object()}
    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    monkeypatch.setattr(turn, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(turn, "_server_env", lambda sid: {"APP_URL": dest[0]})
    monkeypatch.setattr(turn, "_fetch_info", info)
    for _ in range(2):
        seen = await turn.prepare_origin_data_spaces(mgr, canvas_context())
        assert turn.current_origin_data_spaces(mgr, seen, seen) == {"one": "qa"}
    assert calls == ["http://127.0.0.1:9/api/copilot/info"]

    dest[0] = "http://127.0.0.1:10"
    await turn.prepare_origin_data_spaces(mgr, canvas_context())
    now[0] += 599.0
    await turn.prepare_origin_data_spaces(mgr, canvas_context())
    now[0] += 1.0
    await turn.prepare_origin_data_spaces(mgr, canvas_context())
    assert calls == ["http://127.0.0.1:9/api/copilot/info"] + ["http://127.0.0.1:10/api/copilot/info"] * 2
