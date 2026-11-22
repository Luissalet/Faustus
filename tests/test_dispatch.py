"""Dispatch — local workers for an outside coordinator (src/dispatch.py,
routes/dispatch_routes.py, mcp_servers/workers_server.py).

The point: Fable (Claude in Cowork / Claude Desktop) plans and reviews; the
mechanical tool loop runs on the local workers and comes back as a few
hundred tokens, never a transcript.
"""
from __future__ import annotations

import asyncio
import json
import sys
import types
from types import SimpleNamespace

import pytest

from src import dispatch

SUBAGENT_REPORT = {
    "id": 0, "name": "w1", "session_id": "child-1", "status": "done", "stop_reason": "complete", "error": None,
    "tool_calls": 7, "failed_calls": 1, "mutations": ["cart.py", "tests/test_cart.py"], "rejections": [],
    "rounds": 4, "static_checks": {"ok": True}, "git": {"clean": False}, "duration_s": 41.2,
    "final_text": "  Added   apply_tax(total, rate)\n\nand its test; 3 passed.  " + "x" * 3000,
    "role": "worker", "files": [], "model": "qwen3.5:9b", "instruction": "add apply_tax",
    "input_tokens": 12000, "output_tokens": 900, "started_at": 1.0, "ended_at": 42.2, "steered": [],
    "supervisor": [],
}
TOOL_RESULT = {
    "output": "…the long report the chat model would read…" * 50,
    "exit_code": 0,
    "subagents": [SUBAGENT_REPORT, dict(SUBAGENT_REPORT, name="w2", status="error", error="timeout", stop_reason="timeout", mutations=[],
                                        final_text="", input_tokens=500, output_tokens=10, tool_calls=2, failed_calls=0)],
    "duration_s": 60.0,
    "lock_conflicts": [{"worker": "w2", "path": "cart.py"}],
    "dropped_tasks": 0,
}


# ── the compact answer ──────────────────────────────────────────────────────

def test_compact_keeps_the_facts_and_drops_the_transcript():
    c = dispatch.compact_from_result(TOOL_RESULT)
    assert [w["name"] for w in c["workers"]] == ["w1", "w2"]
    w1 = c["workers"][0]
    assert w1["files_changed"] == ["cart.py", "tests/test_cart.py"] and w1["rounds"] == 4 and w1["tool_calls"] == 7
    assert w1["summary"].startswith("Added apply_tax(total, rate) and its test; 3 passed.")
    assert len(w1["summary"]) <= dispatch.SUMMARY_CHARS and w1["summary"].endswith("…")
    assert w1["static_checks"] == {"ok": True} and "git" not in w1      # the tree's git state is the job's, once
    assert c["files_changed"] == ["cart.py", "tests/test_cart.py"]
    assert c["totals"] == {"tool_calls": 9, "failed_calls": 1, "rounds": 8, "input_tokens": 12500,
                           "output_tokens": 910, "errors": 1}
    assert c["lock_conflicts"] == ["w2 → cart.py"] and c["exit_code"] == 0
    # the report text — what the in-chat model reads — is not in the answer
    assert "the long report" not in json.dumps(c)
    # a few hundred tokens, not the transcript
    assert len(json.dumps(c)) < 2500


def test_compact_of_nothing_is_empty_not_an_error():
    assert dispatch.compact_from_result(None)["workers"] == []
    assert dispatch.compact_from_result({"error": "boom"})["totals"]["errors"] == 0


# ── build_args goes through the tool's own parser ───────────────────────────

def test_build_args_uses_the_delegation_parser_and_the_dispatch_defaults():
    args = dispatch.build_args({"tasks": ["fix the bug", {"instruction": "add tests", "files": ["t.py"]}],
                                "context": "repo uses pytest", "parallel": False})
    assert [t["instruction"] for t in args["tasks"]] == ["fix the bug", "add tests"]
    assert args["tasks"][1]["files"] == ["t.py"]
    assert args["parallel"] is False and args["shared_context"] == "repo uses pytest"
    assert args["max_rounds"] == dispatch._DEFAULT_MAX_ROUNDS and args["timeout_s"] == dispatch._DEFAULT_TIMEOUT_S
    with pytest.raises(ValueError):
        dispatch.build_args({"tasks": []})
    with pytest.raises(ValueError):
        dispatch.build_args({})


