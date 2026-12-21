"""Unattended jobs, night shifts and workflow turns ask the same rule before they start."""
import asyncio

import pytest

from src import dispatch, night_shift
from src import period_budget as pb
from src import stalled_requests as sr
from tests.test_night_shift import _FakeJob, _run_and_wait, data_dir  # noqa: F401


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(sr, "_path", lambda: str(tmp_path / "stalled.json"))
    from src import notifications
    monkeypatch.setattr(notifications, "emit", lambda *a, **k: None)
    sr.reset_for_tests()
    yield
    sr.reset_for_tests()


def job(text, *, status, error="", unattended=True):
    made = dispatch.DispatchJob("u1", {"tasks": [{"name": "w", "instruction": text}]}, "/tmp", "http://x/v1", "m", None, "Export")
    made.status, made.error, made.unattended = status, error, unattended
    return made


def test_an_unattended_job_that_keeps_failing_is_refused_with_when_and_why(monkeypatch, tmp_path):
    monkeypatch.setattr(dispatch, "resolve_route", lambda owner, model: ("http://x/v1", "m", None))
    monkeypatch.setattr(dispatch, "_budget_gate", lambda url, unattended: None)
    body = {"tasks": [{"name": "w", "instruction": "export the sales of 21-12-2026 to report 4411"}], "workspace": str(tmp_path),
            "unattended": True}
    for n in range(3):
        dispatch._note_breaker(job(f"export the sales of {n + 1}-12-2026 to report 44{n}", status="error",
                                   error="connection refused by the export service"))
    with pytest.raises(pb.BudgetPaused) as refused:
        asyncio.run(dispatch.start("u1", body))
    info = refused.value.info
    assert info["status"] == "request_paused" and info["kind"] == "stalled" and info["retry_after_s"] > 0 and info["fix"]
    dispatch._note_breaker(job("export the sales of 1-12-2026 to report 7", status="done"))
    assert sr.listing() == []


def test_a_job_the_person_sent_is_not_counted():
    for _ in range(5):
        dispatch._note_breaker(job("export the sales", status="error", error="boom", unattended=False))
    assert sr.listing(everything=True) == []


async def test_a_night_shift_skips_the_task_that_does_not_work_and_does_the_rest(data_dir, monkeypatch):  # noqa: F811
    fine, started = _FakeJob("j2"), []

    async def start(owner, spec, **kw):
        text = str(spec["tasks"][0].get("instruction") if isinstance(spec["tasks"][0], dict) else spec["tasks"][0])
        started.append(text)
        if "t1" in text:
            raise pb.BudgetPaused({"status": "request_paused", "kind": "stalled", "text": "Not run: closed", "reason": "closed"})
        return fine
    monkeypatch.setattr(dispatch, "start", start)
    monkeypatch.setattr(dispatch, "wait", lambda *a, **k: asyncio.sleep(0, True))
    monkeypatch.setattr(dispatch, "compact", lambda j: {"status": "done", "result": {}, "verdict": "ok"})
    shift = night_shift.start("u1", {"tasks": ["t1", "t2"], "workspace": "/tmp"})
    await _run_and_wait(shift["id"], "u1")
    rows = night_shift.get("u1", shift["id"])["results"]
    assert [r["status"] for r in rows][0] == "skipped" and rows[0]["error"] == "Not run: closed" and len(rows) == 2


def test_a_workflow_turn_that_keeps_failing_says_so_instead_of_answering(monkeypatch):
    from src import agent_loop
    from src.workflows import agent_turn
    ran = []

    async def body(endpoint_url, model, messages, session_id=None, owner=None, workload="foreground", **kw):
        ran.append(1)
        yield 'event: error\ndata: {"error": "All connection attempts failed", "status": 503}\n\n'
        yield "data: [DONE]\n\n"

    async def loop(url, model, messages, **kw):
        async for chunk in body(url, model, messages):
            yield chunk
    monkeypatch.setattr(agent_loop, "stream_agent_loop", loop)
    monkeypatch.setattr(dispatch, "resolve_route", lambda owner, model: ("http://x/v1", "m", None))

    async def still_down(cause):
        return False
    monkeypatch.setattr(sr, "checker", still_down)
    spec = {"prompt": "Read the inbox and classify what came today", "node_id": "classify", "run_id": "r1", "timeout_s": 20}
    for _ in range(3):
        assert agent_turn.run(spec)["error"]
    with pytest.raises(agent_turn.AgentTurnUnavailable, match="3"):
        agent_turn.run(spec)
    assert len(ran) == 3
