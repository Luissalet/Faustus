"""What a turn reads about its tools says each thing once, and a call that was turned down does not read as one that may have run."""
import json
from types import SimpleNamespace

import pytest

from src.mcp_manager import McpManager, offered_tool_schema, refusal_of
from src.step_snapshot import as_offered
from src.tool_execution import format_tool_result
from src.tool_result import effect_certainty, normalize_tool_result
from tests.test_mcp_prompt_scope import _fake_get_setting, _manager_with_servers


def test_the_receipts_of_a_call_stay_in_its_record_and_out_of_what_the_model_reads():
    result = {"stdout": '{"title": "Potaje"}', "stderr": "", "exit_code": 0, "events": [{"id": 7}],
              "step_snapshot": {"stage": "step_snapshot", "status": "ok", "contract_sha256": "ab" * 32},
              "schema_validation_receipt": {"status": "legacy", "catalogue_sha256": "cd" * 32}}
    text = format_tool_result("mcp: get_recipe", result)
    assert "Potaje" in text and '"id": 7' in text
    assert "sha256" not in text and "step_snapshot" not in text and "candidate" not in text
    assert result["step_snapshot"]["status"] == "ok"
    del result["events"]
    assert "**data:**" not in format_tool_result("mcp: get_recipe", result)


def test_found_tools_are_listed_once():
    found = {"tools": [{"name": "deck_get", "summary": "Read a deck."}], "promote": ["deck_get"], "detail": "catalog"}
    text = format_tool_result("lookup_tools", {"output": json.dumps(found), "exit_code": 0, "lookup_tools": found, "promote": ["deck_get"]})
    assert text.count("Read a deck.") == 1 and "**data:**" not in text
    cut = format_tool_result("lookup_tools", {"output": "{cut", "exit_code": 0, "lookup_tools": found, "promote": ["deck_get"]})
    assert "Read a deck." in cut


def test_a_definition_loses_what_says_nothing_and_keeps_what_does():
    schema = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "properties": {
        "servings": {"type": "integer", "exclusiveMinimum": 0, "maximum": 9007199254740991},
        "heaviness": {"anyOf": [{"type": "number", "const": 1}, {"type": "number", "const": 2}], "description": "How heavy."},
        "position": {"type": "object", "propertyNames": {"type": "string"}, "additionalProperties": {}},
        "$schema": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "closed": {"type": "object", "additionalProperties": False}}, "required": ["servings"]}
    before = json.dumps(schema)
    assert offered_tool_schema(schema) == {"type": "object", "properties": {
        "servings": {"type": "integer", "exclusiveMinimum": 0},
        "heaviness": {"type": "number", "enum": [1, 2], "description": "How heavy."},
        "position": {"type": "object"},
        "$schema": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "closed": {"type": "object", "additionalProperties": False}}, "required": ["servings"]}
    assert json.dumps(schema) == before
    mixed = {"anyOf": [{"type": "number", "const": 1}, {"type": "string", "const": "a"}]}
    assert offered_tool_schema(mixed) == mixed
    offered = {"name": "x", "parameters": offered_tool_schema(schema)}
    assert as_offered(offered) == as_offered({"name": "x", "parameters": schema})


def test_with_the_definitions_sent_the_block_counts_them_and_does_not_repeat_them(monkeypatch):
    monkeypatch.setattr("src.settings.get_setting", _fake_get_setting())
    manager = _manager_with_servers(3, 20)
    chosen = {"mcp__server0__tool0", "mcp__server0__tool1", "mcp__server1__tool5"}
    block = manager.get_tool_descriptions_for_prompt({}, relevant_tools=chosen, schemas_sent=True)
    assert "- Server 0: 2 of its tools are loaded, 18 more with `lookup_tools`" in block and "- Server 2 (20)" in block
    assert "mcp__server0__tool0" not in block and "Does thing" not in block
    assert "mcp__server0__tool0: Does thing" in manager.get_tool_descriptions_for_prompt({}, relevant_tools=chosen)


@pytest.mark.parametrize("answer,code", [
    ('{"error": "Change 1: That place does not exist.", "code": "not_found", "hint": "Places: steps/s1"}', "not_found"),
    ('{"error": {"code": "conflict", "message": "It has changed"}}', "conflict"),
    ("MCP error -32602: Input validation error: Invalid arguments for tool get_recipe", "invalid_arguments"),
    ("Error executing tool add: 1 validation error for addArguments", "invalid_arguments"),
    ('{"error": "The network was cut", "code": "failed"}', ""),
    ('{"error": "Not found", "code": "not_found", "outcome_unknown": true}', ""),
    ('{"error": "Three of five were written", "code": "conflict", "partial": true}', ""),
    ("Traceback: it broke half way", ""), ("[1, 2]", ""), ("", ""),
])
def test_a_server_that_says_it_did_not_do_it_is_told_from_one_that_failed(answer, code):
    assert refusal_of(answer) == code


async def _answer(text, *, is_error=True):
    manager = McpManager()

    async def call(*_a, **_k):
        return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=is_error, structuredContent=None)
    manager._sessions["s"] = SimpleNamespace(call_tool=call)
    manager._connections["s"] = {"status": "connected", "name": "Kitchen", "transport": "stdio"}
    manager._tools["s"] = [{"name": "write", "description": "", "input_schema": {}}]
    return await manager.call_tool("mcp__s__write", {})


@pytest.mark.asyncio
async def test_a_refused_call_can_be_put_right_and_a_failed_one_has_to_be_checked():
    refused = await _answer('{"error": "That place does not exist.", "code": "not_found"}')
    failed = await _answer('{"error": "It broke", "code": "failed"}')
    assert refused["refused"] == "not_found" and "refused" not in failed
    for result, sure in ((refused, "none"), (failed, "unknown")):
        assert effect_certainty(normalize_tool_result(result), effect_class="external", raw=result) == sure
        text = format_tool_result("mcp: write", {**result, "effect_certainty": sure})
        assert ("Do not repeat" in text) is (sure == "unknown") and '"refused"' not in text
