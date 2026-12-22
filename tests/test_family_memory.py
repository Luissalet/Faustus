"""The family memory as an agent source: `family_memory_search` and the open relay (src/family_memory.py).

The memory and the Hub are never reached: `family_memory.recall_call` and `family_memory.hub_call` are replaced by
fakes with the transport's contracts. All data is invented.
"""

import asyncio
import json
import logging
import time

import pytest

from src import family_memory as fm
from src import settings as app_settings


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    state = {"agent_family_memory": True}
    real = app_settings.load_settings
    monkeypatch.setattr(app_settings, "load_settings", lambda: {**real(), **state})
    fm._reset_for_tests()
    recall, hub = Recall(), Hub()
    monkeypatch.setattr(fm, "recall_call", recall)
    monkeypatch.setattr(fm, "hub_call", hub)
    monkeypatch.setattr(fm, "_active_sphere", lambda: "personal")
    yield state, recall, hub
    fm._reset_for_tests()


class Recall:
    """A scripted `mopple_recall` through the Hub: one envelope per call (by source_app), or a delay."""

    def __init__(self):
        self.calls = []
        self.envelope = {"ok": True, "kind": None, "error": None, "data": {"hits": []}}
        self.by_app = {}
        self.delay = 0.0

    def __call__(self, args, timeout_s):
        self.calls.append(json.loads(json.dumps(args)))
        if self.delay:
            time.sleep(self.delay)
        return self.by_app.get(args.get("source_app"), self.envelope)


class Hub:
    """A scripted Hub: answers by (method, path prefix)."""

    def __init__(self):
        self.calls = []
        self.answers = {("GET", "/api/apps/mopple"): (200, {"id": "mopple", "state": "running"}),
                        ("GET", "/api/apps"): (200, {"apps": [{"id": "kafka", "name": "Kafka's Hoard"},
                                                              {"id": "links", "name": "Links Hoard"}]})}

    def __call__(self, method, path, body=None, timeout=3.0):
        self.calls.append((method, path, body))
        for (m, prefix), answer in sorted(self.answers.items(), key=lambda kv: -len(kv[0][1])):
            if m == method and path.startswith(prefix):
                return answer
        return 404, {"ok": False}


def hit(uri, title="Invented title", snippet="An invented excerpt.", score=0.5, **extra):
    return {"uri": uri, "kind": uri.split("/")[3], "title": title, "snippet": snippet, "score": score, **extra}


def ok(*hits, **data):
    return {"ok": True, "kind": None, "error": None, "data": {"hits": list(hits), **data}}


# -- arguments -----------------------------------------------------------------

def test_arguments_are_checked_and_bounded():
    args = fm.parse_args({"query": "  boiler   invoice ", "apps": ["Kafka", "links"], "kinds": "document",
                          "mode": "documents", "match": "all", "limit": 99})
    assert args["query"] == "boiler invoice"
    assert args["apps"] == ["kafka", "links"] and args["kinds"] == ["document"]
    assert args["mode"] == "documents" and args["match"] == "all" and args["limit"] == fm.MAX_LIMIT
    assert fm.parse_args({"query": "x", "since": "30d"})["order"] == "recent"
    for bad in ({}, {"query": "x", "apps": ["a b c d e".split()]}, {"query": "x", "apps": ["../etc"]},
                {"query": "x", "apps": ["a", "b", "c", "d", "e"]}, {"query": "x", "mode": "all"},
                {"query": "x", "match": "regex"}, {"query": "x", "since": "last tuesday"},
                {"query": "x", "order": "random"}):
        with pytest.raises(fm.SearchError):
            fm.parse_args(bad)


def test_a_bad_argument_is_a_sentence_for_the_model():
    out = fm.search({"query": "x", "match": "regex"}, {})
    assert out["exit_code"] == 1 and "match" in out["error"] and out["error_class"] == "family_memory.bad_args"


# -- scope -----------------------------------------------------------------------

def test_a_project_chat_searches_the_project_scope_only(isolated):
    _, recall, _ = isolated
    fm.search({"query": "boiler"}, {"project_id": "Demo Project", "owner": "ada"})
    from src import context_shadow as cs
    from src import project_concepts as pc
    expected = cs.project_scope(pc.resolve_project_key(project_id="Demo Project"))
    assert recall.calls[-1]["scope"] == expected
    assert expected["sphere"] == "work" and expected["project"]


