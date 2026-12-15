"""Preserve local recovery inputs before ordinary queries open them for writing."""
import asyncio
from contextlib import closing
import json
import sqlite3

import pytest

from src.recovery_source import RecoverySource


@pytest.fixture
def damaged(tmp_path):
    db = tmp_path / "records.db"
    wal = tmp_path / "records.db-wal"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE notes (id INTEGER)")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT INTO notes VALUES (1)")
        conn.commit()
        base, journal = db.read_bytes(), wal.read_bytes()
    db.write_bytes(base)
    wal.write_bytes(b"BAD!" + journal[4:])
    return db, wal


@pytest.mark.parametrize("tool,command", [
    ("bash", 'sqlite3 records.db ".schema"'),
    ("bash", 'ls; sqlite3 -batch "records.db" "SELECT * FROM notes"'),
    ("bash", """python3 -c "import sqlite3; sqlite3.connect('records.db')" """),
    ("bash", "python3 - <<'PY'\nimport sqlite3\nsqlite3.connect('records.db')\nPY"),
    ("python", "import sqlite3\nsqlite3.connect(database='records.db')"),
])
def test_defer_same_batch_and_leave_later_decision_open(damaged, tool, command):
    db, wal = damaged
    before = db.read_bytes(), wal.read_bytes()
    guard = RecoverySource("Recupera los datos dañados.", str(db.parent))
    for _ in range(2):
        notice = asyncio.run(guard.notice(tool, command, 1))
        assert wal.name in notice and str(len(before[1])) in notice and "mode=ro" in notice
    assert not asyncio.run(guard.notice(tool, command, 2))
    assert (db.read_bytes(), wal.read_bytes()) == before


def test_ignore_normal_work_read_only_access_and_unrelated_paths(damaged):
    db, wal = damaged
    command = 'sqlite3 records.db ".tables"'
    normal = RecoverySource("List my tables.", str(db.parent))
    assert not asyncio.run(normal.notice("bash", command, 1))
    guard = RecoverySource("Recover damaged data.", str(db.parent))
    for safe in ('sqlite3 -readonly records.db ".schema"', "cat records.db-wal",
                 "sqlite3.connect('file:records.db?mode=ro', uri=True)",
                 "cd ../elsewhere && " + command, "sqlite3 backup.db .schema"):
        assert not asyncio.run(guard.notice("bash", safe, 1))
    for magic in (b"", b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
        wal.write_bytes(magic)
        assert not asyncio.run(guard.notice("bash", command, 1))
    wal.write_bytes(b"BAD!")
    db.write_bytes(b"plain file")
    assert not asyncio.run(guard.notice("bash", command, 1))


def test_literal_paths_stay_in_workspace(damaged, tmp_path):
    db, _ = damaged
    other = tmp_path / "separate"
    other.mkdir()
    guard = RecoverySource("Repair database", str(other))
    assert not asyncio.run(guard.notice("bash", f'sqlite3 "{db}" .tables', 1))
    assert not asyncio.run(guard.notice("bash", "sqlite3 ../records.db .tables", 1))
    guard = RecoverySource("Repair database", str(tmp_path))
    assert asyncio.run(guard.notice("bash", f'cd "{tmp_path}" && sqlite3 records.db .tables', 1))


def test_unattended_native_batch_preserves_journal_and_reports_reason(damaged, monkeypatch):
    from src import agent_loop, tool_capabilities, tool_execution

    db, wal = damaged
    before = wal.read_bytes()
    seen = []

    async def stream(candidates, messages, **kwargs):
        seen.append(list(messages))
        if len(seen) == 1:
            calls = [
                {"name": "bash", "arguments": json.dumps({"command": "pwd"}), "id": "probe"},
                {"name": "python", "arguments": json.dumps({
                    "code": "import sqlite3\nsqlite3.connect('records.db').execute('SELECT * FROM notes').fetchall()",
                }), "id": "open_db"},
            ]
            event = {"type": "tool_calls", "calls": calls}
        else:
            event = {"delta": "The original journal is still present."}
        yield "data: " + json.dumps(event) + "\n\n"
        reason = "tool_calls" if len(seen) == 1 else "stop"
        yield "data: " + json.dumps({"type": "finish", "finish_reason": reason}) + "\n\n"

    async def run():
        return [chunk async for chunk in agent_loop.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "fake-coder",
            [{"role": "user", "content": "Recover the damaged database in this folder."}],
            workspace=str(db.parent), unattended=True, max_rounds=3, relevant_tools={"bash", "python"},
        )]

    monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", stream)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
    monkeypatch.setattr(tool_capabilities, "tool_approval_mode", lambda: "full")
    chunks = asyncio.run(run())
    assert wal.read_bytes() == before
    assert any("invalid SQLite WAL header" in str(m.get("content")) and m.get("tool_call_id") == "open_db"
               for m in seen[1])
    assert not any('"tool_start"' in chunk and '"open_db"' in chunk for chunk in chunks)
