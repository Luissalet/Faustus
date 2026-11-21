"""Translate existing benchmark cases and receipts into exam revisions."""
import os

import httpx

from src import hub_link
from src.harness_evolution.cycles import galton_cases

from .models import Exam, Input
from .store import Conflict


async def _hub_tool(name, arguments):
    location = hub_link.location()
    token = hub_link.token(location)
    if not token:
        raise Conflict("The Hub agent connection is not configured")
    async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
        response = await client.post(location["url"] + "/api/agent/call",
            headers={"Authorization": "Bearer " + token},
            json={"name": name, "arguments": arguments})
        response.raise_for_status()
        payload = response.json()
    if payload.get("ok") is False or payload.get("error"):
        raise Conflict(str(payload.get("error") or "The Hub did not return the receipt"))
    return payload.get("result", payload)


async def skill_case(run_id, exam):
    listed = await _hub_tool("hub_skill_bench", {"run_id": run_id})
    bench = next((item for item in listed["benchmarks"] if item["id"] == run_id), None)
    if not bench or bench["state"] == "running":
        raise Conflict("Select a finished skill test")
    receipt_id = bench["reference_receipt"]
    payload = await _hub_tool("hub_order_receipt", {
        "space_id": bench["space_id"], "order_id": bench["order_id"], "receipt_id": receipt_id,
    })
    receipt = payload["receipt"]
    return Exam.model_validate({
        **exam.model_dump(), "source": f"hub-skill-bench:{run_id}; receipt:{receipt_id}",
        "inputs": [*exam.model_dump()["inputs"], Input(
            name="skill_test_input", reference=f"receipt:{receipt_id}",
            content={"arguments": receipt.get("args", receipt.get("arguments", {})),
                     "tool": receipt["tool"], "skill_revision": bench["skill_sha256"]},
        ).model_dump()],
    })


def benchmark_url():
    url = os.getenv("FAUSTUS_DOJO_BENCHMARK_URL", "").strip()
    if not url:
        raise Conflict("The model benchmark service has not been configured")
    return url


async def benchmark_case(suite, case, exam):
    listed = await galton_cases(benchmark_url(), [suite])
    original = next((item for item in listed if item["id"] == case), None)
    if not original:
        raise Conflict("Benchmark case does not exist in this suite")
    return (
        Exam.model_validate({
            **exam.model_dump(), "assignment": original["prompt"],
            "source": f"model-benchmark:{suite}/{case}",
        }),
        {"checker": original["galton_checker"], "reference": original["reference"],
         "messages": original["messages"], "prompt": original["prompt"]},
    )
