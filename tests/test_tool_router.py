"""The trained tool router: its signals, what it offers, what it remembers and how the tool index uses it."""
import json
import threading

import numpy as np
import pytest

from src import tool_index, tool_router, tool_router_memory, tool_router_ops

AXES = ("photo", "money", "print", "chat")


class Eye:
    """An encoder that sees four subjects."""

    model = tool_router.MODEL_PREFIX + "test"
    url = "local://test"

    def __init__(self):
        self.seen = []

    def get_sentence_embedding_dimension(self):
        return len(AXES)

    def encode(self, texts, normalize_embeddings=True):
        self.seen += list(texts)
        out = np.array([[0.05 + text.lower().count(axis) for axis in AXES] for text in texts], dtype=np.float32)
        return out / np.linalg.norm(out, axis=1, keepdims=True)


def router(**settings):
    made = object.__new__(tool_router.Router)
    made.encoder = Eye()
    made.settings = {"weights": {"meaning": 1.0, "words": 0.1, "open_app": 0.3, "past": 0.5}, **settings}
    made.weights = np.asarray([made.settings["weights"].get(n, 0.0) for n in tool_router.SIGNALS], dtype=np.float32)
    made._talk, made._sure, made._talk_vector = settings.get("talk") or {}, settings.get("sure") or {}, None
    return made


def catalogue(eye):
    rows = [("mcp__a__photo_search", "Albums", "a", "find a photo"), ("mcp__b__money_add", "Ledger", "b", "money spent"),
            ("mcp__c__print_start", "Printer", "c", "print a part"), ("read_file", "", "", "read a file")]
    tools = [tool_router.Tool(i, app, server, tool_router.tool_text(i, text, app)) for i, app, server, text in rows]
    return tool_router.Catalogue(tools, eye.encode([t.text for t in tools]))


def test_a_tool_is_read_by_what_it_says_of_itself():
    text = tool_router.tool_text("mcp__x__deckFromMarkdown", "[MCP:Slides] Makes  a deck", "Slides", ["title"], ["haz diapositivas"])
    assert text == "Slides · deck from markdown · Makes a deck · haz diapositivas · title"


def test_the_ranking_mixes_meaning_words_the_open_app_and_the_past():
    r = router()
    c = catalogue(r.encoder)
    assert r.route(c, tool_router.Request("a photo of the beach"), 2).names()[0] == "mcp__a__photo_search"
    assert r.route(c, tool_router.Request("this one", app="Printer"), 1).names() == ["mcp__c__print_start"]
    solved = r.route(c, tool_router.Request("the usual"), 1, recall=lambda _vector: {"mcp__b__money_add": 1.0})
    assert solved.names() == ["mcp__b__money_add"]
    only = r.route(c, tool_router.Request("a photo"), 3, allowed=lambda name: name != "mcp__a__photo_search")
    assert "mcp__a__photo_search" not in only.names() and len(only.names()) == 3


def test_two_things_in_one_message_both_get_their_tool():
    r = router()
    names = r.route(catalogue(r.encoder), tool_router.Request("find the photo of the lighthouse and then print the wall part"), 3).names()
    assert {"mcp__a__photo_search", "mcp__c__print_start"} <= set(names)


def test_how_many_tools_go_out_depends_on_the_certainty():
    tools = [(str(i), 1.0) for i in range(12)]
    assert tool_router.Route(tools, talk=0.95, sure=0.2).offer(8) == []
    assert len(tool_router.Route(tools, talk=0.1, sure=0.95).offer(8)) == tool_router.FEW
    assert len(tool_router.Route(tools, talk=0.1, sure=0.6).offer(8)) == 8
    assert len(tool_router.Route(tools, talk=0.1, sure=0.1).offer(8)) == 12


def test_the_moment_of_a_turn_comes_from_its_messages():
    messages = [{"role": "user", "content": "¿cuándo vence el agua?"},
                {"role": "assistant", "content": "El 3.", "metadata": {"tool_events": [{"tool": "mcp__b__money_add"}]}},
                {"role": "user", "content": "[tool text]", "metadata": {"trusted": False}}, {"role": "user", "content": "y el de la luz"}]
    known = tool_router.moment(messages, "y el de la luz", "ana")
    assert known["before"] == ("¿cuándo vence el agua?",) and known["recent"] == ("mcp__b__money_add",) and known["owner"] == "ana"


def test_a_solved_request_is_remembered_without_its_text(tmp_path):
    memory = tool_router_memory.Memory(tmp_path / "asked.sqlite3", Eye())
    memory.remember([("ana", "m1", "2026-01-01T10:00:00", "photo photo", ["photos_search"]), ("ana", "m2", "2026-01-02T10:00:00", "money", ["money_add"])])
    votes = memory.votes(memory.encoder.encode(["a photo"])[0], "ana")
    assert max(votes, key=votes.get) == "photos_search" and memory.votes(memory.encoder.encode(["a photo"])[0], "eva") == {}
    assert b"photo photo" not in (tmp_path / "asked.sqlite3").read_bytes()


def test_only_the_tools_that_worked_count():
    events = [{"tool": "bash", "result_status": "failed", "exit_code": 1}, {"tool": "grep", "exit_code": 0}, {"tool": "ask_user", "result_status": "succeeded"},
              {"tool": "read_file", "result_status": "succeeded"}]
    assert tool_router_memory.tools_that_worked(json.dumps({"tool_events": events})) == ["grep", "read_file"]