def test_a_session_bound_to_a_project_is_a_project_chat(isolated, monkeypatch):
    _, recall, _ = isolated
    import services.projects as projects
    monkeypatch.setattr(projects, "project_for_session", lambda sid, owner=None: {"id": "p1"} if sid == "s1" else None)
    fm.search({"query": "boiler"}, {"session_id": "s1", "owner": "ada"})
    assert recall.calls[-1]["scope"]["sphere"] == "work" and recall.calls[-1]["scope"]["project"]
    fm.search({"query": "boiler"}, {"session_id": "s2", "owner": "ada"})
    assert recall.calls[-1]["scope"] == {"sphere": "personal", "project": None, "world": None}


def test_outside_a_project_the_active_sphere_and_nothing_else(isolated, monkeypatch):
    _, recall, _ = isolated
    monkeypatch.setattr(fm, "_active_sphere", lambda: "work")
    out = fm.search({"query": "boiler"}, {})
    assert recall.calls[-1]["scope"] == {"sphere": "work", "project": None, "world": None}
    assert "work sphere" in out["output"]


def test_the_sphere_falls_back_to_personal(monkeypatch):
    monkeypatch.undo()
    from src import hoard_hub
    hoard_hub._reset_for_tests()
    monkeypatch.setattr(hoard_hub, "get_spheres", lambda: {"ok": False, "error": "hub unreachable"})
    assert fm._active_sphere() == "personal"
    monkeypatch.setattr(hoard_hub, "get_spheres", lambda: {"ok": True, "active": "freelance", "spheres": []})
    assert fm._active_sphere() == "freelance"
    monkeypatch.setattr(hoard_hub, "get_spheres", lambda: {"ok": True, "active": "holidays", "spheres": []})
    assert fm._active_sphere() == "personal"


def test_the_model_cannot_choose_the_scope(isolated):
    _, recall, _ = isolated
    out = fm.search({"query": "x", "scope": {"sphere": "work", "project": "other"}}, {})
    assert out["exit_code"] == 0
    assert recall.calls[-1]["scope"] == {"sphere": "personal", "project": None, "world": None}


# -- the search ------------------------------------------------------------------

def test_one_call_carries_the_options(isolated):
    _, recall, _ = isolated
    recall.envelope = ok(hit("hoard://kafka/document/7", "Boiler invoice", locator="page:3",
                             valid_from="2026-11-03T10:00:00Z"))
    out = fm.search({"query": "boiler", "kinds": ["document"], "match": "phrase", "mode": "passages",
                     "order": "recent", "limit": 3}, {})
    call = recall.calls[-1]
    assert call["granularity"] == "passage" and call["kinds"] == ["document"] and call["match"] == "phrase"
    assert call["order"] == "recent" and call["limit"] == 3 and "source_app" not in call
    assert out["exit_code"] == 0 and out["count"] == 1
    text = out["output"]
    assert "Boiler invoice" in text and "Kafka's Hoard" in text and "2026-11-03" in text
    assert "hoard://kafka/document/7" in text and "page:3" in text and "cite" in text.lower()
    src = out["family_sources"][0]
    assert src["kind"] == "family" and src["uri"] == "hoard://kafka/document/7" and src["locator"] == "page:3"
    assert src["url"] == "hoard://kafka/document/7#page:3" and src["app_name"] == "Kafka's Hoard"
    assert src["date"] == "2026-11-03" and src["item_kind"] == "document"


def test_apps_are_asked_one_by_one_and_merged_by_score(isolated):
    _, recall, _ = isolated
    recall.by_app = {"kafka": ok(hit("hoard://kafka/document/1", "Low", score=0.2)),
                     "links": ok(hit("hoard://links/link/2", "High", score=0.9)),
                     "people": {"ok": False, "kind": "app_down", "error": "not running", "data": None}}
    out = fm.search({"query": "x", "apps": ["kafka", "links", "people"]}, {})
    assert sorted(c["source_app"] for c in recall.calls) == ["kafka", "links", "people"]
    assert [s["title"] for s in out["family_sources"]] == ["High", "Low"]
    assert "Not answered: people" in out["output"]


def test_anything_that_is_not_a_family_item_is_dropped(isolated):
    _, recall, _ = isolated
    recall.envelope = ok({"uri": "https://example.com/x", "title": "web"}, {"uri": "hoard://BAD APP/x/1"},
                         "nonsense", hit("hoard://links/link/5", "Kept"))
    out = fm.search({"query": "x"}, {})
    assert [s["title"] for s in out["family_sources"]] == ["Kept"]


