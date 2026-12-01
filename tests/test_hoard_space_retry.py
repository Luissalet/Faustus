"""Contract of the panel data-space cache with a controlled clock."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from src import hoard_copilot_turn as turn


SERVER = "editor-fixture"
CONTEXT = {"origin": {"app_id": "editor", "data_space_id": "space"},
           "view": {"route": "/canvas/project"},
           "active_objects": [{"kind": "app_project", "object_id": "project"}]}


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=0.0)
    monkeypatch.setattr(turn, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(turn, "_SPACE_CACHE", {})
    return state


def _environment(server):
    return {"VITRUVIUS_URL": f"https://{server}.fixture.invalid"}


def test_long_sequence_dates_each_failure_at_its_own_end(clock):
    servers = [f"editor-{i}" for i in range(10)]
    requests = []

    def timed_out(url):
        requests.append(url)
        clock.now += 0.8
        return None

    assert turn.server_data_spaces(servers, _environment, timed_out) == {}
    assert len(requests) == 20
    assert clock.now == pytest.approx(16.0)
    assert turn.server_data_spaces(servers, _environment, timed_out) == {}
    assert len(requests) == 20
    assert clock.now == pytest.approx(16.0)

    clock.now = 16.7
    retried = []

    def recovered(url):
        retried.append(url)
        return {"data_space_id": "recovered"}

    assert turn.server_data_spaces(servers[:2], _environment, recovered) == {servers[0]: "recovered"}
    assert retried == [f"https://{servers[0]}.fixture.invalid/design/api/copilot/info"]


@pytest.mark.parametrize("reply", [{"data_space_id": "space"}, {}], ids=["with-id", "without-id"])
def test_valid_http_response_keeps_ten_minutes(clock, reply):
    requests = []

    def fetch(url):
        requests.append(url)
        return reply if len(requests) == 1 else None

    expected = {SERVER: "space"} if reply else {}
    assert turn.server_data_spaces([SERVER], _environment, fetch) == expected
    initial = len(requests)
    clock.now = 599.99
    assert turn.server_data_spaces([SERVER], _environment, fetch) == expected
    assert len(requests) == initial
    clock.now = 600.0
    assert turn.server_data_spaces([SERVER], _environment, fetch) == {}
    assert len(requests) == initial + 2


def test_finishing_a_second_connector_preserves_the_published_identity(clock):
    first, second = "editor-a", "editor-b"
    started, publish, waiting_on_second, finish_second = (Event() for _ in range(4))

    def recovering_fetch(url):
        started.set()
        assert publish.wait(10)
        return {"data_space_id": "space"}

    def earlier_fetch(url):
        if second in url:
            waiting_on_second.set()
            assert finish_second.wait(10)
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        recovering = pool.submit(turn.server_data_spaces, [first], _environment, recovering_fetch)
        try:
            assert started.wait(10)
            earlier = pool.submit(turn.server_data_spaces, [first, second], _environment, earlier_fetch)
            assert waiting_on_second.wait(10)
            publish.set()
            assert recovering.result(timeout=10) == {first: "space"}
        finally:
            publish.set()
            finish_second.set()
        assert earlier.result(timeout=10) == {}

    manager = SimpleNamespace(_connections={first: {"name": "editor"}},
                              _tools={first: [{"name": "app_project_patch"}]})
    spaces = lambda ids: turn.server_data_spaces(ids, _environment, lambda url: pytest.fail(url))
    assert f"mcp__{first}__app_project_patch" in turn.origin_app_tools(manager, CONTEXT, spaces=spaces)


def test_late_http_failure_cannot_overwrite_a_concurrent_identity(clock):
    started, finish = Event(), Event()

    def slow_failure(url):
        started.set()
        assert finish.wait(10)
        return None

    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(turn.server_data_spaces, [SERVER], _environment, slow_failure)
        try:
            assert started.wait(10)
            assert turn.server_data_spaces([SERVER], _environment, lambda _: {"data_space_id": "space"}) == {
                SERVER: "space"
            }
        finally:
            finish.set()
        assert old.result(timeout=10) == {}

    assert turn.server_data_spaces([SERVER], _environment, lambda url: pytest.fail(url)) == {SERVER: "space"}


class _Session:
    def __init__(self, respond):
        self.respond = respond
        self.calls = 0

    async def call_tool(self, name, arguments):
        assert name == "app_copilot_space_get" and arguments == {}
        self.calls += 1
        return await self.respond(self.calls)


def _manager(monkeypatch, session, fetch=lambda _: None):
    monkeypatch.setattr(turn, "_server_env", _environment)
    monkeypatch.setattr(turn, "_fetch_info", fetch)
    monkeypatch.setattr(turn, "_MCP_SPACE_TIMEOUT_S", 5)
    return SimpleNamespace(
        _connections={SERVER: {"name": "editor"}},
        _tools={SERVER: [{"name": "app_copilot_space_get"}]},
        _sessions={SERVER: session},
        annotated_readonly_tool_allowed=lambda name: name == f"mcp__{SERVER}__app_copilot_space_get",
    )


def _result(space):
    if space is None:
        return SimpleNamespace(isError=True)
    return SimpleNamespace(isError=False, structuredContent={"ok": True, "data_space_id": space})


@pytest.mark.asyncio
@pytest.mark.parametrize("http_replied", [False, True], ids=["no-response", "valid-empty-http"])
async def test_mcp_fallback_dates_retry_from_its_own_completion(clock, monkeypatch, http_replied):
    asynchronous_finish = 1.6

    async def respond(call):
        if call == 1:
            clock.now = asynchronous_finish
            return _result(None)
        return _result("space")

    session = _Session(respond)
    manager = _manager(monkeypatch, session, lambda _: {} if http_replied else None)
    ttl = 600.0 if http_replied else 15.0
    assert await turn.prepare_origin_data_spaces(manager, CONTEXT) == {}
    clock.now = asynchronous_finish + ttl - 0.01
    assert await turn.prepare_origin_data_spaces(manager, CONTEXT) == {}
    assert session.calls == 1
    clock.now = asynchronous_finish + ttl + 0.01
    proof = await turn.prepare_origin_data_spaces(manager, CONTEXT)
    assert turn.current_origin_data_spaces(manager, proof, [SERVER]) == {SERVER: "space"}
    assert session.calls == 2

    clock.now += 599.99
    assert await turn.prepare_origin_data_spaces(manager, CONTEXT) == proof
    assert session.calls == 2


@pytest.mark.asyncio
async def test_late_mcp_failure_cannot_erase_an_observation_of_the_same_session(clock, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def respond(call):
        if call == 1:
            entered.set()
            await finish.wait()
            return _result(None)
        return _result("space")

    session = _Session(respond)
    manager = _manager(monkeypatch, session)
    old = asyncio.create_task(turn.prepare_origin_data_spaces(manager, CONTEXT))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        winner = await turn.prepare_origin_data_spaces(manager, CONTEXT)
        assert turn.current_origin_data_spaces(manager, winner, [SERVER]) == {SERVER: "space"}
    finally:
        finish.set()
        assert await old == {}
    assert await turn.prepare_origin_data_spaces(manager, CONTEXT) == winner
    assert session.calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("old_space", [None, "former"], ids=["failure", "proof"])
async def test_replacing_the_session_invalidates_its_cache_even_before_expiry(clock, monkeypatch, old_space):
    async def old_response(call):
        return _result(old_space)

    async def new_response(call):
        return _result("space")

    previous, current = _Session(old_response), _Session(new_response)
    manager = _manager(monkeypatch, previous)
    old = await turn.prepare_origin_data_spaces(manager, CONTEXT)
    manager._sessions[SERVER] = current
    assert turn.current_origin_data_spaces(manager, old, [SERVER]) == {}
    new = await turn.prepare_origin_data_spaces(manager, CONTEXT)
    assert turn.current_origin_data_spaces(manager, new, [SERVER]) == {SERVER: "space"}
    assert previous.calls == current.calls == 1


@pytest.mark.asyncio
async def test_replaced_session_cannot_publish_its_in_flight_result(clock, monkeypatch):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def old_response(call):
        entered.set()
        await finish.wait()
        return _result("former")

    async def new_response(call):
        return _result("space")

    previous, current = _Session(old_response), _Session(new_response)
    manager = _manager(monkeypatch, previous)
    old = asyncio.create_task(turn.prepare_origin_data_spaces(manager, CONTEXT))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        manager._sessions[SERVER] = current
        new = await turn.prepare_origin_data_spaces(manager, CONTEXT)
        assert turn.current_origin_data_spaces(manager, new, [SERVER]) == {SERVER: "space"}
    finally:
        finish.set()
        assert await old == {}
    assert await turn.prepare_origin_data_spaces(manager, CONTEXT) == new
    assert current.calls == 1