class Manager:
    def __init__(self):
        self._generation, self.tools = 1, {"Albums": [{"qualified_name": "mcp__a__photo_search", "description": "find a photo", "input_schema": {}}]}

    def _grouped_prompt_tools(self, _disabled=None):
        return self.tools

    def get_tool_descriptions_for_prompt(self, _disabled=None):
        return ""


def test_a_tool_that_has_just_appeared_is_found_without_training(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_router, "get", lambda: ready)
    monkeypatch.setattr(tool_router_memory, "get", lambda _router: None)
    monkeypatch.setattr(tool_router, "home", lambda: tmp_path / "tool_router")
    ready = router()
    index = tool_index.ToolIndex(cache_path=str(tmp_path / "vectors.json"))
    index.index_builtin_tools()
    manager = Manager()
    index.index_mcp_tools(manager)
    assert index.retrieve("a photo of the sea", 3)[0] == "mcp__a__photo_search"
    manager.tools["Printer"] = [{"qualified_name": "mcp__c__print_start", "description": "print print print a part", "input_schema": {}}]
    manager._generation += 1
    see = ready.encoder.encode

    def asked_meanwhile(texts, **kwargs):
        if any("print start" in t for t in texts):
            ready.encoder.encode = see
            assert "mcp__c__print_start" not in index.retrieve("print print it", 3)
        return see(texts, **kwargs)

    ready.encoder.encode = asked_meanwhile
    index.index_mcp_tools(manager)
    assert "mcp__c__print_start" in index.retrieve("print print it", 3)
    read = len(ready.encoder.seen)
    index.index_mcp_tools(manager)
    assert len(ready.encoder.seen) == read


def test_an_app_that_connects_does_not_read_the_phrases_of_the_others_again(tmp_path, monkeypatch):
    from src import app_topics
    monkeypatch.setattr(tool_router, "get", lambda: ready)
    monkeypatch.setattr(tool_router_memory, "get", lambda _router: None)
    monkeypatch.setattr(tool_router, "home", lambda: tmp_path / "tool_router")
    monkeypatch.setattr(app_topics, "TOPICS", {"albums": ("the photo of the summer",)})
    ready = router()
    manager = Manager()
    manager.app_servers = lambda: {"albums": "a"}
    for _start in range(2):                                   # the second time everything comes from the file
        index = tool_index.ToolIndex(cache_path=str(tmp_path / "vectors.json"))
        index.index_builtin_tools()
        index.index_mcp_tools(manager)
        assert index._catalogue is not None                   # ready before anybody asks
    assert ready.encoder.seen.count("the photo of the summer") == 1


def test_only_a_sure_choice_joins_a_conversation_under_way(tmp_path):
    index = tool_index.ToolIndex.__new__(tool_index.ToolIndex)
    index.last_route, index._last_asked = tool_router.Route(tools=[("mcp__a__photo_search", 9.0)], sure=0.9), "a photo"
    assert index.clear_picks("a photo") == {"mcp__a__photo_search"} and index.clear_picks("another thing") == set()
    index.last_route = tool_router.Route(tools=[("mcp__a__photo_search", 9.0)], sure=0.6)
    assert index.clear_picks("a photo") == set()


def test_the_ranking_of_before_answers_when_the_router_cannot(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_router, "get", lambda: ready)
    ready = router()
    index = tool_index.ToolIndex(cache_path=str(tmp_path / "vectors.json"))
    index.index_builtin_tools()
    monkeypatch.setattr(tool_router, "route", lambda *a, **k: 1 / 0)
    assert index.retrieve("read a file", 5)


def test_a_new_model_takes_over_without_leaving_anybody_waiting(monkeypatch):
    old, new, built = router(), router(), threading.Event()

    class Index:
        healthy = True

        def __init__(self, engine):
            self._router = engine

        def index_mcp_tools(self, *_):
            pass

    def build():
        assert built.wait(10)
        return Index(new)

    monkeypatch.setattr(tool_index, "_tool_index", Index(old))
    monkeypatch.setattr(tool_index, "_build_index", build)
    monkeypatch.setattr(tool_router, "get", lambda: new)
    assert tool_index.get_tool_index()._router is old
    built.set()
    with tool_index._renewing:
        assert tool_index.get_tool_index()._router is new


def test_a_folder_that_is_not_a_model_is_refused(tmp_path):
    with pytest.raises(tool_router_ops.RouterError, match="model.onnx"):
        tool_router_ops.use(str(tmp_path))


def test_the_tools_are_left_for_the_next_training_and_written_once(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_router, "home", lambda: tmp_path / "tool_router")
    tools = [tool_router.Tool("mcp__a__photo_search", "Albums", "a", "Albums · photo search · Find a photo")]
    assert tool_router.write_tools(tools) is True and tool_router.write_tools(tools) is False
    assert json.loads((tmp_path / "tool_router" / tool_router.TOOLS).read_text(encoding="utf-8")) == [
        {"id": "mcp__a__photo_search", "app": "Albums", "text": "Albums · photo search · Find a photo"}]


def test_asking_does_not_wait_for_the_tools_that_are_still_being_read(monkeypatch):
    from src import tool_utils
    monkeypatch.setattr(tool_utils, "get_mcp_manager", lambda: object())
    go, calls = threading.Event(), []

    class Index:
        def index_mcp_tools(self, *_):
            calls.append(1)
            assert go.wait(10)

    assert tool_router_ops._read_new_tools(Index(), 0.05) is False and tool_router_ops._read_new_tools(Index(), 0.05) is False
    assert calls == [1]                                        # one reading at a time
    go.set()
    assert tool_router_ops._read_new_tools(Index(), 5) is True
