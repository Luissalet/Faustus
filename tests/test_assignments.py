"""Resumable assignments and their reuse (src/assignments.py). The Hub and the apps are doubles."""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_servers import memory_server
from routes import assignments_routes
from src import assignments, constants, family_memory

REPORT = {"uri": "hoard://writer/project/amber", "revision": "r1"}
PLAN = {
    "assignment_id": "amber-report", "goal": "Quarterly report of the amber workshop", "result_kind": "report",
    "inputs": {"quarter": "2026-Q3"},
    "steps": [
        {"id": "data", "expected": "The quarter's table", "app": "nightingale", "tool": "table_from_source",
         "arguments": {"payload": {"quarter": {"$input": "quarter"}}},
         "checks": [{"key": "rows", "field": "/details/rows", "op": "gte", "expected": 1}]},
        {"id": "reading", "expected": "Three findings", "instruction": "Read the table and write the findings", "needs": ["data"],
         "checks": [{"key": "three", "field": "/findings", "op": "exists"}]},
        {"id": "draft", "expected": "An editable draft", "app": "writer", "tool": "draft_from_evidence",
         "arguments": {"payload": {"table": {"$result": "data"}, "findings": {"$result": "reading"}, "tone": "plain"}}},
    ]}


class Family:
    """Two apps on the delivery contract and the memory's procedure examples."""

    def __init__(self):
        self.sent, self.receipts, self.examples, self.lose = [], {}, [], set()
        self.tools = {"nightingale": {"table_from_source": {"properties": {"request_id": {}, "payload": {}}}, "family_delivery_get": {}},
                      "writer": {"draft_from_evidence": {"properties": {"request_id": {}, "payload": {}, "scope": {}}, "additionalProperties": False},
                                 "family_delivery_get": {}}}

    def __call__(self, method, path, body=None, timeout=0):
        app = path.split("/")[3]
        if method == "GET":
            return 200, {"tools": [{"name": n, "inputSchema": s} for n, s in self.tools[app].items()]}
        tool, args = body["tool"], body["arguments"]
        if tool == "mopple_record_procedure_example":
            self.examples.append({"uri": f"hoard://mopple/procedure-example/{len(self.examples)}", "verified": True, **args})
            return 200, {"ok": True, "result": {"ok": True, **self.examples[-1]}}
        if tool == "mopple_procedure_examples":
            return 200, {"ok": True, "result": {"ok": True, "items": [e for e in self.examples if args["goal"].lower() in e["goal"].lower()]}}
        rid = args["request_id"]
        if tool == "family_delivery_get":
            return 200, {"ok": True, "result": self.receipts.get(rid) or {"status": "missing", "request_id": rid}}
        self.sent.append((tool, args))
        result = {"uri": "hoard://nightingale/table/q", "revision": "t1"} if app == "nightingale" else REPORT
        self.receipts[rid] = {"status": "done", "request_id": rid, "result": result, "details": {"rows": 12}}
        if rid in self.lose:
            self.lose.discard(rid)
            return None, None
        return 200, {"ok": True, "result": self.receipts[rid]}