def test_nothing_found_is_an_answer_not_an_error(isolated):
    out = fm.search({"query": "nothing"}, {})
    assert out["exit_code"] == 0 and out["family_sources"] == [] and "nothing matched" in out["output"]


def test_since_keeps_dated_items_from_that_day(isolated):
    _, recall, _ = isolated
    recall.envelope = ok(hit("hoard://kafka/document/1", "Old", valid_from="2025-01-01"),
                         hit("hoard://kafka/document/2", "New", valid_from="2026-12-01"),
                         hit("hoard://kafka/document/3", "Undated"))
    out = fm.search({"query": "x", "since": "2026-06-01"}, {})
    assert [s["title"] for s in out["family_sources"]] == ["New"]
    assert recall.calls[-1]["order"] == "recent" and recall.calls[-1]["limit"] == 18
    assert "1 undated result left out" in out["output"]


def test_the_answer_stays_within_its_token_budget(isolated):
    _, recall, _ = isolated
    long = "word " * 400
    recall.envelope = ok(*[hit(f"hoard://kafka/document/{i}", f"Title {i} " + "x" * 300, long) for i in range(10)])
    out = fm.search({"query": "x", "limit": 10}, {})
    assert fm.estimate_tokens(out["output"]) <= fm.OUTPUT_TOKEN_BUDGET
    assert out["count"] == len(out["family_sources"]) >= 1
    assert all(len(s["snippet"]) <= fm.SOURCE_SNIPPET_CHARS for s in out["family_sources"])
    text, shown = fm.render([fm.normalize_hit(hit(f"hoard://kafka/document/{i}", "T", long), {}) for i in range(10)],
                            "personal sphere", budget=400)
    assert len(shown) < 10 and "more not shown" in text and fm.estimate_tokens(text) <= 400 + 40


@pytest.mark.parametrize("kind,phrase", [("hub_down", "the Hub cannot be reached"),
                                         ("app_down", "its app is not running"),
                                         ("timeout", "no answer within")])
def test_a_memory_that_does_not_answer_is_a_readable_error(isolated, kind, phrase):
    _, recall, _ = isolated
    recall.envelope = {"ok": False, "kind": kind, "error": "x", "data": None}
    assert fm.available() is True
    out = fm.search({"query": "x"}, {})
    assert out["exit_code"] == 1 and out["error"].startswith("The family memory is not responding")
    assert phrase in out["error"] and "Answer without it" in out["error"]
    assert fm.available() is False, "a failed search withdraws the tool until a probe sees the memory back"


def test_a_slow_memory_is_cut_at_the_deadline(isolated, monkeypatch):
    _, recall, _ = isolated
    monkeypatch.setattr(fm, "DEADLINE_S", 0.2)
    recall.delay = 1.5
    started = time.perf_counter()
    out = fm.search({"query": "x"}, {})
    assert time.perf_counter() - started < 1.2
    assert out["exit_code"] == 1 and "not responding" in out["error"]


def test_a_refused_search_says_why(isolated):
    _, recall, _ = isolated
    recall.envelope = {"ok": False, "kind": "tool_error", "error": "not_available: substring index", "data": None}
    out = fm.search({"query": "x", "match": "substring"}, {})
    assert out["exit_code"] == 1 and "not_available" in out["error"]


def test_the_query_never_reaches_the_logs(isolated, caplog):
    _, recall, _ = isolated
    recall.envelope = ok(hit("hoard://kafka/document/1"))
    with caplog.at_level(logging.DEBUG, logger="src.family_memory"):
        fm.search({"query": "secret boiler words"}, {})
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret" not in text and fm.query_tag("secret boiler words") in text


# -- availability and the setting -------------------------------------------------

def test_the_tool_is_offered_only_when_on_and_answering(isolated):
    state, _, hub = isolated
    assert fm.available() is True
    state["agent_family_memory"] = False
    fm._reset_for_tests()
    assert fm.available() is False
    state["agent_family_memory"] = True
    hub.answers[("GET", "/api/apps/mopple")] = (200, {"state": "stopped"})
    assert fm.available() is False and fm.status()["reason"] == "app_down"
    hub.answers[("GET", "/api/apps/mopple")] = (None, None)
    assert fm.status(refresh=True)["reason"] == "hub_down"


def test_the_probe_is_cached(isolated):
    _, _, hub = isolated
    fm.available()
    fm.available()
    assert sum(1 for c in hub.calls if c[1] == "/api/apps/mopple") == 1


