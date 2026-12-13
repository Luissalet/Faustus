"""The session benchmark runs offline even through the HTTP and MCP adapters."""
import asyncio
import json
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import middleware
from mcp_servers import memory_server
from routes import benchmark_routes
from src import memory_engine
from src.bench import memory_recall, memory_sessions


@pytest.fixture(scope="module")
def report():
    return memory_recall.run_sessions()


def test_real_retrieval_covers_dated_session_evidence(report):
    probes = {p["key"]: p for p in report["cases"]}
    assert len(probes) == 8
    assert report["leaks"] == 0
    assert report["complete"]["5"] >= 7
    assert report["complete"]["1"] == 2  # two single-fact questions
    for past, present, old, new in [
        ("antes", "ahora", "preferencia", "aviso"),
        ("llaves_antes", "llaves_ahora", "turno", "relevo"),
    ]:
        before, after = probes[past], probes[present]
        assert before["query"] == after["query"]
        assert old in before["ranked"] and new not in before["ranked"]
        assert new in after["ranked"] and old not in after["ranked"]
    evidence = report["evidence"]
    assert len({fact["session"] for fact in evidence.values()}) == 6
    for p in probes.values():
        sessions = {evidence[key]["session"] for key in p["expected"]}
        assert len(sessions) == len(p["expected"])
        for key in p["expected"]:
            fact = evidence[key]
            assert fact["date"] <= p["as_of"]
            assert not fact["until"] or p["as_of"] <= fact["until"]
    assert len(probes["itinerario"]["expected"]) == 3


def test_partial_is_not_complete_and_leaks_count_beyond_cutoff():
    probe = next(p for p in memory_sessions.PROBES if p.key == "llaves_antes")
    case = memory_sessions._score_case(probe, ["sala", "sala", "turno", "relevo", "preferencia"], [1, 2, 3])
    assert case["missing"] == {"1": ["turno"], "2": ["turno"], "3": []}
    assert case["leaks"] == ["relevo", "preferencia"]  # future and expired


def test_cli_is_reproducible_and_preserves_caller_state(report, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(home))
    monkeypatch.setattr(memory_engine, "DATA_DIR", str(home))
    original_uuid = uuid.uuid4
    path = tmp_path / "sessions.json"
    assert memory_recall.main(["--sessions", "--json", str(path)]) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == report
    assert uuid.uuid4 is original_uuid and memory_engine.DATA_DIR == str(home)
    assert not list(home.iterdir())
    with pytest.raises(ValueError):
        memory_recall.compare(report, {"suite": "memory_recall"})


def test_invalid_cutoffs_and_worker_timeout(monkeypatch):
    for cuts in ((), (0,), (-2, 1), (16,)):
        with pytest.raises(ValueError):
            memory_recall.run_sessions(cuts)
    folders = []

    def timeout(args, **kw):
        assert kw["timeout"] == 30
        assert kw["stdin"] == subprocess.DEVNULL  # never inherit the MCP transport
        folders.append(Path(kw["env"]["ODYSSEUS_DATA_DIR"]))
        assert folders[-1].exists()
        raise subprocess.TimeoutExpired(args, 30)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        memory_recall.run_sessions()
    assert not folders[0].exists()


def test_admin_route_and_mcp_use_same_isolated_worker(report, monkeypatch):
    app = FastAPI()
    app.include_router(benchmark_routes.setup_benchmark_routes())
    monkeypatch.setattr(middleware, "auth_disabled", lambda: False)
    client = TestClient(app)
    url = "/api/bench/memory-sessions"
    assert client.post(url).status_code == 403
    monkeypatch.setattr(benchmark_routes, "require_admin", lambda _: None)
    assert client.post(url).json() == report
    monkeypatch.setattr(memory_server, "_ensure_init", lambda: pytest.fail("opened personal memory"))
    name = "memory_bench_sessions"
    assert name in {tool.name for tool in asyncio.run(memory_server.list_tools())}
    assert json.loads(asyncio.run(memory_server.call_tool(name, {}))[0].text) == report

    def failed():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(memory_sessions, "run_sessions", failed)
    assert client.post(url).status_code == 503
    assert "unavailable" in asyncio.run(memory_server.call_tool(name, {}))[0].text
