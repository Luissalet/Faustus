"""Tools that arrive late are run through `use_tool` (src/late_tools.py)."""
import asyncio
import json

import pytest

from src import late_tools as late
from src import prompt_layout as layout
from src import tool_serve


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "_path", lambda: str(tmp_path / "layout.json"))
    monkeypatch.setattr(layout, "TURNS_AHEAD", 0)
    layout.forget()
    yield
    layout.forget()


def tool(name, size=0):
    return {"type": "function", "function": {"name": name, "description": name + " does it" + "." * size,
                                             "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}


def go(names, *work, said="Hola", before="", told=(), new_turn=True, on=True, size=0, text="Be careful."):
    messages = [{"role": "system", "content": text, "_agent_injected": "prompt"},
                *([{"role": "user", "content": before}, {"role": "assistant", "content": "Sí"}] if before else []),
                {"role": "user", "content": said}, *work]
    out, sent = layout.place("chat", messages, [tool(n, size) for n in names], new_turn=new_turn, late=on, told=told)
    return out, [t["function"]["name"] for t in sent]


@pytest.mark.parametrize("given, expected", [
    ({"name": "a", "arguments": {"q": "x"}}, {"q": "x"}),
    ({"name": "a", "arguments": '{"q": "ñ"}'}, {"q": "ñ"}),
    ({"name": "`a`", "args": {"q": 1}}, {"q": 1}),
    ({"name": "a", "q": "x"}, {"q": "x"}),
    ({"name": "a", "arguments": {}, "q": "x"}, {"q": "x"}),
    ({"name": "a"}, {}),
    ({"name": "a", "arguments": ""}, {}),
])
def test_the_call_it_stands_for(given, expected):
    name, arguments = late.real_call(late.NAME, json.dumps(given))
    assert name == "a" and json.loads(arguments) == expected


@pytest.mark.parametrize("arguments", ["", "no json", "[]", "{}", '{"name": "use_tool", "arguments": {}}', None])
def test_a_call_that_names_nothing_is_left_as_it_is(arguments):
    assert late.real_call(late.NAME, arguments) is None
    assert late.real_call("read_file", '{"name": "a"}') is None


def test_the_stream_only_carries_real_tools():
    call = {"id": "c1", "name": late.NAME, "arguments": json.dumps({"name": "a", "arguments": {"q": "x"}})}
    event = f'data: {json.dumps({"type": "tool_calls", "calls": [call, {"id": "c2", "name": "b", "arguments": "{}"}]})}\n\n'
    text = f'data: {json.dumps({"delta": "I will use use_tool and tool_calls"})}\n\n'

    async def source():
        yield text
        yield event

    async def read():
        return [chunk async for chunk in late.unwrap_stream(source())]

    first, second = asyncio.run(read())
    assert first == text
    calls = json.loads(second[6:])["calls"]
    assert [(c["id"], c["name"], json.loads(c["arguments"])) for c in calls] == [("c1", "a", {"q": "x"}), ("c2", "b", {})]


def test_the_list_of_a_chat_never_grows():
    first, names = go(["a", "b"])
    assert names == ["a", "b", late.NAME] and layout.HEADER not in str(first)
    done = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": "c", "arguments": '{"q": "x"}'}},
        {"id": "2", "type": "function", "function": {"name": "a", "arguments": "{}"}}]}
    second, later = go(["a", "b", "c"], done, {"role": "tool", "tool_call_id": "1", "content": "r"}, new_turn=True)
    assert later == names
    tail = next(m["content"] for m in second if str(m["content"]).startswith(layout.HEADER))
    assert '"name":"c"' in tail and '"name":"a"' not in tail
    calls = next(m for m in second if m.get("tool_calls"))["tool_calls"]
    assert calls[0]["function"]["name"] == late.NAME and calls[1] == done["tool_calls"][1]
    assert late.real_call(late.NAME, calls[0]["function"]["arguments"]) == ("c", '{"q": "x"}')
    assert done["tool_calls"][0]["function"]["name"] == "c"  # what Faustus keeps does not change


def test_a_tool_looked_up_in_the_turn_is_neither_added_nor_told_twice():
    first, names = go(["a"])
    answer = {"role": "tool", "content": json.dumps({"tools": [], "hint": tool_serve.READY_HINT})}
    out, later = go(["a", "z"], answer, told={"z"}, new_turn=False)
    assert later == names and '"name":"z"' not in str(out[:-1])
    assert late.LOOKUP_HINT in out[-1]["content"] and tool_serve.READY_HINT not in out[-1]["content"]
    # One nobody described has to go in the list.
    assert go(["a", "y"], new_turn=False)[1] == names + ["y"]


def test_what_is_only_close_to_a_request_comes_with_it_and_leaves_with_it():
    def ask(names, near, **options):
        messages = [{"role": "system", "content": "Be careful.", "_agent_injected": "prompt"}, {"role": "user", "content": "Hola"}]
        out, sent = layout.place("chat", messages, [tool(n) for n in names], late=True, near=near, **options)
        return str(out), [t["function"]["name"] for t in sent]

    first, names = ask(["a", "n1"], {"n1"})
    assert names == ["a", late.NAME] and '"name":"n1"' in first
    assert ask(["a", "n1"], {"n1"}, new_turn=False) == (first, names)
    second, later = ask(["a", "n2"], {"n2"})
    assert later == names and '"name":"n2"' in second and "n1" not in second


def test_definitions_are_taken_in_order_while_they_fit(monkeypatch):
    sizes = {"a": 10, "b": 5000, "c": 20}
    monkeypatch.setattr(tool_serve, "schema_for", lambda n: tool(n, sizes[n]) if n in sizes else None)
    assert late.that_fit(["a", "b", "unknown", "c"], room=1000) == ["a", "c"]


def test_with_little_behind_a_new_tool_goes_to_the_list(monkeypatch):
    monkeypatch.setattr(layout, "TURNS_AHEAD", 5)
    _, names = go(["a"])
    out, later = go(["a", "b"], before="x" * 9000)
    assert later == names and '"name":"b"' in str(out)
    out, later = go(["a", "b"], before="x" * 90)
    assert later == names + ["b"] and layout.HEADER not in str(out)
    assert go(["a", "b"], before="x" * 9000)[1] == later


def test_a_chat_from_before_gets_it_and_without_the_switch_nothing_changes():
    assert go(["a"], on=False)[1] == ["a"]
    assert go(["a"])[1] == ["a", late.NAME]
    out, names = go(["a", "b"], on=False)
    assert names == ["a", "b"]


@pytest.mark.parametrize("on, intro", [(True, "LATE_CATALOG_INTRO"), (False, "NATIVE_CATALOG_INTRO")])
def test_the_catalogue_says_how_to_use_what_it_lists(on, intro):
    block = tool_serve.compact_catalog_block(["whatsapp_read"])
    assert tool_serve.CATALOG_INTRO in block
    out, _ = go(["a"], on=on, text="Be careful.\n\n" + block)
    tail = next(m["content"] for m in out if str(m["content"]).startswith(layout.HEADER))
    assert getattr(tool_serve, intro) in tail and "fenced block" not in tail
