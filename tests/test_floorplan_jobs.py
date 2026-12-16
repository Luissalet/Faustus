"""The floorplan completed in the background (src/code_graph/floorplan_jobs.py)."""

import json
import re
import threading

import pytest

from src.code_graph import floorplan, floorplan_jobs
from src.context_engine import store as ce_store


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    ce_store.use_path(str(tmp_path / "ce.db"))
    monkeypatch.setattr(floorplan, "CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "repo"
    (root / "app").mkdir(parents=True)
    for n in range(25):
        (root / "app" / f"part_{n:02d}.py").write_text(f'def work_{n}():\n    return {n}\n', encoding="utf-8")
    floorplan_jobs._jobs.clear()
    yield str(root)
    for job in floorplan_jobs._jobs.values():
        job.stop.set()
        job.thread.join(10)
    floorplan_jobs._jobs.clear()
    ce_store.use_path(None)


def _label(prompt):
    return json.dumps({key: "Does one small thing" for key in re.findall(r"^key: (.+)$", prompt, re.M)})


def _wait(root):
    floorplan_jobs._jobs[floorplan_jobs._key(root, "")].thread.join(30)
    return floorplan_jobs.status(root, resolve=False)["job"]


def test_one_start_describes_every_file_in_several_passes(repo):
    first = floorplan_jobs.start(repo, labeler=_label, pass_labels=10, resolve=False)
    assert first["exit_code"] == 0 and first["job"]["state"] in ("running", "done")
    job = _wait(repo)
    assert (job["state"], job["pending"], job["labelled"], job["passes"]) == ("done", 0, 25, 3)
    plan = floorplan.open_plan(repo, resolve=False)["plan"]
    assert plan["stats"]["pending_labels"] == 0


def test_a_second_start_joins_the_run_and_stop_keeps_what_is_done(repo):
    gate, asked = threading.Event(), []

    def slow(prompt):
        asked.append(prompt)
        gate.wait(20)
        return _label(prompt)

    floorplan_jobs.start(repo, labeler=slow, pass_labels=10, resolve=False)
    thread = floorplan_jobs._jobs[floorplan_jobs._key(repo, "")].thread
    floorplan_jobs.start(repo, labeler=slow, pass_labels=10, resolve=False)
    assert floorplan_jobs._jobs[floorplan_jobs._key(repo, "")].thread is thread
    assert floorplan_jobs.stop(repo, resolve=False)["job"]["state"] == "stopping"
    gate.set()
    job = _wait(repo)
    assert job["state"] == "stopped" and job["labelled"] == 10 and job["pending"] == 15
    floorplan_jobs.start(repo, labeler=_label, pass_labels=50, resolve=False)
    assert _wait(repo)["labelled"] == 15


def test_a_model_that_describes_nothing_does_not_loop_for_ever(repo):
    floorplan_jobs.start(repo, labeler=lambda prompt: "{}", pass_labels=10, resolve=False, waits=(0, 0))
    job = _wait(repo)
    assert job["state"] == "waiting" and job["passes"] == 3 and job["note"]


def test_a_run_cut_by_a_restart_says_so(repo):
    path = floorplan_jobs._state_path(repo, "")
    floorplan_jobs.start(repo, labeler=_label, resolve=False)
    _wait(repo)
    state = json.loads(open(path, encoding="utf-8").read())
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({**state, "state": "running", "pid": -1}, handle)
    floorplan_jobs._jobs.clear()
    assert floorplan_jobs.status(repo, resolve=False)["job"]["state"] == "interrupted"
