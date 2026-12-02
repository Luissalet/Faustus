"""swarm_map runs are waited on through swarm_status like the other job tools."""
from src import job_waiters as jw
from tests.test_job_waiters import Script, _run, isolated, ws  # noqa: F401


def test_swarm_judge_and_detect():
    assert jw._judge_swarm({"status": "running", "counts": {"ok": 1}})[0] == jw.RUNNING
    assert jw._judge_swarm({"status": "queued"})[0] == jw.RUNNING
    assert jw._judge_swarm({"status": "done", "counts": {"ok": 3}}) == (jw.DONE, "3 item(s) done")
    assert jw._judge_swarm({"status": "partial", "counts": {"ok": 2, "failed": 1}})[0] == jw.DONE
    assert jw._judge_swarm({"status": "partial", "counts": {"ok": 0, "failed": 3}})[0] == jw.FAILED
    assert jw._judge_swarm({"status": "interrupted"})[0] == jw.FAILED
    assert jw._judge_swarm({"error": "Swarm run sw9 not found", "exit_code": 1})[0] == jw.FAILED
    assert jw.find("swarm_map", {"run_id": "sw1", "exit_code": 0, "status": {"status": "queued"}})[1] == "sw1"
    assert jw.find("swarm_map", {"run_id": "sw1", "exit_code": 0, "finished": True}) is None
    assert jw.find("swarm_map", {"run_id": "sw1", "exit_code": 0, "status": {"status": "done"}}) is None
    assert jw.find("swarm_map", {"error": "bad", "exit_code": 1}) is None


def test_a_swarm_run_is_waited_on_until_it_is_done(ws):
    ex = Script({"run_id": "sw-1", "exit_code": 0, "status": {"status": "running"}},
                [{"status": "running", "counts": {"ok": 1}}, {"status": "done", "counts": {"ok": 4}}])
    out = _run(ws, "swarm_map", {"instruction": "resume", "items": ["a", "b"]}, ex)
    step = out["steps"][0]
    assert step["status"] == "ok" and step["waited_for"] == "swarm_map:sw-1"
    assert [c[0] for c in ex.calls].count("swarm_status") == 2
