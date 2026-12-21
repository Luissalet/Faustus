"""The same request failing the same way stops, waits longer each time, and runs again when the cause is fixed."""
import asyncio
import json

import pytest

from src import stalled_requests as sr
from src.stalled_requests import Caller

HERMES = Caller("app", "hermes")
LOOK = """Hermes te pide que mires una lista de una tienda y le digas lo que ves. Solo mirar: no anadas nada a la
cesta, no pulses botones de compra, no cambies nada en la tienda. Lista: {url}
1. Con la herramienta browser_session usa tabs y localiza la pestana cuya direccion empieza por esa lista.
Si la extension no esta disponible responde enseguida con rows vacias y explicalo en notes.
2. Recargala y lee cada producto: nombre, precio y el texto exacto de su boton o etiqueta.
Lo que ha leido Hermes ahora mismo ({when}):
{rows}
Responde SOLO con un bloque JSON."""


def look(n, url="https://shop.example/lists/cards?page=2&sid=8842"):
    return LOOK.format(url=url, when=f"2026-12-21 1{n % 10}:0{n % 6}:11",
                       rows=f"- Caja {n} · {n + 20},95 € · agotado\n- Sobre · 4,5{n % 10} € · agotado")


def sse(event):
    return f"data: {json.dumps(event)}\n\n"


BLIND = json.dumps({"ok": False, "error": {"code": "extension_unavailable",
                                           "message": "Connect the browser session extension; no browser was launched"}})


async def blind_turn(answer='{"rows": [], "notes": "no esta conectada"}'):
    yield sse({"type": "tool_start", "tool": "lookup_tools", "full_command": "{}", "call_id": "a"})
    yield sse({"type": "tool_output", "tool": "lookup_tools", "output": "browser_session", "exit_code": 0, "call_id": "a"})
    yield sse({"type": "tool_start", "tool": "mcp__browser_session__browser_session",
               "full_command": '{"action": "tabs"}', "call_id": "b"})
    yield sse({"type": "tool_output", "tool": "mcp__browser_session__browser_session", "output": BLIND, "exit_code": 1,
               "call_id": "b"})
    yield sse({"delta": answer})
    yield sse({"type": "metrics", "data": {"input_tokens": 400000, "output_tokens": 1000}})
    yield "data: [DONE]\n\n"


async def good_turn():
    yield sse({"type": "tool_output", "tool": "mcp__browser_session__browser_session", "output": "Caja 21,95", "exit_code": 0})
    yield sse({"delta": '{"rows": [{"title": "Caja"}]}'})
    yield "data: [DONE]\n\n"


async def drain(stream):
    return [chunk async for chunk in stream]


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(sr, "_path", lambda: str(tmp_path / "stalled.json"))
    monkeypatch.setattr(sr, "language", lambda: "es")
    sent = []
    from src import notifications
    monkeypatch.setattr(notifications, "emit", lambda kind, **kw: sent.append({"kind": kind, **kw}))
    sr.reset_for_tests()
    yield sent
    sr.reset_for_tests()


def checker(monkeypatch, answers):
    calls = []

    async def check(cause):
        calls.append(cause["kind"])
        return answers[min(len(calls), len(answers)) - 1]
    monkeypatch.setattr(sr, "checker", check)
    return calls


def test_the_third_same_failure_stops_it_and_a_checked_cause_costs_no_model(monkeypatch, clean):
    works = [False]
    calls = checker(monkeypatch, works)

    async def scenario():
        ran = 0
        for n in range(200):                                    # other rows, prices, times and list pages every time
            text = look(n, f"https://shop{n % 4}.example/lists/cards?sid={n}")
            if await sr.admit(HERMES, text) is None:
                ran += 1
                await drain(sr.observe(blind_turn(), HERMES, text, session_id="s1"))
        assert ran == 3
        answer = await sr.admit(HERMES, look(7))
        assert answer["code"] == "repeated_failure" and answer["cause"]["kind"] == "extension"
        assert answer["checks_itself"] and 0 < answer["retry_after_s"] <= 60
        assert "la extensión del navegador no está conectada" in answer["text"]
        # Connected again: the next request runs at once.
        works[0] = True
        with sr._LOCK:
            sr._doc()["entries"][0]["checked_at"] = 0
        assert await sr.sweep() == 1
        assert await sr.admit(HERMES, look(8)) is None
        await drain(sr.observe(good_turn(), HERMES, look(8)))
        assert sr.listing(everything=True) == []
    asyncio.run(scenario())
    assert calls
    assert len(clean) == 1, "said once"
    assert clean[0]["title"] == "Hermes: parado" and "Abre el navegador" in clean[0]["body"]