def test_the_tool_executor_respects_the_setting(isolated):
    state, recall, _ = isolated
    from src.agent_tools import TOOL_HANDLERS
    recall.envelope = ok(hit("hoard://links/link/1", "A saved link"))
    out = asyncio.run(TOOL_HANDLERS["family_memory_search"]('{"query": "link"}', {"owner": "ada"}))
    assert out["exit_code"] == 0 and out["family_sources"][0]["uri"] == "hoard://links/link/1"
    out = asyncio.run(TOOL_HANDLERS["family_memory_search"]("saved link", {}))
    assert recall.calls[-1]["query"] == "saved link"
    state["agent_family_memory"] = False
    out = asyncio.run(TOOL_HANDLERS["family_memory_search"]('{"query": "link"}', {}))
    assert out["exit_code"] == 1 and "turned off" in out["error"]


# -- registration ------------------------------------------------------------------

def test_registered_as_a_read_only_tool_everywhere():
    from src.agent_tools import TOOL_TAGS
    from src.context_tool_gate import rule_for
    from src.tool_capabilities import ToolEffect, capabilities_for_action
    from src.tool_index import BUILTIN_TOOL_DESCRIPTIONS
    from src.tool_index_examples import EXAMPLES as TOOL_EXAMPLES
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    from src.tool_security import NON_ADMIN_BLOCKED_TOOLS
    assert "family_memory_search" in TOOL_TAGS
    caps = capabilities_for_action("family_memory_search", '{"query": "x"}')
    effects = set(caps.effects)
    assert caps.known
    assert ToolEffect.READ_PRIVATE in effects and ToolEffect.BROKERED_NETWORK_READ in effects
    assert not effects & {ToolEffect.WRITE_PRIVATE, ToolEffect.WRITE_WORKSPACE, ToolEffect.EXECUTE_CODE,
                          ToolEffect.NETWORK_EGRESS}
    assert rule_for("family_memory_search") is not None
    assert "family_memory_search" in NON_ADMIN_BLOCKED_TOOLS
    assert "family_memory_search" in BUILTIN_TOOL_DESCRIPTIONS and TOOL_EXAMPLES["family_memory_search"]
    schema = next(s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "family_memory_search")
    assert fm.WHEN_TO_USE in schema["function"]["description"]
    assert schema["function"]["parameters"]["required"] == ["query"]
    assert "scope" not in schema["function"]["parameters"]["properties"]


def test_what_the_tool_adds_to_the_prompt_is_small():
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
    schema = next(s for s in FUNCTION_TOOL_SCHEMAS if s["function"]["name"] == "family_memory_search")
    cost = fm.estimate_tokens(json.dumps(schema, ensure_ascii=False, separators=(",", ":")))
    print(f"family_memory_search schema: ~{cost} tokens")
    assert cost <= 260, cost
    assert fm.estimate_tokens(schema["function"]["description"]) <= 80


def test_request_cues():
    for text in ("¿Qué guardé sobre la caldera?", "busca en mis papeles el contrato", "qué sabemos de Ada",
                 "what did I save about the trip", "open hoard://kafka/document/7"):
        assert fm.request_cues(text), text
    for text in ("write a python function", "¿qué tiempo hace hoy?", "guardar el archivo como pdf"):
        assert not fm.request_cues(text), text


def test_family_sources_survive_the_saved_message_merge():
    from src.response_quality import merge_web_sources
    a = {"url": "hoard://kafka/document/7#page:3", "title": "A", "kind": "family"}
    b = {"url": "hoard://kafka/document/7#page:4", "title": "B", "kind": "family"}
    assert merge_web_sources([a], [a, b]) == [a, b]


# -- the open relay ----------------------------------------------------------------

def test_resolve_asks_the_hub_and_trims_the_answer(isolated):
    _, _, hub = isolated
    hub.answers[("GET", "/api/open")] = (200, {
        "ok": True, "uri": "hoard://kafka/document/7", "app": "kafka", "app_name": "Kafka's Hoard",
        "state": "running", "action": "open", "url": "http://127.0.0.1:5200/#/documentos/7?p=3", "exact": True,
        "pattern": {"secret": "x"}, "note": {"es": "Abre el documento", "en": "Opens the document"}})
    status, body = fm.resolve("hoard://kafka/document/7", "page:3")
    method, path, _ = hub.calls[-1]
    assert method == "GET" and path == "/api/open?uri=hoard%3A%2F%2Fkafka%2Fdocument%2F7&locator=page%3A3"
    assert status == 200 and body["ok"] and body["exact"] is True and body["url"].startswith("http://127.0.0.1:5200")
    assert "pattern" not in body and body["note"]["en"] == "Opens the document"


