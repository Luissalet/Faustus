"""A turn offers a connector's schema in fewer words than its server writes it. The same tool is not a changed tool."""
import copy

from src.mcp_manager import llm_safe_tool_schema, offered_tool_schema
from src.self_declared_risk import with_risk_param
from src.step_snapshot import authorize_call, capture_step

NAME = "mcp__srv1__docs_list"
WRITTEN = {
    "type": "object", "title": "docs_listArguments", "required": ["issuer"],
    "properties": {
        "issuer": {"type": "string", "title": "Issuer"},
        "amount": {"anyOf": [{"type": "number", "minimum": 0}, {"type": "null"}], "default": None, "title": "Amount"},
        "doc_ids": {"anyOf": [{"type": "array", "items": {"type": "string"}, "maxItems": 50}, {"type": "null"}], "default": None, "title": "Doc Ids"},
    }}


def _verdict(live, name=NAME, risk=False):
    offered = offered_tool_schema(llm_safe_tool_schema(copy.deepcopy(WRITTEN)))
    assert offered != WRITTEN
    tools = [{"type": "function", "function": {"name": name, "description": "Lists papers", "parameters": offered}}]
    snapshot = capture_step(with_risk_param(tools) if risk else tools, session_id="s", run_id="r", round_num=1, candidate_index=0)
    return authorize_call(snapshot, name, session_id="s", live_definition=lambda _n: {"name": name, "description": "", "parameters": live})


def test_the_schema_as_its_server_writes_it_is_the_one_that_was_offered():
    assert _verdict(copy.deepcopy(WRITTEN)).status == "ok"
    assert _verdict(copy.deepcopy(WRITTEN), name="mcp__srv1__doc_delete", risk=True).status == "ok"


def test_a_change_of_type_or_a_new_required_parameter_is_still_a_change():
    changed = copy.deepcopy(WRITTEN)
    changed["properties"]["amount"]["anyOf"][0]["type"] = "string"
    assert _verdict(changed).status == "contract_changed"
    stricter = copy.deepcopy(WRITTEN)
    stricter["required"] = ["issuer", "amount"]
    assert not _verdict(stricter).allowed
