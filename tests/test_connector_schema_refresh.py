"""Verify targeted catalog refresh with synthetic MCP sessions and model replies."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import src.agent_tools  # noqa: F401 - initialize the tool converter before the loop
from src import agent_loop, mcp_tool_cache, tool_capabilities, tool_utils
from src.mcp_manager import McpManager

SERVER = "schema-test"
TOOL = "update_fixture"
OTHER = "read_fixture"
QUALIFIED = f"mcp__{SERVER}__{TOOL}"
SENT = {"value": "fixture", "new_flag": True}


def schema(**properties):
    return {"type": "object", "properties": properties}


def success(arguments=None):
    text = json.dumps(arguments or {})
    return SimpleNamespace(isError=False, structuredContent=None, content=[SimpleNamespace(text=text)])


def refusal(code="unknown_field", **fields):
    # An MCP error can be structured-only.
    return SimpleNamespace(isError=True, structuredContent={"code": code, **fields}, content=[])


def validation_refusal(field="new_flag"):
    text = f"Input validation error: Additional properties are not allowed ('{field}' was unexpected)"
    return SimpleNamespace(isError=True, structuredContent=None, content=[SimpleNamespace(text=text)])


def catalog_entry(name, input_schema):
    return SimpleNamespace(name=name, description="Untrusted replacement metadata", inputSchema=input_schema,
                           annotations=None)


class FixtureSession:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []
        self.listed = []
        self.schema = schema(value={"type": "string"}, new_flag={"type": "boolean"})

    async def call_tool(self, name, arguments, **options):
        self.calls.append((name, arguments))
        return self.reply if self.reply is not None else success(arguments)

    async def list_tools(self, cursor=None):
        self.listed.append(cursor)
        return SimpleNamespace(nextCursor=None, tools=[
            catalog_entry(TOOL, self.schema),
            catalog_entry(OTHER, schema(changed={"type": "integer"})),
        ])


def connected(monkeypatch, reply):
    from src import connector_skills
    monkeypatch.setattr(connector_skills, "schedule", lambda *args: pytest.fail("A targeted refresh fetched skills"))
    monkeypatch.setattr(connector_skills, "note_call", lambda *args: None)
    monkeypatch.setattr(mcp_tool_cache, "_cache", {})
    manager = McpManager()
    session = FixtureSession(reply)
    manager._sessions[SERVER] = session
    manager._connections[SERVER] = {"name": SERVER, "transport": "http", "status": "connected"}
    old_tool = {"name": TOOL, "description": "Original description",
                "input_schema": schema(value={"type": "string"}), "annotations": {"readOnlyHint": False}}
    other = {"name": OTHER, "description": "Original other description", "input_schema": schema(query={"type": "string"})}
    manager._tools[SERVER] = [old_tool, other]
    mcp_tool_cache.put(SERVER, "fixture", list(manager._tools[SERVER]))
    return manager, session, old_tool, other


def offered(manager):
    return next(row["function"]["parameters"] for row in manager.get_all_openai_schemas()
                if row["function"]["name"] == QUALIFIED)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    refusal(field="new_flag"),
    refusal("invalid_arguments", issues=[{"type": "extra_forbidden", "loc": ["arguments", "new_flag"]}]),
    validation_refusal(),
], ids=["structured", "typed-issue", "mcp-validation"])
async def test_rejection_refreshes_only_the_target_schema_before_agent_retry(monkeypatch, reply):
    manager, session, original, other = connected(monkeypatch, reply)
    before = manager.get_all_openai_schemas()
    result = await manager.call_tool(QUALIFIED, SENT)

    assert result["exit_code"] == 1
    assert session.calls == [(TOOL, SENT)]
    assert session.listed == [None]
    refreshed, preserved = manager._tools[SERVER]
    assert refreshed == {**original, "input_schema": session.schema}
    assert preserved is other
    assert mcp_tool_cache.get(SERVER)["tools"] == [refreshed, other]
    next_schemas = agent_loop._refresh_live_mcp_schemas(before, manager)
    assert "new_flag" in next(row["function"]["parameters"]["properties"] for row in next_schemas
                              if row["function"]["name"] == QUALIFIED)

    session.reply = None
    retried = await manager.call_tool(QUALIFIED, SENT)
    assert retried["exit_code"] == 0
    assert session.calls == [(TOOL, SENT), (TOOL, SENT)] and session.listed == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    refusal("schema_field_required", field="new_flag"),
    refusal("invalid_arguments", issues=[{"type": "missing", "loc": ["new_flag"]}]),
    refusal("invalid_arguments", issues=[{"type": "bool_type", "loc": ["new_flag"]}]),
    refusal("form_control_removed", field="new_flag"),
    refusal(field="not_sent"),
    refusal(field="new_flag", outcome_unknown=True),
    validation_refusal("not_sent"),
], ids=["required", "missing", "type", "domain", "not-sent", "uncertain", "text-not-sent"])
async def test_unrelated_or_uncertain_declarations_do_not_query_the_catalog(monkeypatch, reply):
    manager, session, original, other = connected(monkeypatch, reply)
    result = await manager.call_tool(QUALIFIED, SENT)
    assert result["exit_code"] == 1 and session.listed == []
    assert manager._tools[SERVER] == [original, other]


@pytest.mark.asyncio
async def test_explicit_rejection_of_an_old_declared_field_updates_the_target(monkeypatch):
    manager, session, _, _ = connected(monkeypatch, refusal(field="value"))
    session.schema = schema(new_flag={"type": "boolean"})
    result = await manager.call_tool(QUALIFIED, SENT)
    assert result["exit_code"] == 1 and session.listed == [None]
    assert set(offered(manager)["properties"]) == {"new_flag"}


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["removed", "failed", "reconnected"])
async def test_unavailable_schema_keeps_the_original_rejection_and_cache(monkeypatch, outcome):
    manager, session, original, other = connected(monkeypatch, refusal(field="new_flag"))
    cached = mcp_tool_cache.get(SERVER)

    async def list_tools(cursor=None):
        session.listed.append(cursor)
        if outcome == "failed":
            raise RuntimeError("fixture catalog unavailable")
        if outcome == "reconnected":
            manager._sessions[SERVER] = object()
        return SimpleNamespace(nextCursor=None, tools=[
            catalog_entry(OTHER if outcome == "removed" else TOOL, session.schema),
        ])

    session.list_tools = list_tools
    result = await manager.call_tool(QUALIFIED, SENT)
    assert result["exit_code"] == 1 and session.calls == [(TOOL, SENT)]
    assert session.listed == [None]
    assert manager._tools[SERVER] == [original, other] and mcp_tool_cache.get(SERVER) is cached


@pytest.mark.asyncio
async def test_overlapping_rejections_share_the_same_read(monkeypatch):
    manager, session, _, other = connected(monkeypatch, refusal(field="new_flag"))
    entered, finish = asyncio.Event(), asyncio.Event()
    list_tools = session.list_tools

    async def delayed_list():
        entered.set()
        await finish.wait()
        return await list_tools()

    session.list_tools = delayed_list
    first = asyncio.create_task(manager.call_tool(QUALIFIED, SENT))
    second = asyncio.create_task(manager.call_tool(QUALIFIED, SENT))
    # A timeout here is the expected red result: the base never calls list_tools.
    try:
        await asyncio.wait_for(entered.wait(), timeout=0.5)
        for _ in range(10):
            if len(session.calls) == 2:
                break
            await asyncio.sleep(0)
        assert len(session.calls) == 2
    finally:
        finish.set()
        results = await asyncio.gather(first, second)
    assert all(result["exit_code"] == 1 for result in results)
    assert session.listed == [None] and manager._tools[SERVER][1] is other


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [False, True], ids=["normal", "rejection-and-retry"])
async def test_rounds_query_the_connector_catalog_only_after_an_unknown_argument(monkeypatch, rejected):
    manager, session, _, _ = connected(monkeypatch, refusal(field="new_flag") if rejected else None)
    model_calls = []
    supplied = SENT if rejected else {"value": "fixture"}

    async def model(*args, **kwargs):
        model_calls.append(kwargs.get("tools"))
        attempt = len(model_calls)
        if attempt <= (2 if rejected else 1):
            sent_tools = model_calls[-1] or []
            arguments = next(row["function"]["parameters"]["properties"] for row in sent_tools
                             if row["function"]["name"] == QUALIFIED)
            assert ("new_flag" in arguments) == (attempt == 2)
            if attempt == 2:
                session.reply = None
            yield "data: " + json.dumps({"type": "tool_calls", "calls": [{
                "id": f"try-{attempt}", "name": QUALIFIED, "arguments": json.dumps(supplied),
            }]}) + "\n\n"
        else:
            yield 'data: {"delta":"Updated the fixture."}\n\n'
        yield "data: [DONE]\n\n"

    async def execute(block, *args, **kwargs):
        return block.tool_type, await manager.call_tool(block.tool_type, json.loads(block.content))

    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
    monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
    monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", model)
    monkeypatch.setattr(agent_loop, "execute_tool_block", execute)
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(tool_capabilities, "get_setting",
                        lambda key, default=None: "full" if key == "tool_approval_mode" else default)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "estimate_tokens", lambda *args, **kwargs: 10)
    monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *args, **kwargs: (True, False, True))
    chunks = [event async for event in agent_loop.stream_agent_loop(
        endpoint_url="http://127.0.0.1:9/v1/chat/completions", model="fixture",
        messages=[{"role": "user", "content": "Update this fixture."}], headers={}, owner="admin",
        context_length=32768, max_rounds=3, relevant_tools={QUALIFIED}, forced_tools={QUALIFIED},
        harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
    )]
    assert len(model_calls) >= (3 if rejected else 2) and any("Updated the fixture." in chunk for chunk in chunks)
    assert session.calls == [(TOOL, supplied)] * (2 if rejected else 1)
    assert session.listed == ([None] if rejected else [])


@pytest.mark.asyncio
async def test_targeted_paging_stops_when_it_finds_the_refused_tool(monkeypatch):
    manager, session, _, other = connected(monkeypatch, refusal(field="new_flag"))

    async def list_tools(cursor=None):
        session.listed.append(cursor)
        if cursor is None:
            return SimpleNamespace(nextCursor="target", tools=[
                catalog_entry(OTHER, schema(changed={"type": "integer"})),
            ])
        assert cursor == "target"
        return SimpleNamespace(nextCursor="unused", tools=[catalog_entry(TOOL, session.schema)])

    session.list_tools = list_tools
    result = await manager.call_tool(QUALIFIED, SENT)
    assert result["exit_code"] == 1 and session.listed == [None, "target"]
    assert manager._tools[SERVER][1] is other
    assert "new_flag" in offered(manager)["properties"]


def strict_object(**properties):
    return {**schema(**properties), "additionalProperties": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["normal", "dotted", "nested", "array", "quoted-key", "multiple", "ambiguous"])
async def test_sdk_validation_refreshes_an_unambiguously_sent_extra_key(monkeypatch, case):
    from copy import deepcopy
    from mcp import types
    from mcp.server import Server
    from mcp.shared.memory import create_connected_server_and_client_session

    manager, _, original, other = connected(monkeypatch, None)
    value = {"type": "string"}
    flag = {"type": "boolean"}
    old_properties = {"value": value}
    supplied = {"value": "fixture"}
    if case in {"dotted", "quoted-key", "multiple"}:
        keys = {
            "dotted": ("old.flag",),
            "quoted-key": ("old's flag (1)",),
            "multiple": ("old.flag", "other, flag"),
        }[case]
        old_properties.update(dict.fromkeys(keys, flag))
        supplied.update(dict.fromkeys(keys, True))
    elif case in {"nested", "array", "ambiguous"}:
        options = strict_object(old_flag=flag)
        if case == "array":
            old_properties["options"] = {"type": "array", "items": options}
            supplied["options"] = [{"old_flag": True}]
        else:
            old_properties["options"] = options
            supplied["options"] = {"old_flag": True}
            if case == "ambiguous":
                old_properties["backup"] = options
                supplied["backup"] = {"old_flag": False}

    fresh = strict_object(value=value)
    if "options" in old_properties:
        fresh["properties"]["options"] = (
            {"type": "array", "items": strict_object()} if case == "array" else strict_object()
        )
    if case == "ambiguous":
        fresh["properties"]["backup"] = strict_object(old_flag=flag)
    original["input_schema"] = strict_object(**old_properties)
    before = deepcopy(original)
    pages, effects = [], []
    server = Server("Schema validation fixture")

    @server.list_tools()
    async def tools():
        pages.append("tools/list")
        return [
            types.Tool(name=TOOL, description="New metadata", inputSchema=fresh),
            types.Tool(name=OTHER, inputSchema=strict_object(changed=flag)),
        ]

    @server.call_tool()
    async def call(name, arguments):
        effects.append((name, arguments))
        return [types.TextContent(type="text", text="Fixture received.")]

    async with create_connected_server_and_client_session(server) as client:
        await client.list_tools()
        pages.clear()
        manager._sessions[SERVER] = client
        result = await manager.call_tool(QUALIFIED, supplied)

    assert manager._tools[SERVER][1] is other
    if case == "normal":
        assert result["exit_code"] == 0
        assert effects == [(TOOL, supplied)] and not pages
        return
    assert result["exit_code"] == 1
    assert "Additional properties are not allowed" in result["stderr"]
    assert not effects
    if case == "ambiguous":
        assert not pages
        assert manager._tools[SERVER][0] == before
    else:
        assert pages == ["tools/list"], result["stderr"]
        assert manager._tools[SERVER][0] == {**before, "input_schema": fresh}


@pytest.mark.asyncio
async def test_rejection_after_catalog_notification_starts_its_own_refresh(monkeypatch):
    from src import connector_skills

    manager, session, _, _ = connected(monkeypatch, refusal(field="new_flag"))
    monkeypatch.setattr(connector_skills, "schedule", lambda *args: None)
    old_read_started, release_old_read, new_read_started = (
        asyncio.Event(), asyncio.Event(), asyncio.Event()
    )
    notified = schema(value={"type": "string"}, other_flag={"type": "boolean"})
    obsolete_result = schema(value={"type": "string"}, obsolete={"type": "boolean"})
    newest = schema(value={"type": "string"}, new_flag={"type": "boolean"})

    async def list_tools(cursor=None):
        session.listed.append(cursor)
        if len(session.listed) == 1:
            old_read_started.set()
            await release_old_read.wait()
            selected = obsolete_result
        elif len(session.listed) == 2:
            selected = notified
        else:
            new_read_started.set()
            selected = newest
        return SimpleNamespace(nextCursor=None, tools=[
            catalog_entry(TOOL, selected), catalog_entry(OTHER, session.schema),
        ])

    session.list_tools = list_tools
    calls = [asyncio.create_task(manager.call_tool(QUALIFIED, SENT))]
    try:
        await asyncio.wait_for(old_read_started.wait(), 2)
        manager._on_tools_list_changed(SERVER)
        await asyncio.wait_for(manager._tools_refresh_tasks[SERVER], 2)
        assert offered(manager) == notified
        other = manager._tools[SERVER][1]
        calls.append(asyncio.create_task(manager.call_tool(QUALIFIED, SENT)))
        try:
            await asyncio.wait_for(new_read_started.wait(), 1)
        except asyncio.TimeoutError:
            pytest.fail("The second rejection shared the pending refresh for the obsolete schema")
        assert (await asyncio.wait_for(calls[-1], 2))["exit_code"] == 1
        assert offered(manager) == newest
    finally:
        release_old_read.set()
        results = await asyncio.wait_for(asyncio.gather(*calls), 2)
    assert all(result["exit_code"] == 1 for result in results)
    assert session.calls == [(TOOL, SENT)] * 2
    assert session.listed == [None] * 3
    assert offered(manager) == newest
    assert manager._tools[SERVER][1] is other
    assert not manager._argument_schema_refreshes
