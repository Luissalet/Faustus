"""`memory_review`: claims without backing and contradictions as one read-only tool (src/memory_review.py)."""

import asyncio
import json
from datetime import datetime, timezone

import pytest

from src import memory_conflicts, memory_engine as engine, memory_review


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "DATA_DIR", str(tmp_path))
    engine.set_vector_store(None)
    engine.clear_injected()
    yield tmp_path
    engine.reset_vector_store()
    engine.clear_injected()


def _item(text, excerpt="", owner="ada"):
    evidence = [{"excerpt": excerpt, "source": "note"}] if excerpt else []
    item = engine.add_item(text, owner=owner, evidence=evidence)
    return item["item"] if isinstance(item, dict) and "item" in item else item


def test_grounding_names_the_unbacked_figure_and_leaves_the_backed_one_out(store):
    _item("The boiler costs 1.450 euros", "Quote: the boiler costs 1,450 euros, fitted")
    bad = _item("The workshop has 37 machines", "The workshop opened last spring")
    report = memory_review.review("ada", view="grounding")["grounding"]
    assert [f["id"] for f in report["findings"]] == [bad["id"]]
    assert report["findings"][0]["missing"][0]["value"].startswith("37")
    assert memory_review.review("someone-else", view="grounding")["grounding"]["total"] == 0


def test_conflicts_carry_both_texts_and_can_be_narrowed_to_one_item(store):
    old = _item("The studio door code is stored in the blue folder")
    new = _item("The studio door code is stored in the red folder")
    memory_conflicts._insert("ada", new["id"], old["id"], "different_value", "folder changed",
                             datetime.now(timezone.utc))
    report = memory_review.review("ada")["conflicts"]
    row = next(c for c in report["conflicts"] if c["newer"]["id"] == new["id"])
    assert "red" in row["newer"]["text"] and "blue" in row["older"]["text"]
    assert memory_review.review("ada", view="conflicts", item_id="nothing")["conflicts"]["total"] == 0
    assert memory_conflicts.list_conflicts(owner="ada", status="open")  # reading settles nothing


def test_check_tests_a_claim_before_it_is_saved():
    ok = memory_review.review("", view="check", claim="It opened on 3 March 2021", evidence=["Opened 2021-03-03"])
    assert ok["check"]["grounded"] is True
    bad = memory_review.review("", view="check", claim="It has 12 rooms", evidence="It has 14 rooms")
    assert "12" in memory_review.render(bad)
    with pytest.raises(memory_review.MemoryReviewError):
        memory_review.review("", view="check", claim="It has 12 rooms")


def test_the_tool_is_registered_everywhere_the_agent_looks(store):
    from src.agent_tools import TOOL_HANDLERS, TOOL_TAGS
    from src.tool_capabilities import ToolEffect, capabilities_for_action
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    assert "memory_review" in TOOL_TAGS and "memory_review" in BUILTIN_TOOL_DESCRIPTIONS
    assert sum(s["function"]["name"] == "memory_review" for s in FUNCTION_TOOL_SCHEMAS) == 1
    assert set(capabilities_for_action("memory_review", "{}").effects) == {ToolEffect.READ_PRIVATE}
    _item("The workshop has 37 machines", "The workshop opened last spring")
    out = asyncio.run(TOOL_HANDLERS["memory_review"]('{"view": "grounding"}', {"owner": "ada"}))
    assert out["exit_code"] == 0 and "37" in out["output"]
    bad = asyncio.run(TOOL_HANDLERS["memory_review"]('{"view": "nope"}', {"owner": "ada"}))
    assert bad["exit_code"] == 1 and "view must be one of" in bad["error"]


def test_the_memory_server_answers_the_same_report(store, monkeypatch):
    import mcp_servers.memory_server as server

    monkeypatch.setenv("ODYSSEUS_MCP_MEMORY_OWNER", "ada")
    _item("The workshop has 37 machines", "The workshop opened last spring")
    out = asyncio.run(server.call_tool("memory_review", {"view": "grounding"}))
    assert json.loads(out[0].text)["grounding"]["total"] == 1
