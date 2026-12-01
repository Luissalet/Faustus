"""Every call in a raw OpenAI-style tool-call array leaked as text is dispatched."""
import json

from src.tool_parsing import parse_tool_blocks, strip_tool_blocks


def _call(name, args):
    return {"type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def test_leaked_array_dispatches_every_call():
    text = json.dumps([_call("bash", {"command": "echo uno"}), _call("bash", {"command": "echo dos"})])
    blocks = parse_tool_blocks(text)
    assert [b.content for b in blocks] == ["echo uno", "echo dos"]
    assert strip_tool_blocks(text) == ""


def test_separate_leaked_objects_dispatch_every_call():
    text = "Voy.\n" + json.dumps(_call("bash", {"command": "ls"})) + "\n" + json.dumps(_call("bash", {"command": "pwd"}))
    blocks = parse_tool_blocks(text)
    assert [b.content for b in blocks] == ["ls", "pwd"]
    assert strip_tool_blocks(text) == "Voy."


def test_single_leaked_call_unchanged():
    text = json.dumps(_call("bash", {"command": "ls"}))
    assert [b.content for b in parse_tool_blocks(text)] == ["ls"]


def test_broken_leaked_arguments_do_not_become_empty_arguments():
    text = json.dumps({"type": "function", "function": {"name": "mcp__demo__inspect", "arguments": '{"slot":'}})
    assert parse_tool_blocks(text) == []


def test_leaked_call_with_empty_argument_string_still_runs():
    text = json.dumps({"type": "function", "function": {"name": "list_sessions", "arguments": ""}})
    assert [b.tool_type for b in parse_tool_blocks(text)] == ["list_sessions"]
