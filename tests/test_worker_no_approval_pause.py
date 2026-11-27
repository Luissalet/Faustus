"""A confined Agora worker has nobody to approve anything: it is told "no" and the turn goes on.

The real case: a worker registered two pieces with hub_agora_piece_add, then called hub_agora_order_undo to
redo them. The run had taken in outside content, so the gate sealed an exact-approval card, the turn ended
in `awaiting_user` and the console showed "Allow this task to continue?". Nobody was there to click it.

Everything below drives the real `stream_agent_loop`. Only the true edges are stubbed: the provider stream,
the tool executor and the MCP manager.
"""
import asyncio
import json
import unittest.mock as mock

import pytest

import src.agent_tools  # noqa: F401  - resolves the circular schema imports first
import src.agent_loop as agent_loop
from src import worker_file_scope
from src.tool_capabilities import ToolGateDecision, ToolRunSecurityContext

OLLAMA_V1 = "http://127.0.0.1:11434/v1/chat/completions"
UNDO = "mcp__agora__hub_agora_order_undo"
PIECE_ADD = "mcp__agora__hub_agora_piece_add"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    for name in ("workspace", "assets", "output"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    worker_file_scope.configure({
        "workspace": str(tmp_path / "workspace"), "read_paths": [str(tmp_path / "assets")],
        "write_paths": [str(tmp_path / "output")], "read_files": [],
    })
    return tmp_path


def call_event(name, arguments):
    return ("data: " + json.dumps({"type": "tool_calls", "calls": [{"name": name, "arguments": json.dumps(arguments)}]}) + "\n\n",
            "data: " + json.dumps({"type": "finish", "finish_reason": "tool_calls"}) + "\n\n")


def run_worker(tmp_path, rounds, gate):
    """Drive the loop with scripted rounds. `gate(tool, content)` is what the run's security gate answers."""
    sent_to_model, executed = [], []
    script = list(rounds)

    async def fake_stream(candidates, messages, **kwargs):
        sent_to_model.append((kwargs.get("tools") or [], messages))
        step = script.pop(0) if script else "Listo."
        if isinstance(step, tuple):
            for chunk in step:
                yield chunk
        else:
            yield "data: " + json.dumps({"delta": step}) + "\n\n"
        yield "data: [DONE]\n\n"

    async def fake_execute(block, *args, **kwargs):
        executed.append(block.tool_type)
        return (block.tool_type, {"output": json.dumps({"ok": True, "undo": "u1234"}), "exit_code": 0})

    def fake_decision_for(self, tool_name, content=None):
        return gate(tool_name, content)

    patches = [
        mock.patch.object(agent_loop, "stream_llm_with_fallback", fake_stream),
        mock.patch.object(agent_loop, "execute_tool_block", fake_execute),
        mock.patch.object(agent_loop, "get_mcp_manager", lambda: None),
        mock.patch.object(agent_loop, "estimate_tokens", lambda *a, **k: 10),
        mock.patch.object(agent_loop, "blocked_tools_for_owner", lambda o: set()),
        mock.patch.object(agent_loop, "_agent_route_tool_mode", lambda *a, **k: (True, False, True)),
        mock.patch.object(ToolRunSecurityContext, "decision_for", fake_decision_for),
    ]
    for patch in patches:
        patch.start()
    try:
        async def drive():
            stream = agent_loop.stream_agent_loop(
                endpoint_url=OLLAMA_V1, model="qwen3.5:9b", messages=[{"role": "user", "content": "Rehaz tus piezas."}],
                headers={}, workspace=str(tmp_path / "workspace"), owner="admin", session_id="s-worker",
                max_rounds=4, context_length=32768,
                relevant_tools={PIECE_ADD, UNDO},
                harness_options={"checkpoints": False, "run_tests": False, "repo_map": False},
            )
            return [chunk async for chunk in stream]

        chunks = asyncio.run(drive())
    finally:
        for patch in patches:
            patch.stop()
    events = []
    for chunk in chunks:
        if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
            try:
                events.append(json.loads(chunk[6:]))
            except json.JSONDecodeError:
                pass
    return events, sent_to_model, executed


def NEEDS_A_PERSON(tool, content=None):
    """What the run's gate says once outside content came in: the exact calls it does not know still need a go-ahead."""
    if tool == PIECE_ADD:
        return ToolGateDecision(True)
    return ToolGateDecision(
        False, f"This run has already taken in content Faustus did not write itself, so '{tool}' needs your go-ahead.")


def test_a_gated_call_in_a_confined_worker_is_refused_not_asked(worker):
    events, sent, executed = run_worker(
        worker, [call_event(PIECE_ADD, {"kind": "document", "title": "Informe"}), call_event(UNDO, {"token": "u1234"}), "Entregado sin deshacer."],
        gate=NEEDS_A_PERSON)
    kinds = [str(e.get("type")) for e in events]
    assert not [k for k in kinds if "ask" in k or "approval" in k or "question" in k], kinds
    assert "awaiting_user" not in json.dumps(events)
    # the turn went on: a third round, with the refusal in front of the model
    assert len(sent) == 3, [m for _, m in sent][-1][-3:]
    last = json.dumps(sent[-1][1], ensure_ascii=False)
    assert "needs the person" in last and "necesita a la persona" in last
    assert PIECE_ADD in executed and UNDO not in executed
    assert any("Entregado sin deshacer." in str(e) for e in events)


def test_order_undo_is_not_offered_to_a_confined_worker(worker):
    _, sent, _ = run_worker(worker, ["Listo."], gate=lambda tool, content=None: ToolGateDecision(True))
    offered = {(s.get("function") or {}).get("name", s.get("name")) for s in sent[0][0]}
    assert UNDO not in offered


def test_order_undo_call_gets_the_replace_hint_not_a_generic_error(worker):
    denial = worker_file_scope.call_denial(UNDO, json.dumps({"token": "u1"}))
    assert denial and "supersedes" in denial and "undo" in denial.lower()


def test_outside_a_worker_the_card_is_still_raised(monkeypatch):
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    assert worker_file_scope.needs_person_denial("anything", "reason") is None


# ---- the first-greeting fast path opens its own ask_user card: same rule there -------------------------------------------------

FENCE = '```ask_user\n{"question": "Which greeting?", "options": [{"label": "Hello"}, {"label": "Hi"}]}\n```'


def run_greeting(monkeypatch, tmp_path):
    from src.foreground_model_routing import FOREGROUND_AVAILABILITY_STATUSES
    from src import question_store

    path = tmp_path / "questions.sqlite3"
    monkeypatch.setattr(question_store, "default_path", lambda: path)
    monkeypatch.setattr(agent_loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(agent_loop, "estimate_tokens", lambda *a, **k: 10)
    monkeypatch.setattr(agent_loop, "_classify_agent_request", lambda messages, latest, **_kw: {
        "low_signal": True, "continuation": False, "domains": [], "retrieval_query": latest})
    monkeypatch.setattr(agent_loop, "_is_casual_low_signal", lambda latest: True)

    async def fake_stream(candidates, messages, **kw):
        yield "data: " + json.dumps({"delta": FENCE}) + "\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", fake_stream)

    async def drive():
        stream = agent_loop.stream_agent_loop(
            "https://selected.example/v1", "selected-model", [{"role": "user", "content": "Hola"}],
            session_id="greeting", owner="tester", relevant_tools=set(),
            fallback_statuses=FOREGROUND_AVAILABILITY_STATUSES, fallback_on_empty=False)
        return [chunk async for chunk in stream]

    chunks = asyncio.run(drive())
    events = []
    for chunk in chunks:
        if chunk.startswith("data: ") and not chunk.startswith("data: [DONE]"):
            try:
                events.append(json.loads(chunk[6:]))
            except json.JSONDecodeError:
                pass
    return events, question_store.list_open(owner="tester")


def test_the_person_still_gets_the_card_on_the_first_greeting(monkeypatch, tmp_path):
    monkeypatch.setattr(worker_file_scope, "_scope", None)
    events, open_questions = run_greeting(monkeypatch, tmp_path)
    cards = [e for e in events if e.get("type") == "ask_user"]
    assert len(cards) == 1 and cards[0]["data"]["question_id"].startswith("qst_")
    assert any(q["question_id"] == cards[0]["data"]["question_id"] for q in open_questions)


def test_a_confined_worker_gets_no_card_and_no_stored_question_on_the_first_greeting(worker, monkeypatch, tmp_path):
    events, open_questions = run_greeting(monkeypatch, tmp_path)
    assert not [e for e in events if e.get("type") == "ask_user"]
    assert open_questions == []
    metrics = next(e["data"] for e in events if e.get("type") == "metrics")
    assert metrics["direct_low_signal"] is True and metrics["tool_calls"] == 0
