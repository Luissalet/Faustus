"""#4241/#4242: the orphan-tmux sweep must reach SSH through ssh_trust.

`_sync_sweep_orphans` used to build three of its four ssh calls from a name
(`ssh_base`) that only exists in a different function's scope. Every one of
those calls sat inside `try/except Exception`, so the NameError was swallowed
and the pane capture, the run script and the pane command all came back empty
— the sweep adopted sessions blind.

`_sync_sweep_orphans` is a local of `setup_cookbook_routes()` and is only
reachable at runtime, so these tests drive it the way the app does: through
`GET /api/cookbook/tasks/status`, which calls `_cookbook_tasks_status_sync`,
which calls `_maybe_sweep_orphans`, which starts the sweep in a thread named
`orphan-sweep`. The test joins that thread and then inspects the argv the fake
`run_hidden` recorded. No network, no ssh binary, no tmux.

They fail on the old code (no argv for capture-pane / cat / list-panes is ever
recorded) and pass once each call is built with `ssh_trust.ssh_argv`.
"""

import asyncio
import json
import threading
from pathlib import Path

import pytest
from fastapi import Request

from routes import cookbook_routes
from routes.cookbook_routes import setup_cookbook_routes

HOST = "gpu-box.example"
DOWNLOAD_SID = "cookbook-abc"
# A second, non-`cookbook-` session: the download branch ends in `continue`,
# so `list-panes` is only reached for a session that is not a download.
SERVE_SID = "serve-abc"
SWEEP_THREAD = "orphan-sweep"


class _FakeCompleted:
    """The slice of subprocess.CompletedProcess the sweep actually reads."""

    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _remote_command(argv):
    """The remote command is the last element ssh_argv appends."""
    return argv[-1] if argv else ""


def _fake_run_hidden(recorded):
    """Answer each ssh call the sweep makes, keyed by its remote command."""

    def _run(argv, **kwargs):
        recorded.append(list(argv))
        remote = _remote_command(argv)
        if "capture-pane" in remote:
            if DOWNLOAD_SID in remote:
                return _FakeCompleted(
                    "Downloading model.safetensors: 100%|##########| 1.0G\n"
                    "DOWNLOAD_OK\n"
                )
            return _FakeCompleted("model   /models/foo\n--port 8000\n")
        if remote.startswith("cat "):
            return _FakeCompleted("repo_id = 'org/name'\n")
        if "list-panes" in remote:
            return _FakeCompleted("python\n")
        if remote.rstrip().endswith(" ls"):
            return _FakeCompleted(f"{DOWNLOAD_SID}: 1 windows (created Mon)\n"
                                  f"{SERVE_SID}: 1 windows (created Mon)\n")
        return _FakeCompleted("")

    return _run


def _request():
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/api/cookbook/tasks/status",
        "headers": [],
        "state": {},
    })


def _write_state(state_path, tasks):
    state_path.write_text(
        json.dumps({"tasks": tasks, "env": {"servers": [{"host": HOST, "port": "22"}]}}),
        encoding="utf-8",
    )


@pytest.fixture
def sweep_harness(monkeypatch, tmp_path):
    """A real router bound to a throwaway state file and a recording run_hidden."""
    state_path = tmp_path / "cookbook_state.json"
    _write_state(state_path, [])
    monkeypatch.setattr(cookbook_routes, "COOKBOOK_STATE_FILE", str(state_path))
    monkeypatch.setenv("FAUSTUS_SSH_KNOWN_HOSTS", str(tmp_path / "known_hosts"))
    monkeypatch.setattr(cookbook_routes, "require_admin", lambda request: None)
    recorded = []
    monkeypatch.setattr(cookbook_routes, "run_hidden", _fake_run_hidden(recorded))

    router = setup_cookbook_routes()
    matches = [
        r for r in router.routes
        if getattr(r, "path", "") == "/api/cookbook/tasks/status"
    ]
    assert matches, "the tasks/status route disappeared"
    return matches[-1].endpoint, recorded, state_path


def _run_sweep(endpoint):
    """Hit the status endpoint and wait for the sweep thread it starts."""
    asyncio.run(endpoint(_request()))
    for thread in threading.enumerate():
        if thread.name == SWEEP_THREAD:
            thread.join(timeout=10)


def test_sweep_captures_the_pane_over_ssh(sweep_harness):
    endpoint, recorded, _ = sweep_harness

    _run_sweep(endpoint)

    captures = [a for a in recorded if "capture-pane" in _remote_command(a)]
    assert captures, "capture-pane was never sent over ssh"
    assert any(f"-t {DOWNLOAD_SID}" in _remote_command(a) for a in captures)


def test_sweep_reads_the_run_script_over_ssh(sweep_harness):
    endpoint, recorded, _ = sweep_harness

    _run_sweep(endpoint)

    cats = [a for a in recorded if _remote_command(a).startswith("cat ")]
    assert cats, "the run script was never read over ssh"
    assert any(f".{DOWNLOAD_SID}_run.sh" in _remote_command(a) for a in cats)


def test_sweep_asks_for_the_pane_command_over_ssh(sweep_harness):
    endpoint, recorded, _ = sweep_harness

    _run_sweep(endpoint)

    panes = [a for a in recorded if "list-panes" in _remote_command(a)]
    assert panes, "list-panes was never sent over ssh"
    assert any(f"-t {SERVE_SID}" in _remote_command(a) for a in panes)
    assert any("#{pane_current_command}" in _remote_command(a) for a in panes)


def test_every_call_goes_through_ssh_trust(sweep_harness):
    """ssh_argv is the only sanctioned path: ssh, the trust options, the host."""
    endpoint, recorded, _ = sweep_harness

    _run_sweep(endpoint)

    assert recorded, "the sweep made no ssh call at all"
    for argv in recorded:
        assert argv[0] == "ssh", argv
        assert "-o" in argv and "ConnectTimeout=4" in argv, argv
        assert HOST in argv, argv


def test_the_fabricated_output_is_actually_consumed(sweep_harness):
    """No NameError is swallowed: the pane and script text reach the tasks."""
    endpoint, _recorded, state_path = sweep_harness

    _run_sweep(endpoint)

    written = json.loads(Path(state_path).read_text(encoding="utf-8"))
    by_sid = {t.get("sessionId"): t for t in written["tasks"]}
    assert DOWNLOAD_SID in by_sid, written
    assert by_sid[DOWNLOAD_SID]["payload"]["repo_id"] == "org/name"
    assert by_sid[DOWNLOAD_SID]["status"] == "completed"
    assert SERVE_SID in by_sid, written
    assert by_sid[SERVE_SID]["payload"]["port"] == 8000


def test_a_known_session_is_not_probed_again(sweep_harness):
    """The sweep still skips sessions it already tracks."""
    endpoint, recorded, state_path = sweep_harness
    # Terminal status keeps the endpoint's own per-task probe out of the way,
    # so every capture-pane/list-panes argv here would come from the sweep.
    _write_state(state_path, [
        {"sessionId": DOWNLOAD_SID, "status": "stopped"},
        {"sessionId": SERVE_SID, "status": "stopped"},
    ])

    _run_sweep(endpoint)

    assert not [a for a in recorded if "capture-pane" in _remote_command(a)]
    assert not [a for a in recorded if "list-panes" in _remote_command(a)]