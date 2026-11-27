import json

import httpx
import pytest

from src.dojo import models, sources


@pytest.mark.asyncio
async def test_skill_case_reads_finished_benchmark_and_receipt_through_hub_agent_route(tmp_path, monkeypatch):
    token_file = tmp_path / "fixture-token"
    token_file.write_text("fixture-bearer", encoding="utf-8")
    base = "http://127.0.0.1:59741"
    monkeypatch.setattr(sources.hub_link, "location", lambda: {"url": base, "token_file": str(token_file)})
    calls = []
    results = {
        "hub_skill_bench": {"benchmarks": [{
            "id": "run-1", "state": "passed", "space_id": "fixture-space",
            "order_id": 4, "reference_receipt": 6, "skill_sha256": "fixture-sha",
        }]},
        "hub_order_receipt": {"receipt": {
            "tool": "inspect", "arguments": {"input": 3}, "reply": "discard this reply",
        }},
    }

    def transport(request):
        assert request.method == "POST" and str(request.url) == base + "/api/agent/call"
        assert request.headers["Authorization"] == "Bearer fixture-bearer"
        call = json.loads(request.content)
        calls.append(call)
        return httpx.Response(200, json={"ok": True, "result": results[call["name"]]})

    client = httpx.AsyncClient
    monkeypatch.setattr(sources.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(transport), **kwargs))
    exam = models.Exam(title="Check a sample", station="Review", station_id="review",
                       assignment="Read the fixture.", rubric="Use the original arguments.")
    resolved = await sources.skill_case("run-1", exam)

    assert calls == [
        {"name": "hub_skill_bench", "arguments": {"run_id": "run-1"}},
        {"name": "hub_order_receipt", "arguments": {
            "space_id": "fixture-space", "order_id": 4, "receipt_id": 6,
        }},
    ]
    assert resolved.source == "hub-skill-bench:run-1; receipt:6"
    assert resolved.inputs[0].reference == "receipt:6"
    assert resolved.inputs[0].content == {
        "arguments": {"input": 3}, "tool": "inspect", "skill_revision": "fixture-sha",
    }
    assert not exam.inputs
