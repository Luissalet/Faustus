"""An example survives a lost receiver reply and a process reopening the journal."""
import asyncio
import base64
import hashlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_servers import memory_server
from routes import hoard_hub_routes
from src import constants, family_deliveries, family_memory


def test_resume_archives_the_original_example_once(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(hoard_hub_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(hoard_hub_routes.setup_hoard_hub_routes())
    client = TestClient(app)
    saved = {}
    calls = []
    def upload(method, path, body, timeout):
        assert method == "POST" and path.endswith("/atlas/call") and body["tool"] == "atlas_file_upload"
        fields = body["arguments"]
        data = base64.b64decode(fields["data"])
        assert fields["project_id"] == "amber" and fields["offset"] == 0
        saved.setdefault(fields["upload_id"], data)
        assert saved[fields["upload_id"]] == data
        calls.append(fields["upload_id"])
        if len(calls) == 1:
            return None, None
        return 200, {"ok": True, "result": {"written": len(data), "file": {
            "uri": "hoard://atlas/file/amber-example", "revision": "sha256:" + hashlib.sha256(data).hexdigest()}}}
    monkeypatch.setattr(family_memory, "hub_call", upload)
    project = {"uri": "hoard://atlas/project/amber", "revision": "r1"}
    run = {"uri": "hoard://galton/run/amber", "revision": "r2"}
    example = {"run": run, "procedure": {"uri": "hoard://mopple/skill/amber", "revision": "r1"},
               "cases": [{"key": "amber", "input": project, "expected": run}],
               "checks": [{"key": "amber", "field": "/value", "op": "eq", "expected": 3}], "outputs": [run]}
    packet = {"v": 1, "request_id": "sample", "flow_id": "amber", "origin": run, "scope": {"sphere": "work"},
              "project": project, "payload": example}
    def tool(name, fields):
        return json.loads(asyncio.run(memory_server.call_tool(name, fields))[0].text)
    response = client.post("/api/agent/call", json={"tool": "learn_from_run", "arguments": packet})
    assert response.json()["result"]["retryable"]
    done = client.post("/api/family/library/deliveries/resume", params={"request_id": "sample"}).json()
    assert done["status"] == "done" and done["result"]["uri"].endswith("amber-example")
    assert done == tool("learn_from_run", packet) == tool("family_delivery_get", {"request_id": "sample"})
    assert len(saved) == 1 and len(calls) == 2
    assert json.loads(next(iter(saved.values())))["checks"] == example["checks"]
    assert client.get("/api/family/library/deliveries").json()["deliveries"][0]["receipt"] == done
    assert tool("learn_from_run", {**packet, "flow_id": "different"})["code"] == "request_mismatch"



def _archived_example(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    project = {"uri": "hoard://atlas/project/amber", "revision": "r1"}
    run = {"uri": "hoard://galton/run/amber", "revision": "r3"}
    procedure = {"uri": "hoard://mopple/skill/amber", "revision": "r1"}
    archive = {"uri": "hoard://atlas/file/example", "revision": "r1"}
    payload = {"run": run, "procedure": procedure, "cases": [{"key": "amber", "input": project, "expected": run}],
               "checks": [{"key": "amber", "field": "/value", "op": "eq", "expected": 3}], "outputs": [run]}
    packet = dict(v=1, request_id="sample", flow_id="amber", origin=run, project=project, scope={}, payload=payload)
    monkeypatch.setattr(family_deliveries, "_archive", lambda item: {"status": "done", "request_id": item["request_id"], "result": archive})
    family_deliveries.call("learn_from_run", packet)
    return payload, archive


def test_comparison_recovers_the_receivers_result_and_keeps_the_criteria(tmp_path, monkeypatch):
    example, archive = _archived_example(tmp_path, monkeypatch)
    remote = {}
    sent = []
    def relay(method, path, body, timeout):
        assert "/pygmalion/" in path
        if method == "GET":
            return 200, {"tools": [{"name": t} for t in ("evaluate_procedure_pair", "family_delivery_get")]}
        args = body["arguments"]
        rid = args["request_id"]
        if body["tool"] == "family_delivery_get":
            return 200, {"ok": True, "result": remote.get(rid, {"status": "missing", "request_id": rid})}
        sent.append(args)
        remote[rid] = {"status": "done", "request_id": rid, "result": {"uri": "hoard://galton/run/pair", "revision": "r2"},
                       "details": {"cases": [{"key": "amber", "left_pass": True, "right_pass": False}]}}
        return 503, {}
    monkeypatch.setattr(family_memory, "hub_call", relay)
    other = {**example["procedure"], "revision": "r2"}
    args = {"example_id": "sample", "other": other}
    first = family_deliveries.call("family_compare_procedures", args)
    assert first["retryable"] and len(sent) == 1
    assert sent[0]["origin"] == archive
    assert sent[0]["payload"] == {"cases": example["cases"], "variants": {"left": example["procedure"], "right": other},
                                  "success": example["checks"]}
    done = json.loads(asyncio.run(memory_server.call_tool("family_compare_procedures", args))[0].text)
    assert done == family_deliveries.recent()[0]["actions"][0]["receipt"] == remote[first["request_id"]]
    assert len(sent) == 1


def test_preview_is_read_only_and_never_substitutes_a_different_revision(tmp_path, monkeypatch):
    _, archive = _archived_example(tmp_path, monkeypatch)
    monkeypatch.setattr(hoard_hub_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(hoard_hub_routes.setup_hoard_hub_routes())
    client = TestClient(app)
    result = {"file_id": "example", "revision": "r1", "state": "ready", "first_line": 2,
              "last_line": 3, "total_lines": 3, "truncated": False, "lines": ["two", "three"]}

    def relay(method, path, body, timeout):
        assert path == "/api/apps/atlas/call" and body["tool"] == "atlas_file_lines"
        assert body["arguments"] == {"file_id": "example", "revision": "r1", "first_line": 2, "last_line": 3}
        return 200, {"ok": True, "result": result}

    monkeypatch.setattr(family_memory, "hub_call", relay)
    args = {"example_id": "sample", "file": archive, "first_line": 2, "last_line": 3}
    packet = {"tool": "family_preview_lines", "arguments": args}
    assert json.loads(asyncio.run(memory_server.call_tool("family_preview_lines", args))[0].text) == result
    assert client.post("/api/agent/call", json=packet).json()["result"] == result
    result.update(revision="r2")
    assert client.post("/api/agent/call", json=packet).json()["result"] == {"state": "unavailable"}
    args["file"] = {**archive, "revision": "r2"}
    assert client.post("/api/agent/call", json=packet).status_code == 400
    assert not family_deliveries.recent()[0]["actions"]


def test_excerpt_uses_the_selected_revision_and_inclusive_lines(tmp_path, monkeypatch):
    _archived_example(tmp_path, monkeypatch)
    digest = hashlib.sha256(b"one\\ntwo\\nthree").hexdigest()
    ref = {"uri": "hoard://atlas/file/reading", "revision": "sha256:" + digest, "locator": "line:2"}
    metadata = {**ref, "revision": "outdated", "relative_path": "reading.txt", "size": 13}
    sent = []
    def relay(method, path, body, timeout):
        if method == "GET":
            assert "/gargantua/" in path
            return 200, {"tools": [{"name": t} for t in ("prepare_reading_excerpt", "family_delivery_get")]}
        args = body["arguments"]
        if body["tool"] == "atlas_file_resolve":
            assert args == {"file_id": "reading"}
            answer = {"file": metadata}
        elif body["tool"] == "family_delivery_get":
            answer = {"status": "missing", "request_id": args["request_id"]}
        else:
            assert body["tool"] == "prepare_reading_excerpt"
            sent.append(args["payload"])
            answer = {"status": "done", "request_id": args["request_id"],
                      "result": {"uri": "hoard://atlas/file/excerpt", "revision": "r3", "locator": "line:2"}}
        return 200, {"ok": True, "result": answer}
    monkeypatch.setattr(family_memory, "hub_call", relay)
    args = {"example_id": "sample", "file": ref, "first_line": 2, "last_line": 3}
    first = family_deliveries.call("family_reading_excerpt", args)
    assert first["code"] == "revision_unavailable" and not sent
    metadata["revision"] = ref["revision"]
    done = family_deliveries.resume(first["request_id"])
    assert done["result"]["locator"] == "line:2"
    assert sent == [{"source": {"file": ref, "sha256": digest, "size_bytes": 13, "mime": "text/plain"},
                     "revision": ref["revision"], "first_line": 2, "last_line": 3}]
    assert json.loads(asyncio.run(memory_server.call_tool("family_reading_excerpt", args))[0].text) == done
    assert len(sent) == 1


def test_conversation_recovers_the_example_and_resumes_only_the_pending_step(tmp_path, monkeypatch):
    example, archive = _archived_example(tmp_path, monkeypatch)
    def relay(method, path, body, timeout):
        if path.endswith("/mopple/call"):
            assert body["tool"] == "mopple_skill_read" and body["arguments"]["slug"] == "amber"
            return 200, {"ok": True, "result": {"skill": {"slug": "amber", "version": "new"}}}
        return 503, {}
    monkeypatch.setattr(family_memory, "hub_call", relay)
    other = {**example["procedure"], "revision": "new"}
    waiting = family_deliveries.call("family_compare_procedures", {"example_id": "sample", "other": other})
    def call(tool, args):
        return json.loads(asyncio.run(memory_server.call_tool(tool, args))[0].text)
    ctx = call("family_example_context", {"example_id": "sample", "include_procedure": True})
    assert ctx["current_procedure"]["skill"]["version"] == "new" and ctx["payload"] == example
    assert ctx["last_result"] == archive and ctx["next_step"]["arguments"]["variants"]["right"] == other
    assert ctx["next_step"]["receipt"] == waiting == call("family_delivery_resume", {"request_id": waiting["request_id"]})


def test_family_address_opens_an_example_outside_the_recent_list(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, quote, urlsplit

    _archived_example(tmp_path, monkeypatch)
    packet = family_deliveries.review("sample")
    keys = ("v", "flow_id", "origin", "scope", "project", "payload")
    key = "a receipt #3"
    for rid in [key, *(f"following-{i}" for i in range(50))]:
        family_deliveries.call("learn_from_run", {**{k: packet[k] for k in keys}, "request_id": rid})
    assert key not in [r["receipt"]["request_id"] for r in family_deliveries.recent()]
    uri = "hoard://faustus/example/" + quote(key, safe="")
    reply = json.loads(asyncio.run(memory_server.call_tool("family_library", {"action": "resolve", "uri": uri}))[0].text)
    parts = urlsplit(reply["url"])
    assert reply["exact"] and parts.path == "/library" and parse_qs(parts.query) == {"type": ["family"], "example": [key]}
    monkeypatch.setattr(hoard_hub_routes, "require_admin", lambda request: None)
    app = FastAPI()
    app.include_router(hoard_hub_routes.setup_hoard_hub_routes())
    client = TestClient(app)
    assert client.get("/api/family/library/deliveries", params={"request_id": key}).json()["deliveries"][0]["receipt"]["request_id"] == key
    assert client.get("/api/family/library/deliveries", params={"request_id": "unknown"}).json()["deliveries"] == []