# ── a job end to end, with a fake delegate tool ─────────────────────────────

class _SM:
    def __init__(self):
        self.sessions = {}
        self.messages = []

    def create_session(self, session_id, name, endpoint_url, model, rag=False, owner=None):
        s = SimpleNamespace(id=session_id, name=name, endpoint_url=endpoint_url, model=model, owner=owner, headers=None)
        self.sessions[session_id] = s
        return s

    def get_session(self, sid):
        return self.sessions.get(sid)

    def add_message(self, sid, msg):
        self.messages.append((sid, msg))

    def save_sessions(self):
        self.saved = getattr(self, "saved", 0) + 1


@pytest.fixture
def box(tmp_path, monkeypatch):
    import src.ai_interaction as ai
    from src.agent_tools import subagent_tools as st
    sm = _SM()
    monkeypatch.setattr(ai, "get_session_manager", lambda: sm)
    monkeypatch.setattr(dispatch, "_data_dir", lambda: str(tmp_path / "dispatch"))
    monkeypatch.setattr(dispatch, "resolve_route", lambda owner, model=None: ("http://127.0.0.1:11434/v1", model or "qwen3.5:9b", None))
    state = {"executed": [], "ctx": None, "result": TOOL_RESULT, "delay": 0.0, "workspace_seen": None}

    class FakeTool:
        async def execute(self, content, ctx):
            from src import tool_execution as te
            state["executed"].append(json.loads(content))
            state["ctx"] = ctx
            state["workspace_seen"] = te.get_active_workspace()
            await ctx["progress_cb"]({"subagent": {"event": "started", "name": "w1", "session_id": "child-1"}})
            await ctx["progress_cb"]({"subagent": {"event": "tick", "name": "w1", "round": 2, "elapsed_s": 5, "last_tool": "read_file"}})
            after_progress = state.get("after_progress")
            if after_progress is not None:
                await after_progress()
            if state["delay"]:
                await asyncio.sleep(state["delay"])
            return state["result"]

    monkeypatch.setattr(st, "DelegateAgentsTool", FakeTool)
    dispatch.reset_for_tests()
    (tmp_path / "ws").mkdir()
    state["ws"] = str(tmp_path / "ws")
    state["sm"] = sm
    yield state
    dispatch.reset_for_tests()


def test_start_runs_the_delegation_in_its_own_workers_chat_and_compacts(box):
    async def run():
        job = await dispatch.start("example-user", {"tasks": ["add apply_tax"], "workspace": box["ws"], "model": "qwen3.5:9b"})
        assert job.status in ("queued", "running")
        # The real Git checkpoint and evidence collection are part of this job.
        assert await dispatch.wait(job, 30), (job.status, job.error)
        return job
    job = asyncio.run(run())
    # w2 timed out: the job is honest about it at the top level
    assert job.status == "partial" and job.result is TOOL_RESULT
    assert "1/2 workers done (error)" in job.verdict
    # the delegation payload the tool got is the parsed one
    sent = box["executed"][0]
    assert sent["tasks"][0]["instruction"] == "add apply_tax" and sent["max_rounds"] == dispatch._DEFAULT_MAX_ROUNDS
    # it ran inside a Workers chat of the owner, on the resolved route, with the workspace bound
    assert box["ctx"]["session_id"] == job.session_id and box["ctx"]["owner"] == "example-user"
    sess = box["sm"].sessions[job.session_id]
    assert sess.model == "qwen3.5:9b" and sess.name.startswith("Workers · add apply_tax") and sess.owner == "example-user"
    assert box["workspace_seen"] == box["ws"]
    # the chat opens with a note saying where the job came from…
    assert box["sm"].messages[0][0] == job.session_id and "Dispatched from outside" in box["sm"].messages[0][1].content
    # …and ends with the turn a chat delegation would leave: the board's
    # evidence in tool_events.subagents, so the Workers chat shows the board
    last = box["sm"].messages[-1][1]
    assert last.role == "assistant" and "Dispatched job" in last.content and "changed cart.py" in last.content
    ev = last.metadata["tool_events"][0]
    assert ev["tool"] == "delegate_agents" and ev["dispatch_id"] == job.id and ev["exit_code"] == 1
    assert [r["name"] for r in ev["subagents"]] == ["w1", "w2"] and ev["subagents"][0]["mutations"] == ["cart.py", "tests/test_cart.py"]
    assert box["sm"].saved >= 1
    c = dispatch.compact(job)
    assert c["status"] == "partial" and c["chat_url"] == f"/#{job.session_id}"
    assert c["result"]["workers"][0]["name"] == "w1" and "progress" not in c
    # what Faustus saw on disk (nothing: the fake tool wrote nothing) is
    # the truth; the worker's claim is kept per worker and flagged
    assert c["result"]["changes"]["count"] == 0 and c["result"]["files_changed"] == []
    assert c["result"]["claimed_only"] == ["cart.py", "tests/test_cart.py"]
    assert c["result"]["workers"][0]["files_changed"] == ["cart.py", "tests/test_cart.py"]
    # and the JSON mirror lets it be read after a restart
    dispatch.reset_for_tests()
    again = dispatch.get(job.id)
    assert again is not None and again.status == "partial" and again.result["subagents"][0]["name"] == "w1"
    assert again.verdict == job.verdict and dispatch.compact(again)["result"]["claimed_only"] == ["cart.py", "tests/test_cart.py"]