def test_a_cause_with_no_check_waits_longer_each_time_and_lets_one_attempt_through(monkeypatch, clean):
    checker(monkeypatch, [None])
    caller = Caller("job", "dispatch")
    text = "Descarga https://data.example/export y resume el fichero en tres lineas para el informe semanal"

    async def scenario():
        now, ran_at = 1_000_000.0, []
        end = now + 86400
        while now < end:
            if await sr.admit(caller, text, now=now) is None:
                ran_at.append(now)
                assert len(ran_at) <= 3 or await sr.admit(caller, text, now=now + 1) is not None, "one attempt at a time"
                sr.record(caller, text, [sr.classify("export", "HTTP 500 internal error id 8f3a2b1c9d")], now=now + 5)
            now += 30
        gaps = [b - a for a, b in zip(ran_at, ran_at[1:])][2:]
        assert gaps == sorted(gaps) and gaps[0] >= 300 and gaps[-1] >= 14400
        assert len(ran_at) <= 11, "eleven attempts a day instead of 2,880"
    asyncio.run(scenario())
    assert len(clean) == 1


def test_a_person_a_different_failure_and_partial_work_do_not_stop_anything(monkeypatch, clean):
    checker(monkeypatch, [None])

    async def scenario():
        for _ in range(9):
            assert await sr.admit(None, look(1)) is None
            await drain(sr.observe(blind_turn(), None, look(1)))
        assert sr.listing(everything=True) == []
        for n in range(9):                                       # never the same failure twice in a row
            sr.record(HERMES, look(1), [sr.classify("a" if n % 2 else "b", "boom")])
        assert await sr.admit(HERMES, look(1)) is None

        async def report():                                     # the extension is off, but the mail and the answer are useful
            async for chunk in blind_turn("Tienes 3 correos sin leer; no he podido mirar la tienda."):
                if "lookup_tools" in chunk and "tool_output" in chunk:
                    yield sse({"type": "tool_output", "tool": "mcp__mail__list", "output": "3", "exit_code": 0})
                yield chunk
        for _ in range(9):
            await drain(sr.observe(report(), HERMES, "Informe de la manana con correo y tienda"))
        assert await sr.admit(HERMES, "Informe de la manana con correo y tienda") is None

        async def asks():
            yield sse({"type": "ask_user", "data": {"question": "?"}})
        for _ in range(9):
            await drain(sr.observe(asks(), HERMES, "otra cosa que pregunta antes de seguir"))
        assert await sr.admit(HERMES, "otra cosa que pregunta antes de seguir") is None
    asyncio.run(scenario())
    assert clean == []


def test_a_permission_nobody_answers_counts(monkeypatch, clean):
    checker(monkeypatch, [None])

    async def waits():
        yield sse({"type": "tool_output", "tool": "bash", "output": "Allow this task to continue?", "exit_code": 1,
                   "ask_user": {"kind": "tool_approval", "approval_id": "x", "question": "?"}})
        yield sse({"type": "ask_user", "data": {"kind": "tool_approval", "question": "?"}})
        yield "data: [DONE]\n\n"

    async def scenario():
        for _ in range(3):
            await drain(sr.observe(waits(), HERMES, "ordena la carpeta de descargas y dime que has movido"))
        answer = await sr.admit(HERMES, "ordena la carpeta de descargas y dime que has movido")
        assert answer["cause"]["kind"] == "approval" and answer["fix"] == "Respóndele en Aprobaciones."
    asyncio.run(scenario())
    assert clean[0]["body"].startswith("Espera tu permiso para usar bash")


def test_a_caller_only_deduced_takes_longer_to_stop(monkeypatch):
    checker(monkeypatch, [None])
    guess = Caller("app", "baird", sure=False)

    async def scenario():
        for n in range(20):
            if await sr.admit(guess, look(n)) is not None:
                return n
            sr.record(guess, look(n), [sr.classify("browser_session", BLIND)])
    assert asyncio.run(scenario()) == 9


