"""An example survives a lost receiver reply and a process reopening the journal."""
import asyncio
import base64
import hashlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from mcp_servers import memory_server
from routes import hoard_hub_routes
from src import constants, family_memory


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