def test_progress_is_visible_while_running_and_wait_times_out_honestly(box):
    async def run():
        progress_published = asyncio.Event()
        allow_completion = asyncio.Event()

        async def pause_after_progress():
            progress_published.set()
            await allow_completion.wait()

        box["after_progress"] = pause_after_progress
        job = await dispatch.start("example-user", {"tasks": ["slow"], "workspace": box["ws"]})
        try:
            await asyncio.wait_for(progress_published.wait(), timeout=30)
            c = dispatch.compact(job)
            assert c["status"] == "running" and c["progress"]["w1"]["last_event"] == "tick"
            assert c["progress"]["w1"]["round"] == 2 and c["progress"]["w1"]["last_tool"] == "read_file"
            assert await dispatch.wait(job, 0.05) is False
        finally:
            allow_completion.set()
        assert await dispatch.wait(job, 30), (job.status, job.error)
        return job
    job = asyncio.run(run())
    assert job.status == "partial"


def test_cancel_stops_a_running_job(box):
    box["delay"] = 5

    async def run():
        job = await dispatch.start("example-user", {"tasks": ["slow"], "workspace": box["ws"]})
        await asyncio.sleep(0.1)
        assert dispatch.cancel(job) is True
        assert job.status == "cancelling"           # until the workers have unwound
        assert await dispatch.wait(job, 2) is True
        return job
    job = asyncio.run(run())
    assert job.status == "cancelled" and dispatch.cancel(job) is False and job.verdict.startswith("cancelled")


def test_a_bad_workspace_is_refused_before_anything_starts(box):
    with pytest.raises(ValueError):
        asyncio.run(dispatch.start("example-user", {"tasks": ["x"], "workspace": box["ws"] + "-missing"}))
    assert not box["executed"]


def test_a_job_interrupted_by_a_restart_says_so(box, tmp_path):
    """The JSON mirror of a job that was still running when the process died
    says `running`; read back after a restart that is `interrupted`, never
    `done`, and never a job that looks alive."""
    async def run():
        box["delay"] = 5
        job = await dispatch.start("example-user", {"tasks": ["slow"], "workspace": box["ws"]})
        await asyncio.sleep(0.1)
        job._persist()                   # what is on disk while it runs
        dispatch.reset_for_tests()       # "the server restarted": memory gone, file left
        again = dispatch.get(job.id)
        assert again is not None and again.status == "interrupted" and again.result is None
        assert dispatch.list_jobs("example-user")[0]["id"] == job.id
        assert dispatch.compact(again)["status"] == "interrupted"
        job.task.cancel()
        await asyncio.sleep(0.05)
    asyncio.run(run())


# ── the route ───────────────────────────────────────────────────────────────

def _client(monkeypatch, *, token_scopes=None, cookie_user="example-user"):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.dispatch_routes as dr

    app = FastAPI()

    @app.middleware("http")
    async def stamp(request, call_next):
        if token_scopes is not None:
            request.state.api_token = True
            request.state.api_token_scopes = list(token_scopes)
            request.state.api_token_owner = "example-user"
        else:
            request.state.current_user = cookie_user
        return await call_next(request)

    monkeypatch.setattr(dr, "require_user", lambda request: getattr(request.state, "current_user", None) or "")
    monkeypatch.setattr(dr, "_is_admin", lambda owner: True)
    app.include_router(dr.setup_dispatch_routes())
    # entered: one event loop for the client's lifetime, so the background
    # job task survives the POST that started it (as under uvicorn)
    client = TestClient(app).__enter__()
    _OPEN_CLIENTS.append(client)
    return client