def test_a_failure_of_the_page_itself_only_stops_that_page(monkeypatch):
    checker(monkeypatch, [None])
    a, b = (look(1, f"https://{shop}.example/lists/cards") for shop in ("uno", "dos"))

    async def scenario():
        for _ in range(3):
            sr.record(HERMES, a, [sr.classify("browser_session", "The page asks for a robot check")])
        assert await sr.admit(HERMES, a) is not None
        assert await sr.admit(HERMES, look(5, "https://uno.example/lists/cards?x=9")) is not None
        assert await sr.admit(HERMES, b) is None
    asyncio.run(scenario())


def test_a_cause_that_only_looked_fixed_goes_back_to_waiting(monkeypatch):
    checker(monkeypatch, [True])

    async def scenario():
        for _ in range(3):
            sr.record(HERMES, look(1), [sr.classify("mcp__x__y", "MCP server not connected: x")])
        ran = 0
        for _ in range(20):
            await sr.admit(HERMES, look(1))
            with sr._LOCK:
                for e in sr._doc()["entries"]:
                    e["checked_at"] = 0
            await sr.sweep()
            if await sr.admit(HERMES, look(1)) is None:
                ran += 1
                sr.record(HERMES, look(1), [sr.classify("mcp__x__y", "MCP server not connected: x")])
        assert ran == 2, "after two false alarms the check is not believed and the wait decides"
    asyncio.run(scenario())


def test_try_now_forget_and_what_survives_a_restart(monkeypatch, tmp_path):
    checker(monkeypatch, [False, None])

    async def scenario():
        for _ in range(3):
            sr.record(HERMES, look(1), [sr.classify("browser_session", BLIND)], tokens=400000)
        sr._DOC = None                                           # a restart: read back from disk
        row = sr.listing(lang="en")[0]
        assert row["reason"] == "the browser extension is not connected" and row["tokens_each"] == 400000
        assert (await sr.try_now(row["id"]))["outcome"] == "still_failing"
        assert (await sr.try_now(row["id"]))["outcome"] == "next_attempt"
        assert await sr.admit(HERMES, look(2)) is None
        assert sr.forget(row["id"]) and not sr.forget(row["id"])
        assert await sr.try_now(row["id"]) is None
    asyncio.run(scenario())


@pytest.mark.parametrize("text,empty", [
    ('{"rows": [], "notes": "nada"}', True), ('```json\n{"rows": [{"a": 1}]}\n```', False), ("", True),
    ("<think>x</think>", True), ("No hay novedades", False), ("[]", True), ('{"ok": true}', False)])
def test_empty_answers(text, empty):
    assert sr.empty_answer(text) is empty


def test_identity_survives_dates_ids_and_prices():
    a = sr.normalise("Precio de la caja 151 el lunes 3 de marzo de 2026 a las 10:32: 49,95 € (pedido 7f3e9a1b2c)")
    b = sr.normalise("Precio de la caja 152 el jueves 14 de mayo de 2027 a las 9:05: 1.049 € (pedido 11ab9a1b77)")
    assert a == b
    assert sr.normalise("resume el correo") != sr.normalise("resume la agenda")


def test_every_background_run_passes_the_gate(monkeypatch):
    from src import agent_loop
    runs = []

    async def body(endpoint_url, model, messages, session_id=None, owner=None, workload="foreground",
                   harness_options=None, gen_overrides=None):
        runs.append(workload)
        yield 'event: error\ndata: {"error": "connection refused", "status": 503}\n\n'
        yield "data: [DONE]\n\n"
    monkeypatch.setattr(agent_loop, "_stream_agent_loop_body", body)
    checker(monkeypatch, [False])
    messages = [{"role": "user", "content": "tidy the skill library and write what changed"}]

    async def scenario():
        for _ in range(8):
            out = await drain(agent_loop.stream_agent_loop("http://x/v1/chat/completions", "m", messages, workload="background"))
        assert runs == ["background"] * 3
        assert json.loads(out[0][6:])["type"] == "request_paused" and out[-1] == "data: [DONE]\n\n"
        for _ in range(8):
            await drain(agent_loop.stream_agent_loop("http://x/v1/chat/completions", "m", messages))
        assert runs.count("foreground") == 8
    asyncio.run(scenario())
