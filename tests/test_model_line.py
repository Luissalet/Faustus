"""Faustus and the queue in front of the family's model: who waits for each call, a wait that is not a failure, and the way
to the model itself when only the queue is down."""
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from src import llm_core as core
from src import model_line, sparks
from src.hoard_link import modelq

MODEL = "deepseek-v4.1-flash"
SAY = [{"role": "user", "content": "hola"}]


@pytest.fixture
def queue(tmp_path, monkeypatch):
    """A server that signs its answers and speaks while one waits, as the real one does."""
    monkeypatch.setenv("HOARD_HOME", str(tmp_path / "hoard"))
    monkeypatch.setattr(modelq, "_known", (0.0, 0.0, ""))
    s = {"asked": [], "headers": [], "wait": 0.0, "pause": 0.0, "state": "waiting", "error": None}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def _json(self, status, body, **more):
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            for k, v in {"Content-Type": "application/json", "Content-Length": str(len(raw)), "X-Hoard-Ticket": "q_1", **more}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._json(200, {"ok": True, "data": [{"id": MODEL}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            s["asked"].append(body)
            s["headers"].append({k.lower(): v for k, v in self.headers.items()})
            if s["error"]:
                return self._json(*s["error"])
            if not body.get("stream"):
                return self._json(200, {"model": MODEL, "choices": [{"message": {"role": "assistant", "content": "hola"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
            self.send_response(200)
            for k, v in {"Content-Type": "text/event-stream", "Connection": "close", "X-Hoard-Ticket": "q_1"}.items():
                self.send_header(k, v)
            self.end_headers()
            self.close_connection = True

            def say(text):
                self.wfile.write(text.encode())
                self.wfile.flush()

            def note(state, seconds):
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    say(": hoard " + json.dumps({"state": state, "place": 3, "eta_s": 40, "es": "Tercero, 40 s", "en": "Third, 40 s"}) + "\n\n")
                    time.sleep(0.05)

            note(s["state"], s["wait"])
            say('data: {"model":"%s","choices":[{"index":0,"delta":{"role":"assistant","content":"ho"}}]}\n\n' % MODEL)
            note("paused", s["pause"])
            say('data: {"choices":[{"index":0,"delta":{"content":"la"},"finish_reason":"stop"}]}\n\ndata: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":2,"total_tokens":7}}\n\ndata: [DONE]\n\n')

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    s["url"] = f"http://127.0.0.1:{server.server_port}/v1"
    monkeypatch.setattr(core, "is_sparks_url", lambda url: str(url or "").startswith(s["url"]))
    monkeypatch.setattr(core, "get_context_length", lambda *a: 32768)
    yield s
    server.shutdown()
    server.server_close()


def _request(**state):
    return SimpleNamespace(headers={}, state=SimpleNamespace(**state))


def test_a_person_a_title_and_a_program(monkeypatch):
    with modelq.incoming({}):
        model_line.person_asks(_request(api_token=True))
        assert "X-Hoard-Turn" not in model_line.headers("foreground", "chat"), "a program with a key is not somebody waiting"
        model_line.person_asks(_request())
        said = model_line.headers("foreground", "chat")
        assert said["X-Hoard-App"] == "faustus" and said["X-Hoard-For"] == "chat" and said["X-Hoard-Class"] == "person" and said["X-Hoard-Turn"].startswith("chat.faustus.")
        title = model_line.headers("background", "title")
        assert title["X-Hoard-Class"] == "back" and "X-Hoard-Turn" not in title, "the person has their answer already"
        with modelq.task("night-piece", need="night", work="p_1"):
            assert model_line.headers("background")["X-Hoard-Class"] == "night"
        turn = said["X-Hoard-Turn"]
        model_line.person_asks(_request())
        assert model_line.headers()["X-Hoard-Turn"] == turn, "a turn that is open goes on"
        assert model_line.tool_options() == {}
        with model_line.calling(True):
            assert model_line.tool_options()["meta"]["hoard/turn"] == turn
        with model_line.calling(False):
            assert model_line.tool_options() == {}, "a server that is not of the family is told nothing"


async def test_a_whole_answer_does_not_run_out_of_time_in_the_line(queue):
    ask = {"model": MODEL, "messages": SAY}
    async with httpx.AsyncClient() as client:
        url = queue["url"] + "/chat/completions"
        assert (await model_line.post(client, url, json=ask, timeout=5)).json()["choices"][0]["message"]["content"] == "hola"
        assert "stream" not in queue["asked"][0] and modelq.is_queue(url), "it is known by how it signs"
        queue.update(wait=1.0, pause=0.6)
        answer = (await model_line.post(client, url, json=ask, timeout=0.4)).json()
        assert answer["choices"][0]["message"]["content"] == "hola" and answer["usage"]["total_tokens"] == 7 and queue["asked"][1]["stream"]
        answer = await asyncio.to_thread(model_line.post_sync, url, json=ask, timeout=0.4)
        assert answer.status_code == 200 and answer.json()["choices"][0]["finish_reason"] == "stop"
        queue["error"] = (503, {"error": {"code": "model_away", "message": "Modelo descargado, vuelve a las 7:00"}})
        assert (await model_line.post(client, url, json=ask, timeout=1)).status_code == 503


async def test_the_place_is_told_and_the_wait_is_not_the_model_failing(queue, monkeypatch):
    monkeypatch.setattr(core, "_sparks_initial_wait", lambda url: 0.5)
    monkeypatch.setattr(core, "_stream_idle_cap", lambda: 0.4)
    monkeypatch.setattr(model_line, "TELL_AFTER_S", 0.2)
    queue.update(wait=1.2, pause=0.8)
    chunks = [c async for c in core._stream_sparks_service(queue["url"], MODEL, SAY, workload="background")]
    events = [json.loads(c.split("data: ", 1)[1]) for c in chunks if "data: {" in c]
    assert "".join(e.get("delta") or "" for e in events) == "hola" and not any(c.startswith("event: error") for c in chunks)
    told = [e for e in events if e.get("reason") == "sparks_service_unavailable"]
    assert told[0]["detail"] == "Tercero, 40 s" and events.index(told[0]) < next(i for i, e in enumerate(events) if e.get("delta"))
    assert len(told) == 2, "once for the line and once for the pause, not with every second"
    assert queue["headers"][0]["x-hoard-class"] == "back" and modelq.is_queue(queue["url"])


async def test_the_model_that_is_there_and_says_nothing_is_still_a_failure(queue, monkeypatch):
    monkeypatch.setattr(core, "_sparks_initial_wait", lambda url: 0.3)
    queue.update(wait=1.0, state="running")
    chunks = [c async for c in core._stream_llm_traced_source(queue["url"], MODEL, SAY)]
    assert "first_token_timeout" in chunks[-1]


async def test_with_the_model_unloaded_the_turn_says_until_when_and_goes_on(queue, monkeypatch):
    queue["error"] = (503, {"error": {"code": "model_away", "message": "Modelo descargado, vuelve a las 7:00", "message_en": "Model unloaded, back at 7:00", "retry_after": 30}})
    direct = []
    monkeypatch.setattr(sparks, "go_direct", lambda ep: direct.append(ep))
    monkeypatch.setattr(core, "_retry_delay", lambda *a, **k: 0)

    async def back(attempt):
        if attempt == 3:
            queue["error"] = None

    monkeypatch.setattr(core, "_wait_for_sparks_service", back)
    started = time.monotonic()
    chunks = [c async for c in core._stream_sparks_service(queue["url"], MODEL, SAY, max_retries=3)]
    assert time.monotonic() - started < 5 and len(queue["asked"]) == 4, "the thirty seconds of Retry-After are not waited in silence"
    said, = [json.loads(c[6:]) for c in chunks if "sparks_service_unavailable" in c]          # once, and not with each look
    assert said["detail"] == "Modelo descargado, vuelve a las 7:00. El turno sigue cuando esté." and direct == []
    assert "".join(json.loads(c[6:]).get("delta") or "" for c in chunks if c.startswith("data: {")) == "hola"


async def test_a_whole_answer_that_cannot_be_now_says_why_at_once(queue, monkeypatch):
    from fastapi import HTTPException

    queue["error"] = (429, {"error": {"code": "paused_by_person", "message": "Parado por ti en la cola del modelo", "retry_after": 3600}})
    with pytest.raises(HTTPException) as stopped:
        await core.llm_call_async(queue["url"], MODEL, SAY, workload="background", max_retries=3)
    assert stopped.value.detail == "Parado por ti en la cola del modelo" and len(queue["asked"]) == 1


async def test_the_night_is_paused_and_not_dropped(monkeypatch):
    from src.night import brain as brain_mod

    calls, person = [], [False]

    async def piece():
        calls.append(1)
        person[0] = True
        await asyncio.sleep(0.2)
        return "entera"

    monkeypatch.setattr(brain_mod, "POLL_S", 0.02)
    monkeypatch.setattr(brain_mod, "person_active", lambda: person[0])
    brain = brain_mod.Brain("x", deadline=time.time() + 30)

    async def clear():
        return None

    monkeypatch.setattr(brain, "clear_way", clear)
    monkeypatch.setattr(brain, "_in_line", lambda: True)
    assert await brain.yielding(piece) == "entera" and len(calls) == 1


def test_when_only_the_queue_is_down_it_goes_to_the_model_itself(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import core.database as cdb
    from core.database import Base, ModelEndpoint

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(cdb, "SessionLocal", sessionmaker(bind=engine, autoflush=False))
    door, model = {"up": True}, {"up": True}

    def request(method, path, body=None, *, timeout=0, url=None):
        if url == "http://spark:8887":
            return (200, {"ok": True}) if door["up"] else (None, None)
        assert url == "http://spark:8888/v1" and path == "/models"
        return (200, {"data": [{"id": MODEL}]}) if model["up"] else (None, None)

    monkeypatch.setattr(sparks, "_request", request)
    live = {"recipe": "ds", "title": "DS", "base_url": "http://spark:8887/v1", "direct_url": "http://spark:8888/v1", "models": [MODEL]}
    ident = sparks._upsert_endpoints([live], [], {})["ds"]

    def base():
        with cdb.SessionLocal() as db:
            return db.query(ModelEndpoint).filter(ModelEndpoint.id == ident).first().base_url

    assert base() == "http://spark:8887/v1" and sparks.go_direct(ident) is False, "it answers: it is the one that knows of the model"
    door["up"], model["up"] = False, False
    assert sparks.go_direct(ident) is False and base() == "http://spark:8887/v1"
    model["up"] = True
    assert sparks.go_direct(ident) is True and base() == "http://spark:8888/v1" and sparks.go_direct(ident) is False
    sparks._upsert_endpoints([live], [], {"ds": ident})
    assert base() == "http://spark:8887/v1", "and back in the line with the next look at the catalogue"
    assert sparks.go_direct("otro") is False


def test_with_nothing_loaded_the_queue_is_still_the_way_in(monkeypatch):
    """The model can be unloaded for days: a turn is told so, instead of finding no model at all."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import core.database as cdb
    from core.database import Base, ModelEndpoint
    from src.settings import load_settings, save_settings

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    monkeypatch.delenv("FAUSTUS_APP_DISCOVERY", raising=False)
    monkeypatch.setattr(cdb, "SessionLocal", sessionmaker(bind=engine, autoflush=False))
    import routes.prefs_routes as pr
    monkeypatch.setattr(pr, "_load", lambda: {})
    settings = load_settings()
    settings["default_endpoint_id"], settings["default_model"] = "", ""
    save_settings(settings)
    served = {"recipe": "ds", "title": "DS", "base_url": "http://spark:8887/v1", "direct_url": "http://spark:8888/v1", "queue": True, "models": [MODEL], "default": True}
    line = {"base_url": "http://spark:8887/v1", "recipe": "ds", "models": [MODEL], "ready": True, "why": None, "back_at": None}
    said = {"endpoints": [served], "queue": line}

    def request(method, path, body=None, *, timeout=0, url=None):
        if path == "/api/endpoints":
            return 200, said
        return (200, {"recipes": [{"name": "ds", "title": "DS"}]}) if path == "/api/ui/call" else (None, None)

    monkeypatch.setattr(sparks, "_request", request)
    first = sparks.sync()
    ident = first["endpoints"]["ds"]
    assert first["running"] == ["ds"] and first["default"]["endpoint_id"] == ident

    said.update(endpoints=[], queue={**line, "ready": False, "why": "unloaded"})
    then = sparks.sync()
    with cdb.SessionLocal() as db:
        row = db.query(ModelEndpoint).filter(ModelEndpoint.id == ident).first()
        assert row.is_enabled and row.base_url == "http://spark:8887/v1"
    assert then["running"] == [] and then["endpoint_status"] == "unavailable", "it is not said to be serving"
    assert then["default"]["endpoint_id"] == ident and load_settings()["sparks_direct_urls"][ident] == "http://spark:8888/v1"

    said.pop("queue")
    sparks.sync()
    with cdb.SessionLocal() as db:
        assert not db.query(ModelEndpoint).filter(ModelEndpoint.id == ident).first().is_enabled, "without a queue, as before"


def test_what_goes_in_with_the_token_of_the_house_says_that_a_person_is_behind():
    from src.hoard_link import modelq

    said = model_line.person_headers("phone")
    assert said["X-Hoard-Class"] == "person" and said["X-Hoard-Turn"].startswith("phone.faustus.") and not modelq.current().get("turn")
    with modelq.person_turn("page"):
        assert model_line.person_headers("approval")["X-Hoard-Turn"] == modelq.current()["turn"], "the turn that is already open"


async def test_what_waits_for_the_model_is_told_from_what_works(queue, monkeypatch):
    from src import agent_runs

    monkeypatch.setattr(model_line, "TELL_AFTER_S", 0.0)
    queue["wait"], queue["state"] = 0.4, "away"
    run = agent_runs._Run()
    monkeypatch.setitem(agent_runs._RUNS, "s1", run)
    waiting = []

    async def turn():
        model_line.automation("run-7")
        async for chunk in core.stream_llm(queue["url"], MODEL, SAY):
            agent_runs._observe_activity(run, chunk)
            waiting.append((agent_runs.activity_snapshot("s1").get("waiting_for"), model_line.automations_waiting()))

    monkeypatch.setattr(core, "_sparks_initial_wait", lambda url: 5.0)
    await asyncio.create_task(turn())
    assert ("model", {"run-7"}) in waiting
    assert waiting[-1] == (None, set())                       # it has written: nothing of it is left in the line
    assert run.phase_canonical != "queued"


async def test_a_turn_does_not_wait_for_days(queue, monkeypatch):
    monkeypatch.setattr(core, "_sparks_initial_wait", lambda url: 5.0)
    monkeypatch.setattr(model_line, "WAIT_LIMIT_S", 0.2)
    queue["wait"], queue["state"] = 3.0, "away"
    began = time.monotonic()
    said = [c async for c in core.stream_llm(queue["url"], MODEL, SAY)]
    assert time.monotonic() - began < 2.0
    error = json.loads(said[-1].split("data: ", 1)[1])
    assert error["error_class"] == "model_away" and error["retryable"] is False and "no ha vuelto" in error["text"]
    assert model_line.automations_waiting() == set()

    async with httpx.AsyncClient() as client:
        answer = await model_line.post(client, queue["url"] + "/chat/completions", json={"model": MODEL, "messages": SAY}, timeout=5.0)
    assert answer.status_code == 504 and "no ha vuelto" in model_line.away_text(answer.text)


async def test_with_the_service_down_it_gives_up_too(monkeypatch):
    calls = []

    async def down(*args, **kwargs):
        calls.append(1)
        yield 'event: error\ndata: {"status": 503, "retryable": true, "text": "off"}\n\n'

    async def no_time(attempt):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(core, "stream_llm", down)
    monkeypatch.setattr(core, "_wait_for_sparks_service", no_time)
    monkeypatch.setattr(core, "_endpoint_id_for_url", lambda url: "")
    monkeypatch.setattr(sparks, "go_direct", lambda endpoint: None)
    monkeypatch.setattr(model_line, "WAIT_LIMIT_S", 0.12)
    said = [c async for c in core._stream_sparks_service("http://x/v1", MODEL, SAY)]
    assert len(calls) > 1 and '"waiting": true' in said[0]
    assert json.loads(said[-1].split("data: ", 1)[1])["error_class"] == "model_away"