_OPEN_CLIENTS = []


@pytest.fixture(autouse=True)
def _close_clients():
    yield
    while _OPEN_CLIENTS:
        try:
            _OPEN_CLIENTS.pop().__exit__(None, None, None)
        except Exception:
            pass


def test_route_needs_the_dispatch_scope_on_an_api_token(box, monkeypatch):
    c = _client(monkeypatch, token_scopes=["chat"])
    assert c.post("/api/dispatch", json={"tasks": ["x"], "workspace": box["ws"]}).status_code == 403
    assert c.get("/api/dispatch").status_code == 403


def test_route_runs_a_job_for_a_token_with_the_scope_and_hides_other_owners(box, monkeypatch):
    c = _client(monkeypatch, token_scopes=["agents:dispatch"])
    r = c.post("/api/dispatch", json={"tasks": ["add apply_tax"], "workspace": box["ws"]})
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    r = c.get(f"/api/dispatch/{job_id}/wait?timeout=30")
    assert r.status_code == 200 and r.json()["status"] == "partial"
    assert r.json()["result"]["workers"][0]["files_changed"] == ["cart.py", "tests/test_cart.py"]
    assert c.get("/api/dispatch").json()["jobs"][0]["id"] == job_id
    evs = c.get(f"/api/dispatch/{job_id}/events").json()["events"]
    assert [e["event"] for e in evs[:3]] == ["job", "job", "started"] and evs[0]["message"] == "checkpointing the workspace"
    # another user's cookie session does not see it
    other = _client(monkeypatch, cookie_user="eve")
    assert other.get(f"/api/dispatch/{job_id}").status_code == 404
    assert other.get("/api/dispatch").json()["jobs"] == []
    # bad requests are 400s with a reason, not 500s
    r = c.post("/api/dispatch", json={"tasks": [], "workspace": box["ws"]})
    assert r.status_code == 400 and "tasks" in r.json()["detail"]
    assert c.post("/api/dispatch", json={"tasks": ["x"], "workspace": box["ws"] + "-nope"}).status_code == 400
    assert c.get("/api/dispatch/zzzz").status_code == 404


def test_the_token_profile_and_scope_exist():
    from routes import api_token_routes as atr
    assert "agents:dispatch" in atr.ALLOWED_SCOPES
    assert atr.TOKEN_PROFILES["fable_workers"] == ["agents:dispatch"]
    assert atr._normalize_scopes(profile="fable_workers") == ["agents:dispatch"]


@pytest.mark.asyncio
async def test_app_api_cannot_dispatch_from_inside_a_chat(monkeypatch):
    import httpx
    from src.tool_implementations import do_app_api

    class Unexpected:
        def __init__(self, *a, **k):
            raise AssertionError("must be refused before any loopback call")

    monkeypatch.setattr(httpx, "AsyncClient", Unexpected)
    result = await do_app_api(json.dumps({"action": "call", "method": "POST", "path": "/api/dispatch",
                                          "body": {"tasks": ["x"]}}), owner="admin")
    assert result["exit_code"] == 1 and "delegate_agents" in result["error"]


# ── the MCP server's rendering (no network) ─────────────────────────────────

