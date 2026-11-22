"""A dedicated worker may submit the production task explicitly bound at launch."""
from dataclasses import replace

import pytest

from src import worker_file_scope
from src.coordination.authority import authorize
from src.coordination.bindings import Binding, CoordinationError


def test_scoped_worker_claims_and_submits_only_its_bound_no_repo_task(monkeypatch):
    monkeypatch.setattr(worker_file_scope, "current", lambda: object())
    binding = Binding("binding", "owner", "project", "session", "agora", "faustus-fixture",
                      ("claim", "submit"), thread_ids=(8,))
    task = {"id": 10, "thread_id": 8, "repo": "", "paths": [], "status": "open", "owner": ""}
    assert authorize(binding, "claim", {"task_id": 10}, task=task)["locks"] == []
    owned = {**task, "owner": binding.actor, "status": "claimed"}
    submit = {"task_id": 10, "summary": "Fixture output is ready."}
    assert authorize(binding, "submit", submit, task=owned) == submit

    with pytest.raises(CoordinationError, match="outside the coordination scope"):
        authorize(replace(binding, thread_ids=(9,)), "claim", {"task_id": 10}, task=task)
    with pytest.raises(CoordinationError, match="outside the coordination scope"):
        authorize(binding, "claim", {"task_id": 10}, task={**task, "repo": "other"})
    with pytest.raises(CoordinationError, match="needs no path locks"):
        authorize(binding, "claim", {"task_id": 10, "locks": ["path:other/file"]}, task=task)
    with pytest.raises(CoordinationError, match="not owned"):
        authorize(binding, "submit", submit, task=task)
