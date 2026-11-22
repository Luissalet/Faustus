import json
from types import SimpleNamespace

import pytest

from src import dispatch, shared_coordination
from src.agent_tools.subagent_tools import FileLockRegistry
from src.council.ledger import FileLockRegistryBackend, default_claims_backend


def test_two_native_rooms_and_delegations_use_one_shared_reservation_service(tmp_path, monkeypatch):
    from src.hoard_link.coordination.spaces import DEFAULT_SPACE_ID
    held = {}
    monkeypatch.setattr(shared_coordination, '_bound', True)
    def transport(tool, args):
        assert tool == 'hub_coordination_resources'
        owner, action = args['owner'], args['action']
        resources = args.get('resources', [])
        clashes = [{'owner': held[r], 'resource': r} for r in resources if r in held and held[r] != owner]
        if action == 'check': return {'ok': True, 'conflicts': clashes}
        if action == 'claim':
            if clashes: return {'ok': False, 'conflicts': clashes}
            held.update({r: owner for r in resources})
        if action == 'release':
            released = [r for r in resources if held.get(r) == owner]
            for r in released: held.pop(r)
            return {'ok': True, 'released': released}
        return {'ok': True}
    monkeypatch.setattr(shared_coordination, 'call', transport)
    first, second = FileLockRegistry(str(tmp_path)), FileLockRegistry(str(tmp_path))
    assert first.claim('writer', ['a.txt', 'b.txt']) == []
    assert second.blocked_by('writer', ['a.txt'])
    assert second.claim('writer', ['a.txt']) == ['a.txt']
    backend = FileLockRegistryBackend(first)
    assert backend.release('a.txt', 'writer')
    assert not second.claim('writer', ['a.txt'])
    assert second.blocked_by('writer', ['b.txt'])
    first.release('writer'); second.release('writer')
    assert not held
    assert first.claim('writer', ['failed.txt'], provisional=True) == []
    first.settle('writer', ['failed.txt'], False)
    assert not held


def test_bound_registry_does_not_silently_make_local_claims_after_transport_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(shared_coordination, '_bound', True)
    monkeypatch.setattr(shared_coordination, 'call', lambda *args: {'ok': False, 'error': 'Disconnected'})
    registry = FileLockRegistry(str(tmp_path))
    with pytest.raises(RuntimeError, match='Shared reservations'):
        registry.claim('writer', ['a.txt'])
    assert not registry.owner


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_dispatch_reports_unavailable_shared_reservations(tmp_path, monkeypatch, parallel):
    from mcp_servers.workers_server import render
    from src import ai_interaction, tool_execution
    from src.agent_tools.subagent_tools import DelegateAgentsTool

    requests = []
    events = []

    def unavailable(tool, args):
        assert tool == "hub_coordination_resources"
        requests.append(args["action"])
        return {"ok": False, "error": "Disconnected"}

    class SessionManager:
        def get_session(self, session_id):
            assert session_id == "parent"
            return SimpleNamespace(endpoint_url="http://127.0.0.1:1/v1", model="fixture")

        def create_session(self, **kwargs):
            pytest.fail("The worker must not open a child chat without its reservations")

    async def on_progress(payload):
        events.append(payload["subagent"])

    monkeypatch.setattr(shared_coordination, "_bound", True)
    monkeypatch.setattr(shared_coordination, "call", unavailable)
    monkeypatch.setattr(ai_interaction, "get_session_manager", SessionManager)
    monkeypatch.setattr(tool_execution, "get_active_workspace", lambda: str(tmp_path))
    result = await DelegateAgentsTool().execute(json.dumps({
        "parallel": parallel,
        "tasks": [
            {"name": name, "instruction": "Write the fixture", "files": [f"{name}.txt"]}
            for name in ("first", "second")
        ],
    }), {"session_id": "parent", "progress_cb": on_progress, "period_budget_checked": True})

    assert result["exit_code"] == 1
    compact = dispatch.compact_from_result(result)
    assert compact["totals"]["errors"] == 2
    rendered = render({"result": compact})
    for worker in compact["workers"]:
        assert worker["status"] == "error"
        assert worker["stop_reason"] == "shared_reservations_unavailable"
        assert worker["rounds"] == 0 and worker["session_id"] is None
        assert "El Hub de coordinación no ha confirmado las reservas compartidas." in worker["error"]
        assert "El trabajador no ha podido arrancar." in worker["error"]
        assert "Shared reservations" in worker["error"]
        assert "The worker could not start." in worker["error"]
        assert worker["error"] in rendered
        assert [ev["event"] for ev in events if ev["name"] == worker["name"]] == ["error", "done"]
    assert requests == ["claim", "claim"]