def _load_workers_server(monkeypatch):
    # the mcp package may not be installed here: stub the three names it imports
    mcp = types.ModuleType("mcp")
    srv = types.ModuleType("mcp.server")
    stdio = types.ModuleType("mcp.server.stdio")
    typesmod = types.ModuleType("mcp.types")

    class Server:
        def __init__(self, name):
            self.name = name

        def list_tools(self):
            return lambda f: f

        def call_tool(self):
            return lambda f: f

    srv.Server = Server
    stdio.stdio_server = None
    typesmod.Tool = lambda **kw: SimpleNamespace(**kw)
    typesmod.TextContent = lambda **kw: SimpleNamespace(**kw)
    for name, mod in (("mcp", mcp), ("mcp.server", srv), ("mcp.server.stdio", stdio), ("mcp.types", typesmod)):
        monkeypatch.setitem(sys.modules, name, mod)
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("workers_server_under_test",
                                                  Path(__file__).resolve().parents[1] / "mcp_servers" / "workers_server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mcp_render_is_one_glance_and_names_the_board(monkeypatch):
    ws = _load_workers_server(monkeypatch)
    job = {"id": "abc123def456", "status": "done", "title": "Workers · add apply_tax", "workspace": "D:/proj",
           "model": "qwen3.5:9b", "duration_s": 60.0, "chat_url": "/#sess-1",
           "result": dispatch.compact_from_result(TOOL_RESULT)}
    text = ws.render(job)
    assert text.startswith("job abc123def456 · done · Workers · add apply_tax")
    assert "board: http://127.0.0.1:7000/#sess-1" in text
    assert "[w1] done · 4 rounds · 7 tools (1 failed) · 12000/900 tok" in text
    assert "claims: cart.py, tests/test_cart.py" in text and "says: Added apply_tax" in text
    assert "[w2] error (timeout)" in text and "error: timeout" in text
    assert "lock conflicts: w2 → cart.py" in text
    assert "totals: 9 tool calls, 8 rounds, 12500/910 local tokens, 1 errors" in text
    assert "the long report" not in text
    running = {"id": "abc123def456", "status": "running", "title": "t", "progress": {
        "w1": {"last_event": "tick", "round": 3, "last_tool": "bash", "elapsed_s": 40, "stalled": True, "stall_reason": "idle"}}}
    assert "w1: tick · round 3 · tool bash · 40 s · STALLED (idle)" in ws.render(running)
    # The roster is pinned as "nothing was LOST", not as "this is the list".
    # An exact list caducates the day a feature adds a tool — which is exactly
    # what happened here, silently, for two phases. What actually matters to a
    # coordinator already talking to this server is that no name it learned
    # disappears or changes, so that is what is asserted.
    names = [t.name for t in ws.TOOLS]
    assert len(names) == len(set(names)), f"a tool name is registered twice: {names}"
    for pinned in ["dispatch_workers", "workers_wait", "workers_wait_for", "workers_status",
                   "workers_events", "workers_cancel", "workers_guide", "workers_list",
                   "objectives_list", "guard_explain", "memory_pack", "objectives_apply"]:
        assert pinned in names, f"the MCP server dropped or renamed {pinned}"


def test_models_fit_gives_the_coordinator_the_size_not_only_the_verdict(monkeypatch):
    """A coordinator names a `model` per task with nothing to judge it by.

    The picker's own complaint, one layer down: "no room" without a number is
    a verdict nobody can act on. And a model that does not fit is not
    refused — it runs on the CPU at a tenth of the speed — so the only symptom
    is a job that takes ten times longer and never says why.
    """
    ws = _load_workers_server(monkeypatch)
    GIB = 1024 ** 3
    text = ws.render_models_fit({
        "vram": {"supported": True, "name": "RTX 4070 Ti + RTX 5060 Ti", "count": 2,
                 "budget_bytes": int(26.4 * GIB), "total_bytes": int(27.9 * GIB)},
        "models": {
            "qwen3.5:9b": {"size_bytes": int(6.1 * GIB), "state": "fits", "digest": "aaa"},
            "qwen3.8:27b-q8_0": {"size_bytes": int(27.9 * GIB), "state": "over", "digest": "bbb"},
            "qwen3.8:27b-q4_K_M": {"size_bytes": int(16.5 * GIB), "state": "fits", "split": True, "digest": "ccc"},
            "claude-sonnet-4-5:latest": {"size_bytes": int(16.5 * GIB), "state": "fits", "digest": "ccc"},
        },
    })
    assert "26.4 GB usable across 2 GPUs of 27.9 GB" in text
    assert "6.1 GB  qwen3.5:9b" in text
    assert "NO ROOM" in text and "27.9 GB  qwen3.8:27b-q8_0" in text
    assert "splits across the cards" in text
    # One blob under two names: switching between them is a no-op, and the
    # two identical sizes would otherwise read as a coincidence.
    assert "same weights as qwen3.8:27b-q4_K_M" in text
    assert "same weights as claude-sonnet-4-5:latest" in text
    # No card: the sizes are still facts, the verdict is not invented.
    bare = ws.render_models_fit({"vram": {"supported": False, "reason": "nvidia-smi not found"},
                                 "models": {"qwen3.5:9b": {"size_bytes": int(6.1 * GIB)}}})
    assert "no VRAM reading" in bare and "nvidia-smi not found" in bare
    assert "6.1 GB  qwen3.5:9b" in bare
    assert "fits" not in bare and "NO ROOM" not in bare
    assert "models_fit" in [t.name for t in ws.TOOLS]


def test_the_guide_is_served_to_token_holders_and_says_the_essentials(box, monkeypatch):
    c = _client(monkeypatch, token_scopes=["agents:dispatch"])
    r = c.get("/api/dispatch/guide")
    assert r.status_code == 200
    g = r.json()["guide"]
    for must in ("Self-contained", "parallel", "workspace", "files_changed", "never the transcript",
                 "plan → dispatch → wait (again if still running)", "`verify`", "claimed_only", "wait_again"):
        assert must in g, must
    assert _client(monkeypatch, token_scopes=["chat"]).get("/api/dispatch/guide").status_code == 403


def test_resolve_route_prefers_the_configured_dispatch_model_over_the_default(monkeypatch):
    """`dispatch_model` without `dispatch_endpoint_id` — the common case —
    must beat the utility/default model resolve_endpoint hands back (seen
    live: the 29 GB default model picked up a dispatched job)."""
    import src.endpoint_resolver as er
    from src import settings as settings_mod
    monkeypatch.setattr(er, "resolve_endpoint", lambda prefix, owner=None: ("http://127.0.0.1:11434/v1", "qwen3.8:27b-q8_0", None))
    monkeypatch.setattr(settings_mod, "get_setting", lambda key, default=None: {"dispatch_model": "qwen3.5:9b"}.get(key, default))
    assert dispatch.resolve_route("example-user") == ("http://127.0.0.1:11434/v1", "qwen3.5:9b", None)
    # the request's own model still wins
    assert dispatch.resolve_route("example-user", "tiny:1b")[1] == "tiny:1b"
    monkeypatch.setattr(settings_mod, "get_setting", lambda key, default=None: default)
    assert dispatch.resolve_route("example-user")[1] == "qwen3.8:27b-q8_0"


def test_config_route_says_where_a_job_would_run(box, monkeypatch):
    c = _client(monkeypatch, token_scopes=["agents:dispatch"])
    assert c.get("/api/dispatch/config").json() == {"model": "qwen3.5:9b", "server": "127.0.0.1:11434", "error": "", "verifier": None}
    # with a workspace: the verifier Faustus would run there (none in an empty folder)
    v = c.get("/api/dispatch/config", params={"workspace": box["ws"]}).json()["verifier"]
    assert v == {"mode": "auto", "label": "", "kind": ""}
    import pathlib
    (pathlib.Path(box["ws"]) / "tests").mkdir()
    (pathlib.Path(box["ws"]) / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    v = c.get("/api/dispatch/config", params={"workspace": box["ws"]}).json()["verifier"]
    assert v["kind"] == "pytest" and "pytest" in v["label"]
    monkeypatch.setattr(dispatch, "resolve_route", lambda owner, model=None: (_ for _ in ()).throw(ValueError("no model configured for dispatch")))
    assert c.get("/api/dispatch/config").json()["error"] == "no model configured for dispatch"


def test_the_workers_skill_ships_inside_the_claude_code_bundle(monkeypatch):
    """ExampleUser: "guárdala en una carpeta localizable" (dicho cuando el fork aún
    llevaba el nombre de upstream). The skill lives next to the `odysseus` one,
    so /api/claude/plugin.zip (Settings → Integrations → Add a Claude Agent)
    drops it into ~/.claude/skills/ too."""
    import io
    import zipfile
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.codex_routes as cr

    repo = Path(__file__).resolve().parents[1]
    skill = repo / "integrations" / "claude" / "skills" / "faustus-workers" / "SKILL.md"
    assert skill.is_file() and "faustus-workers" in skill.read_text(encoding="utf-8")
    assert (repo / "integrations" / "faustus-workers" / "README.md").read_text(encoding="utf-8").count("integrations/claude/skills/faustus-workers") >= 1
    monkeypatch.setattr(cr, "require_authenticated_request", lambda request: None)
    app = FastAPI()
    app.include_router(cr.setup_claude_routes())
    r = TestClient(app).get("/api/claude/plugin.zip")
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert "skills/faustus-workers/SKILL.md" in names and "skills/odysseus/SKILL.md" in names


def test_a_worker_model_runs_where_it_is_served(monkeypatch):
    """`dispatch_model` without an endpoint: sent to the endpoint that lists
    it; dropped when the fallback server lists its models and not this one
    (a llama-server would answer as its own model under the other's name)."""
    import src.endpoint_resolver as er
    from src import settings as settings_mod
    monkeypatch.setattr(er, "resolve_endpoint", lambda prefix, owner=None: ("http://127.0.0.1:8082/v1", "qwen2.5-3b-helper", None))
    monkeypatch.setattr(settings_mod, "get_setting", lambda key, default=None: {"dispatch_model": "qwen3.5:9b"}.get(key, default))
    monkeypatch.setattr(er, "endpoint_id_serving", lambda model, owner=None: None)
    monkeypatch.setattr(er, "models_listed_at", lambda url, owner=None: ["qwen2.5-3b-helper"])
    assert dispatch.resolve_route("example-user") == ("http://127.0.0.1:8082/v1", "qwen2.5-3b-helper", None)
    monkeypatch.setattr(er, "endpoint_id_serving", lambda model, owner=None: "ep-ollama")
    monkeypatch.setattr(er, "resolve_endpoint_by_id", lambda ep, model=None, owner=None, **k: ("http://127.0.0.1:11434/v1", model, None))
    assert dispatch.resolve_route("example-user") == ("http://127.0.0.1:11434/v1", "qwen3.5:9b", None)


def test_workers_server_reads_a_chats_usage_and_turn_review(monkeypatch):
    ws = _load_workers_server(monkeypatch)
    names = {t.name for t in ws.TOOLS}
    assert {"session_usage", "turn_review"} <= names
    calls = []

    def fake_request(method, path, body=None, timeout=None, **kw):
        calls.append((method, path))
        if path.endswith("/usage"):
            return {"total": {"turns": 2, "steps": 9, "input_tokens": 1000, "cache_hit_percent": 80.0},
                    "by_model": {"qwen": {"turns": 2}}, "context": None}
        return {"markdown": "### Turn -1: fix it\\n- **finding**: `bash` failed 2 times the same way"}
    monkeypatch.setattr(ws, "_request", fake_request)
    import asyncio
    usage = asyncio.run(ws.call_tool("session_usage", {"session_id": "s1"}))[0].text
    assert "2 turns" in usage and "80.0 % prompt from cache" in usage
    review = asyncio.run(ws.call_tool("turn_review", {"session_id": "s1", "turns": 3}))[0].text
    assert "finding" in review
    assert calls == [("GET", "/api/session/s1/usage"), ("GET", "/api/session/s1/turn_review?turns=3")]


def test_workers_server_lists_a_chats_earlier_answers(monkeypatch):
    ws = _load_workers_server(monkeypatch)
    assert "answer_versions" in {t.name for t in ws.TOOLS}
    calls = []

    def fake_request(method, path, body=None, timeout=None, **kw):
        calls.append((method, path))
        return {"alternatives": {"2": [
            {"id": "v1", "created_at": 1790000000, "reason": "regenerate", "model": "qwen", "same_question": True,
             "question": "q", "answer": "first try " * 100},
            {"id": "v2", "created_at": 1790000100, "reason": "edit", "same_question": False,
             "question": "the question as first asked", "answer": "second"},
        ]}}
    monkeypatch.setattr(ws, "_request", fake_request)
    import asyncio
    out = asyncio.run(ws.call_tool("answer_versions", {"session_id": "s1", "chars": 80}))[0].text
    assert "Question at message 2: 2 earlier answer(s)" in out
    assert "version `v1` · regenerate" in out and "· qwen" in out and "…" in out
    assert "asked as: the question as first asked" in out
    assert calls == [("GET", "/api/session/s1/alternatives")]
    monkeypatch.setattr(ws, "_request", lambda *a, **k: {"alternatives": {}})
    assert "No earlier answers" in asyncio.run(ws.call_tool("answer_versions", {"session_id": "s1"}))[0].text
