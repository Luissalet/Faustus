"""A scheduled task that keeps failing the same way stops running and leaves one row, not one each time."""
import uuid
from datetime import datetime

import pytest

import src.task_scheduler as ts
from src import stalled_requests as sr


@pytest.fixture
def task(monkeypatch, tmp_path):
    import core.database as db
    db.init_db()
    monkeypatch.setattr(sr, "_path", lambda: str(tmp_path / "stalled.json"))
    monkeypatch.setattr(ts, "notify_task_finished", lambda **kw: None)
    from src import notifications
    monkeypatch.setattr(notifications, "emit", lambda *a, **k: None)
    sr.reset_for_tests()
    scheduler = ts.TaskScheduler.__new__(ts.TaskScheduler)
    ts.TaskScheduler.__init__(scheduler, None)
    monkeypatch.setattr(scheduler, "_log_to_assistant", lambda *a, **k: None)
    tid = "stalled_" + uuid.uuid4().hex[:8]
    with db.get_db_session() as s:
        s.add(db.ScheduledTask(id=tid, owner="example-user", name="Export", task_type="action", action="noop_for_test",
                               schedule="daily", scheduled_time="09:00", trigger_type="schedule",
                               next_run=datetime(2026, 10, 10, 9), status="active", output_target="none",
                               notifications_enabled=False))

    async def run(manual=False):
        rid = uuid.uuid4().hex
        with db.get_db_session() as s:
            s.add(db.TaskRun(id=rid, task_id=tid, started_at=ts._utcnow(), status="queued"))
        token = ts._MANUAL_RUN.set(manual)
        try:
            await scheduler._execute_task_locked(tid, rid, gate_foreground=False)
        finally:
            ts._MANUAL_RUN.reset(token)

    def rows():
        with db.get_db_session() as s:
            return [(r.status, r.error) for r in s.query(db.TaskRun).filter(db.TaskRun.task_id == tid).order_by(db.TaskRun.started_at)]
    yield scheduler, run, rows, tid
    with db.get_db_session() as s:
        s.query(db.TaskRun).filter(db.TaskRun.task_id == tid).delete()
        s.query(db.ScheduledTask).filter(db.ScheduledTask.id == tid).delete()
    sr.reset_for_tests()


@pytest.mark.asyncio
async def test_a_task_that_never_works_stops_and_a_run_by_hand_lifts_it(task):
    scheduler, run, rows, tid = task
    ran, works = [], [False]

    async def action(row, run_id=None):
        ran.append(1)
        return ("exported", True) if works[0] else (f"HTTP 500 from the export service (request {uuid.uuid4()})", False)
    scheduler._execute_action = action
    for _ in range(9):
        await run()
    assert len(ran) == 3
    assert [r[0] for r in rows()] == ["error"] * 3 + ["skipped"], "one row says it is stopped"
    listed = sr.listing(lang="en")[0]
    assert listed["who"] == "Task “Export”" and listed["kind"] == "schedule" and sr.key_of(listed["id"]) == tid
    works[0] = True
    await run(manual=True)
    assert len(ran) == 4 and sr.listing() == []
    await run()
    assert len(ran) == 5
