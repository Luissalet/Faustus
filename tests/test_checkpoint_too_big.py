"""A workspace whose snapshot alone would pass agent_checkpoint_max_repo_mb
(a media library of many small files) is not snapshotted: the checkpoint is
skipped with a reason instead of writing gigabytes into the data folder."""

import shutil

import pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture
def env(tmp_path, monkeypatch):
    d = tmp_path / "data"
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(d))
    import src.constants as consts
    monkeypatch.setattr(consts, "DATA_DIR", str(d), raising=False)
    values = {}
    import src.settings as st
    real = st.get_setting
    monkeypatch.setattr(st, "get_setting", lambda k, default=None: values[k] if k in values else real(k, default),
                        raising=False)
    from src import workspace_checkpoints as wc
    wc._EXCLUDE_CACHE.clear()
    wc._INCLUDED_BYTES.clear()
    wc._SKIPPED.clear()
    ws = tmp_path / "ws"
    ws.mkdir()
    return wc, ws, values


def test_a_normal_workspace_is_measured_and_snapshotted(env):
    wc, ws, _ = env
    (ws / "a.txt").write_text("x" * 1000)
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "big.js").write_text("y" * 50_000)   # excluded folder
    (ws / "clip.mp4").write_bytes(b"z" * 40_000)                  # excluded pattern
    cp = wc.checkpoint(str(ws))
    assert cp and cp["created"]
    assert wc._INCLUDED_BYTES[wc.shadow_dir(str(ws))] == 1000
    assert wc.status(str(ws))["skipped"] is None


def test_a_workspace_over_the_cap_is_skipped_with_a_reason(env):
    wc, ws, values = env
    values["agent_checkpoint_max_repo_mb"] = 0.01          # ~10 KB
    for i in range(5):
        (ws / f"img{i}.png").write_bytes(b"p" * 4_000)      # 20 KB in small files
    assert wc.checkpoint(str(ws)) is None
    skipped = wc.status(str(ws))["skipped"]
    assert skipped["reason"] == "too_big" and skipped["cap_mb"] == 0.01
    # Nothing was written into the shadow repo's object store.
    assert wc._head(wc._norm_root(str(ws))) is None


def test_raising_the_cap_lets_it_through(env):
    wc, ws, values = env
    values["agent_checkpoint_max_repo_mb"] = 0.01
    (ws / "big.svg").write_bytes(b"s" * 30_000)
    assert wc.checkpoint(str(ws)) is None
    values["agent_checkpoint_max_repo_mb"] = 64
    wc._EXCLUDE_CACHE.clear()
    cp = wc.checkpoint(str(ws))
    assert cp and cp["created"]
    assert wc.status(str(ws))["skipped"] is None


def test_the_workspace_gitignore_is_honoured(env):
    # A repository whose ignored data folder is large must still be
    # snapshotted: git never adds what .gitignore names, so it cannot count.
    wc, ws, values = env
    values["agent_checkpoint_max_repo_mb"] = 0.01
    (ws / ".gitignore").write_text("data/\n")
    (ws / "data").mkdir()
    (ws / "data" / "traces.jsonl").write_bytes(b"t" * 60_000)
    (ws / "app.py").write_text("print('hi')\n")
    cp = wc.checkpoint(str(ws))
    assert cp and cp["created"], wc.status(str(ws))["skipped"]
    assert wc._INCLUDED_BYTES[wc.shadow_dir(str(ws))] < 1000


def test_automatic_checkpoint_stops_waiting_for_the_workspace_lock(env):
    wc, ws, _ = env
    root = wc._norm_root(str(ws))
    with wc._lock_for(root):
        result = wc.automatic_checkpoint(str(ws), deadline=wc.time.monotonic() + 0.05)
    assert result == {"skipped": True, "reason": "time_limit"}
    assert not wc.status(str(ws))["present"]


def test_automatic_checkpoint_cannot_publish_an_expired_baseline(env, monkeypatch):
    wc, ws, _ = env
    (ws / "file.txt").write_text("before")
    first = wc.checkpoint(str(ws))
    assert first and first["sha"]
    (ws / "file.txt").write_text("later")
    run = wc._run
    calls = []
    started = wc.time.monotonic()
    now = started
    monkeypatch.setattr(wc.time, "monotonic", lambda: now)

    def expire_at_index(root, args, **kwargs):
        nonlocal now
        calls.append(args[0])
        if args[0] == "add":
            now = started + 2
        return run(root, args, **kwargs)

    monkeypatch.setattr(wc, "_run", expire_at_index)
    assert wc.automatic_checkpoint(str(ws), deadline=started + 1) == {"skipped": True, "reason": "time_limit"}
    assert calls[-1] == "add"
    assert wc._head(wc._norm_root(str(ws))) == first["sha"]
    assert wc.file_at(str(ws), first["sha"], "file.txt") == b"before"


def test_automatic_checkpoint_keeps_small_workspaces_restorable(env):
    wc, ws, _ = env
    target = ws / "file.txt"
    target.write_text("before")
    baseline = wc.automatic_checkpoint(str(ws), deadline=wc.time.monotonic() + 20)
    assert baseline["sha"]
    target.write_text("later")
    restored = wc.restore(str(ws), baseline["sha"], [str(target)])
    assert restored["restored"] == ["file.txt"] and not restored["failed"]
    assert target.read_text() == "before"
