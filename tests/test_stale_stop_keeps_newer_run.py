"""A late Stop for an older run never tears down what belongs to the newer run."""
import asyncio

from src import agent_runs
from src.agent_tools import subagent_tools
from tests.test_cancel_scope_routes import (
    _Req,
    _isolated_runs,
    _start_run,
    qstore,
    routes,
)


def test_stale_scoped_stop_preserves_replacement_question(routes, qstore, monkeypatch):
    async def run_test():
        session_id = 'audit-session'
        stop = routes('/api/chat/stop/{session_id}', 'POST')
        original = await _start_run(session_id, published_tool_start=False)
        original.task.cancel()
        await asyncio.gather(original.task, return_exceptions=True)
        replacement = await _start_run(session_id, published_tool_start=False)
        calls = []

        def stop_children(session_id, *, reason):
            calls.append(session_id)
            return []

        monkeypatch.setattr(subagent_tools, 'stop_workers_of_parent_by_level', stop_children)
        question = qstore.open('Choose a synthetic option', session_id=session_id, owner='alice')
        try:
            request = _Req(body={'scope': 'task'}, run_id=original.run_id)
            result = await stop(request, session_id)
            assert result['stopped'] is False
            assert result['reason'] == 'run_id_mismatch'
            assert agent_runs.is_active(session_id)
            observed = {
                'question': qstore.get(question['question_id'])['status'],
                'cancel_children_called': calls,
            }
            assert observed == {'question': 'open', 'cancel_children_called': []}
        finally:
            replacement.task.cancel()
            await asyncio.gather(replacement.task, return_exceptions=True)

    asyncio.run(run_test())
