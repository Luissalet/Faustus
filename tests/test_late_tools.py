"""Tools that arrive late do not change a chat's tool list (src/late_tools.py, src/inline_tools.py)."""
import asyncio
import json

import pytest

from src import inline_tools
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


def go(names, *work, said="Hola", before="", told=(), new_turn=True, on=late.BY_TEXT, size=0, text="Be careful.", near=()):
    messages = [{"role": "system", "content": text, "_agent_injected": "prompt"},
                *([{"role": "user", "content": before}, {"role": "assistant", "content": "Sí"}] if before else []),
                {"role": "user", "content": said}, *work]
    out, sent = layout.place("chat", messages, [tool(n, size) for n in names], new_turn=new_turn, late=on, told=told,
                             near=near)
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
        out, sent = layout.place("chat", messages, [tool(n) for n in names], late=late.BY_TEXT, near=near, **options)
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
    assert go(["a"], on="")[1] == ["a"]
    assert go(["a"])[1] == ["a", late.NAME]
    out, names = go(["a", "b"], on="")
    assert names == ["a", "b"]


def declared(messages):
    return [(i, m["role"], [t["function"]["name"] for t in m["tools"]]) for i, m in enumerate(messages) if m.get("tools")]


def test_a_server_that_reads_them_there_gets_each_tool_where_it_arrives():
    first, names = go(["a", "n1"], on=late.HERE, near={"n1"})
    assert names == ["a"] and declared(first) == [(1, "system", ["n1"])] and first[1]["_in_place"]
    call = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "1", "type": "function", "function": {"name": "lookup_tools", "arguments": "{}"}}]}
    answer = {"role": "tool", "tool_call_id": "1", "content": json.dumps(
        {"tools": [{"name": "z", "schema": {"name": "z"}}, {"name": "y"}], "hint": tool_serve.READY_HINT})}
    used = {"role": "assistant", "content": None, "tool_calls": [
        {"id": "2", "type": "function", "function": {"name": "z", "arguments": "{}"}}]}
    offered, know = ["a", "n1", "z", "y"], {"z", "y"}
    second, same = go(offered, call, answer, on=late.HERE, near={"n1"}, told=know, new_turn=False)
    assert same == names and declared(second) == [(1, "system", ["n1"]), (5, "system", ["z", "y"])]
    # The next step only adds to the one before, and the call is the real one.
    third, _ = go(offered, call, answer, used, {"role": "tool", "tool_call_id": "2", "content": "r"},
                  on=late.HERE, near={"n1"}, told=know, new_turn=False)
    assert third[:len(second)] == second and third[len(second)]["tool_calls"][0]["function"]["name"] == "z"
    # An answer that was cut short or put away: its tools go beside the request.
    gone, _ = go(offered, call, {**answer, "content": "[put away]"}, on=late.HERE, near={"n1"}, told=know, new_turn=False)
    assert declared(gone) == [(1, "system", ["n1", "z", "y"])]


def test_the_request_that_leaves_keeps_them_in_place_and_strict(monkeypatch):
    from src import engine_controls, llm_core
    messages, _ = go(["a", "n1"], on=late.HERE, near={"n1"}, before="Antes")
    clean = llm_core._sanitize_llm_messages([{**m} for m in messages])
    kept = next(m for m in clean if m.get("tools"))
    assert kept["_in_place"] and "_agent_injected" not in kept
    monkeypatch.setattr(llm_core, "is_sparks_url", lambda url: True)
    monkeypatch.setattr(llm_core, "_structured_output_enabled", lambda: True)
    monkeypatch.setattr(engine_controls, "json_schema_capability", lambda *a: {"strict_tools": True})
    payload = {"messages": clean, "tools": [tool("a")]}
    llm_core._apply_strict_tool_schemas(payload, "http://10.0.0.1:8888/v1/chat/completions")
    assert payload["tools"][0]["function"]["strict"] and "strict" not in kept["tools"][0]["function"]
    assert next(m for m in payload["messages"] if m.get("tools"))["tools"][0]["function"]["strict"]


class Server:
    """Counts words; `reads`: where it puts the tools of a system message."""

    def __init__(self, reads):
        self.reads, self.asked = reads, 0

    def __call__(self, url, body, timeout):
        self.asked += 1
        assert url == "http://127.0.0.1:9000/tokenize"
        if self.reads is None:
            raise OSError("down")
        words = [m["content"] for m in body["messages"]]
        tools = [json.dumps(t) for m in body["messages"] for t in m.get("tools") or ()]
        if self.reads == "there":
            words = words[:4] + tools + words[4:]
        elif self.reads == "first":
            words = tools + words
        return {"tokens": [hash(w) for w in " ".join(words).split()]}


@pytest.mark.parametrize("reads, expected", [("there", True), ("first", False), ("never", False), (None, None)])
def test_the_server_is_asked_once_whether_it_reads_them_there(reads, expected):
    inline_tools.reset_for_tests()
    server = Server(reads)
    url = "http://127.0.0.1:9000/v1/chat/completions"
    assert inline_tools.ensure(url, "m", post=server) is expected
    asked = server.asked
    assert inline_tools.ensure(url, "m", post=server) is expected and server.asked == asked
    assert inline_tools.ensure("https://api.openai.com/v1", "m", post=server) is None and server.asked == asked
    inline_tools.reset_for_tests()


@pytest.mark.parametrize("setting, reads, expected", [
    ("auto", True, late.HERE), ("auto", False, ""), ("always", False, late.BY_TEXT), ("always", True, late.HERE),
    ("off", True, ""), (True, None, late.BY_TEXT), (False, True, ""), ("nonsense", None, "")])
def test_the_setting_and_the_server_decide(monkeypatch, setting, reads, expected):
    monkeypatch.setattr("src.chat_mode.get_setting", lambda key, default=None: setting)
    monkeypatch.setattr(inline_tools, "ensure", lambda url, model: reads)
    assert late.way("http://x/v1", "m") == expected


@pytest.mark.parametrize("on, intro", [(late.BY_TEXT, "LATE_CATALOG_INTRO"), ("", "NATIVE_CATALOG_INTRO"), (late.HERE, "NATIVE_CATALOG_INTRO")])
def test_the_catalogue_says_how_to_use_what_it_lists(on, intro):
    block = tool_serve.compact_catalog_block(["whatsapp_read"])
    assert tool_serve.CATALOG_INTRO in block
    out, _ = go(["a"], on=on, text="Be careful.\n\n" + block)
    tail = next(m["content"] for m in out if str(m["content"]).startswith(layout.HEADER))
    assert getattr(tool_serve, intro) in tail and "fenced block" not in tail