@pytest.fixture()
def family(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(family_memory, "_active_sphere", lambda: "work")
    double = Family()
    monkeypatch.setattr(family_memory, "hub_call", double)
    return double


def call(action, **args):
    return assignments.call({"action": action, "assignment_id": "amber-report", **args}, owner="ada")


def finish(family):
    assignments.call({**PLAN, "action": "begin"}, owner="ada")
    call("run")
    assert call("run")["do"]["step"] == "reading"
    call("record", step_id="reading", result={"findings": ["a", "b", "c"]})
    return call("run")


def test_a_sequence_runs_app_steps_hands_over_the_agents_and_links_their_results(family):
    out = finish(family)
    assert out["state"] == "done" and out["last_result"] == REPORT
    payload = family.sent[1][1]["payload"]
    assert payload["table"] == {"uri": "hoard://nightingale/table/q", "revision": "t1"}
    assert payload["findings"] == {"findings": ["a", "b", "c"]}
    assert family.sent[1][1]["scope"]["sphere"] == "work" and "flow_id" not in family.sent[1][1]
    assert call("run")["did"].startswith("nothing") and len(family.sent) == 2


def test_a_lost_answer_is_recovered_from_the_receiver_without_sending_again(family):
    assignments.call({**PLAN, "action": "begin"}, owner="ada")
    family.lose.add("amber-report.data")
    cut = call("run")
    assert cut["state"] == "running" and cut["next_step"] == "data"
    again = assignments.call({"action": "get", "assignment_id": "hoard://faustus/assignment/amber-report"}, owner="ada")
    assert again["next_step"] == "data"
    assert call("run")["progress"]["done"] == 1 and len(family.sent) == 1


def test_a_receiver_that_cannot_answer_waits_for_a_person(family):
    del family.tools["nightingale"]["family_delivery_get"]
    assignments.call({**PLAN, "action": "begin"}, owner="ada")
    family.lose.add("amber-report.data")
    call("run")
    assert call("run")["state"] == "needs_confirm" and len(family.sent) == 1
    assert call("run", confirm=True)["progress"]["done"] == 1 and len(family.sent) == 2


def test_a_result_that_misses_its_check_is_not_done(family):
    steps = [{**PLAN["steps"][0], "checks": [{"key": "rows", "field": "/details/rows", "op": "gte", "expected": 100}]}]
    assignments.call({**PLAN, "steps": steps, "action": "begin"}, owner="ada")
    out = call("run")
    assert out["state"] == "failed" and "found 12" in out["steps"][0]["note"]


def test_a_changed_tool_stops_before_sending_and_amend_settles_it(family):
    finish(family)
    family.sent.clear()
    family.tools["writer"]["draft_from_evidence"] = {"properties": {"payload": {}, "audience": {}, "request_id": {}}, "required": ["audience"]}
    assignments.call({**PLAN, "assignment_id": "amber-second", "action": "begin"}, owner="ada")
    args = {"assignment_id": "amber-second"}
    call("run", **args)
    call("record", step_id="reading", result={"findings": ["a"]}, **args)
    stopped = call("run", **args)
    assert stopped["schema_changed"] == [{"field": "audience", "reason": "the app now requires it"}] and len(family.sent) == 1
    changed = {"arguments": {**PLAN["steps"][2]["arguments"], "audience": "board"}}
    assert call("amend", step_id="draft", changes=changed, **args)["adapted"][0]["what"] == "draft: arguments"
    assert call("run", **args)["state"] == "done" and family.sent[1][1]["audience"] == "board"


def test_a_finished_assignment_is_found_by_its_goal_and_reused_with_other_inputs(family):
    finish(family)
    kept = call("keep")
    assert kept["example"]["verified"] and call("keep")["example"] == kept["example"] and len(family.examples) == 1
    assert family.examples[0]["checks"][0] == {"key": "data.rows", "field": "/details/rows", "op": "gte", "expected": 1, "passed": True}
    found = assignments.call({"action": "examples", "goal": "report of the workshop"}, owner="ada")["examples"]
    assert [e["uri"] for e in found] == ["hoard://mopple/procedure-example/0"]
    again = {"action": "reuse", "goal": "Quarterly report of the amber workshop, winter", "inputs": {"quarter": "2026-Q4"}, "assignment_id": "winter"}
    new = assignments.call(again, owner="ada")
    assert new["state"] == "waiting" and [s["id"] for s in new["steps"]] == ["data", "reading", "draft"]
    assert new["adapted"] == [{"what": "input quarter", "from": "2026-Q3", "to": "2026-Q4"}] and "to_review" not in new
    assert new["from_example"]["uri"] == "hoard://mopple/procedure-example/0"
    assert assignments.call(again, owner="ada")["revision"] == new["revision"]  # a repeated request is the same assignment
    assignments.call({"action": "run", "assignment_id": "winter"}, owner="ada")
    assert family.sent[-1][1]["payload"] == {"quarter": "2026-Q4"} and family.sent[-1][1]["request_id"] == "winter.data"


def test_reuse_says_what_still_carries_the_earlier_run(family):
    finish(family)
    family.tools["writer"]["draft_from_evidence"] = {"properties": {"payload": {}, "audience": {}}, "required": ["audience"]}
    new = assignments.call({"action": "reuse", "goal": "amber workshop report", "assignment_id": "n2"}, owner="ada")
    assert {"what": "input quarter", "value": "2026-Q3", "reason": "it is the value of the earlier run"} in new["to_review"]
    assert any(r.get("field") == "audience" for r in new["to_review"])
    settled = assignments.call({"action": "amend", "assignment_id": "n2", "inputs": {"quarter": "2027-Q1"}}, owner="ada")
    assert all(r["what"] != "input quarter" for r in settled["to_review"])


def test_another_apps_example_becomes_a_procedure_to_follow(family):
    family.examples.append({"uri": "hoard://mopple/procedure-example/x", "goal": "Bevel a chair leg", "result_kind": "model",
                            "procedure": {"uri": "hoard://mopple/skill/bevel", "revision": "1"}, "run": {"uri": "hoard://vulcan/run/1", "revision": "1"},
                            "output": {"uri": "hoard://vulcan/model/1", "revision": "1"},
                            "checks": [{"key": "faces", "field": "/faces", "op": "gte", "expected": 10, "passed": True}]})
    new = assignments.call({"action": "reuse", "goal": "Bevel", "example": "hoard://mopple/procedure-example/x"}, owner="ada")
    assert "hoard://mopple/skill/bevel" in new["steps"][0]["instruction"] and new["steps"][0]["checks"][0]["key"] == "faces"


@pytest.mark.parametrize("change, words", [
    ({"steps": []}, "at least one step"),
    ({"steps": [{"expected": "x"}]}, "app and tool, or an instruction"),
    ({"steps": [{"expected": "x", "instruction": "y", "needs": ["later"]}]}, "later or unknown"),
    ({"steps": [{"expected": "x", "app": "a", "tool": "b", "arguments": {"p": {"$input": "nope"}}}]}, "not among the inputs"),
])
def test_a_plan_that_cannot_run_is_refused_when_it_is_saved(family, change, words):
    with pytest.raises(assignments.AssignmentError, match=words):
        assignments.call({**PLAN, **change, "action": "begin"}, owner="ada")


def test_http_mcp_and_the_agent_tool_read_the_same_assignment(family, monkeypatch):
    monkeypatch.setattr(assignments_routes, "require_admin", lambda request: None)
    monkeypatch.setattr(assignments_routes, "effective_user", lambda request: "ada")
    monkeypatch.setenv("ODYSSEUS_MCP_MEMORY_OWNER", "ada")
    app = FastAPI()
    app.include_router(assignments_routes.setup_assignments_routes())
    client = TestClient(app)
    assert client.post("/api/assignments", json=PLAN).json()["next_step"] == "data"
    assert client.post("/api/assignments/amber-report/run", json={}).json()["progress"]["done"] == 1
    assert client.get("/api/assignments?state=unfinished").json()["assignments"][0]["id"] == "amber-report"
    assert client.get("/api/assignments/unknown").status_code == 400
    said = json.loads(asyncio.run(memory_server.call_tool("assignment", {"action": "get", "assignment_id": "amber-report"}))[0].text)
    from src.agent_tools import TOOL_HANDLERS
    tool = asyncio.run(TOOL_HANDLERS["assignment"]('{"action": "get", "assignment_id": "amber-report"}', {"owner": "ada"}))
    assert said == tool["assignment"] and "Next: reading" in tool["output"]


def test_looking_is_a_read_and_running_is_a_write():
    from src.tool_capabilities import ToolEffect, capabilities_for_action
    assert set(capabilities_for_action("assignment", '{"action": "get"}').effects) == {ToolEffect.READ_PRIVATE}
    assert ToolEffect.WRITE_PRIVATE in capabilities_for_action("assignment", '{"action": "run"}').effects