def test_the_fragment_is_the_locator(isolated):
    _, _, hub = isolated
    hub.answers[("GET", "/api/open")] = (200, {"ok": True})
    fm.resolve("hoard://kafka/document/7#page%3A3")
    assert "locator=page%3A3" in hub.calls[-1][1]


def test_resolve_refuses_what_is_not_a_family_uri(isolated):
    _, _, hub = isolated
    for bad in ("https://example.com", "hoard://../x/1", "hoard://kafka/document/a b", "", "x" * 700):
        status, body = fm.resolve(bad)
        assert status == 400 and body == {"ok": False, "error": "bad_uri"}
    assert not [c for c in hub.calls if c[1].startswith("/api/open")]


def test_resolve_keeps_only_web_addresses(isolated):
    _, _, hub = isolated
    hub.answers[("GET", "/api/open")] = (200, {"ok": True, "url": "javascript:alert(1)", "exact": False})
    _, body = fm.resolve("hoard://kafka/document/7")
    assert body["url"] is None and body["exact"] is False


def test_open_needs_start_for_a_stopped_app(isolated):
    _, _, hub = isolated
    hub.answers[("POST", "/api/open")] = (409, {"ok": False, "error": "not_running",
                                               "resolution": {"app": "kafka", "app_name": "Kafka's Hoard",
                                                              "state": "stopped", "action": "start"}})
    status, body = fm.open_item("hoard://kafka/document/7", "page:3")
    assert status == 200 and body["ok"] is False and body["needs_start"] is True and body["app_name"] == "Kafka's Hoard"
    assert hub.calls[-1][2] == {"uri": "hoard://kafka/document/7", "start": False, "locator": "page:3"}
    hub.answers[("POST", "/api/open")] = (200, {"ok": True, "opened": True, "exact": True, "app": "kafka"})
    status, body = fm.open_item("hoard://kafka/document/7", "page:3", start=True)
    assert body["ok"] and body["opened"] is True and hub.calls[-1][2]["start"] is True


def test_open_with_the_hub_down(isolated):
    _, _, hub = isolated
    hub.answers[("POST", "/api/open")] = (None, None)
    hub.answers[("GET", "/api/open")] = (None, None)
    assert fm.open_item("hoard://kafka/document/7") == (200, {"ok": False, "error": "hub unreachable"})
    assert fm.resolve("hoard://kafka/document/7") == (200, {"ok": False, "error": "hub unreachable"})
    hub.answers[("GET", "/api/open")] = (404, {"ok": False, "error": "unknown_app"})
    assert fm.resolve("hoard://nobody/x/1") == (404, {"ok": False, "error": "unknown_app"})


def test_the_routes_relay_for_an_administrator(isolated, monkeypatch):
    _, _, hub = isolated
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.hoard_hub_routes as hr
    admins = {"ok": True}

    def require_admin(request):
        if not admins["ok"]:
            from fastapi import HTTPException
            raise HTTPException(403, "admin only")

    monkeypatch.setattr(hr, "require_admin", require_admin)
    app = FastAPI()
    app.include_router(hr.setup_hoard_hub_routes())
    client = TestClient(app)
    hub.answers[("GET", "/api/open")] = (200, {"ok": True, "app": "links", "exact": False, "action": "open"})
    r = client.get("/api/family/open", params={"uri": "hoard://links/link/4"})
    assert r.status_code == 200 and r.json()["exact"] is False
    assert client.get("/api/family/open", params={"uri": "file:///etc"}).status_code == 400
    hub.answers[("POST", "/api/open")] = (200, {"ok": True, "opened": True, "exact": True})
    r = client.post("/api/family/open", json={"uri": "hoard://links/link/4", "start": True})
    assert r.json()["ok"] and hub.calls[-1][2] == {"uri": "hoard://links/link/4", "start": True}
    client.post("/api/family/open", json={"uri": "hoard://links/link/4", "mode": "page"})
    assert hub.calls[-1][2] == {"uri": "hoard://links/link/4", "start": False, "mode": "page"}      # a phone asks only where it is
    assert client.post("/api/family/open", json={"uri": "hoard://links/link/4", "extra": 1}).status_code == 422
    assert client.get("/api/family/memory/status").json()["available"] is True
    admins["ok"] = False
    assert client.get("/api/family/open", params={"uri": "hoard://links/link/4"}).status_code == 403
    assert client.post("/api/family/open", json={"uri": "hoard://links/link/4"}).status_code == 403
