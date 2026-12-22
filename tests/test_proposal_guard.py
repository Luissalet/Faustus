"""When the person asks to be left the changes as proposals, no connector writes them straight into the original."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from src import proposal_guard as guard
from src.mcp_manager import McpManager, calls_of
from src.tool_execution import format_tool_result


@pytest.fixture(autouse=True)
def clean():
    guard.forget()
    yield
    guard.forget()


@pytest.mark.parametrize("text", [
    "Mira la receta del potaje, que tiene erratas. Déjame los cambios propuestos y yo decido con cuáles me quedo.",
    "Sube la nota de Hades a 9 y déjamelo como propuesta", "El recibo está mal leído: son 48,30 €. Propónmelo, que lo quiero ver antes.",
    "Propónme los cambios que harías en el capítulo", "Corrige las erratas y propónmelas", "Sugiéreme correcciones sin tocar el original",
    "Leave me the changes as proposals", "Propose the edits you would make", "Suggest corrections without touching it", "Put the fixes as suggestions",
])
def test_asking_for_proposed_changes(text):
    assert guard.asked_for_proposals(text)


@pytest.mark.parametrize("text", [
    "De los cambios que hay propuestos para la tortilla, quédate con el de las raciones", "¿Qué propuestas tengo pendientes?", "Prepárame una propuesta comercial para Olga",
    "Propónme una fecha para la cena", "Cambia el título sin tocar las notas", "Pon a Hades un 9", "Send the proposal to Marta", "Propose a date for dinner", "Conserva las propuestas de la receta",
])
def test_other_things_with_the_same_words(text):
    assert not guard.asked_for_proposals(text)


class App:
    """A family app behind a connector: it keeps proposals by conversation, if it has them and hears which one calls."""

    def __init__(self, *, proposes=True, hears=True, misses=False):
        self.proposes, self.hears, self.misses, self.original, self.apart, self.open, self.n = proposes, hears, misses, [], [], None, 0

    async def call_tool(self, name, arguments=None, read_timeout_seconds=None, progress_callback=None, *, meta=None):
        session = str((meta or {}).get("hoard/session") or "") if self.hears else ""
        if name == "hub_call_app":
            answer = await self.call_tool(arguments["tool"], arguments.get("arguments"), meta=meta)
            return SimpleNamespace(content=[SimpleNamespace(text=json.dumps({"ok": True, "result": json.loads(answer.content[0].text)}))], isError=False)
        if name == "proposal_open":
            self.n += 1
            self.open = (f"P{self.n}", session)
            said = {"ok": True, "id": self.open[0], "uri": arguments["uri"], "session": session, "changes": []}
        elif name == "proposal_ready":
            self.open, said = None, {"ok": True, "status": "ready"}
        elif name.endswith("_get"):
            said = {"id": "g1", "rating": 7}
        elif name == "proposal_add":
            self.apart.append(arguments)
            said = {"ok": True, "proposal": {"id": "P1"}}
        elif self.open and session and self.open[1] == session and not self.misses:
            self.apart.append(arguments)
            said = {"ok": True, "proposal": {"id": self.open[0]}}
        else:
            self.original.append(arguments)
            said = {"ok": True, "id": "g1"}
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(said))], isError=False)


def house(monkeypatch, **apps):
    """A manager with these apps, each behind its own connector, and the Hub, which reaches them all and says who calls."""
    manager = McpManager()
    for name, app in apps.items():
        tools = [("game_get", True), ("game_update", False)] + ([("proposal_open", False), ("proposal_add", False), ("proposal_ready", False)] if app.proposes else [])
        manager._sessions[name], manager._connections[name] = app, {"status": "connected", "name": name.title()}
        manager._tools[name] = [{"name": tool, "description": "", "input_schema": {"type": "object"}, "annotations": {"readOnlyHint": reads}} for tool, reads in tools]
    first = next(iter(apps.values()))
    hears = first.hears

    class Hub:
        async def call_tool(self, name, arguments=None, read_timeout_seconds=None, progress_callback=None, *, meta=None):
            first.hears = True
            try:
                return await first.call_tool(name, arguments, meta=meta)
            finally:
                first.hears = hears
    manager._sessions["hub"], manager._connections["hub"] = Hub(), {"status": "connected", "name": "Hub"}
    manager._tools["hub"] = [{"name": "hub_call_app", "description": "", "input_schema": {"type": "object"}}]
    monkeypatch.setattr(McpManager, "_family_preset", staticmethod(lambda sid: {"hub": "hoardhub", "github": ""}.get(sid, sid)))
    monkeypatch.setattr(McpManager, "_stdio_owner_alive", lambda self, _sid: True)
    monkeypatch.setattr(McpManager, "app_servers", lambda self: {name: name for name in apps} | {"hoardhub": "hub"})

    def call(name, arguments=None, talk="talk-1"):
        async def go():
            with calls_of(talk):
                return await manager.call_tool(f"mcp__{name}", arguments or {})
        return asyncio.run(go())
    return call


ASK = "Sube la nota a 9 y déjame los cambios propuestos"
RISE = {"id": "g1", "rating": 9}
OPEN = {"uri": "hoard://games/game/g1", "request": "Subir la nota"}


def test_a_write_waits_until_a_proposal_is_open_and_then_goes_into_it(monkeypatch):
    app = App()
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", ASK)
    assert call("games__game_get")["exit_code"] == 0
    stopped = call("games__game_update", RISE)
    assert stopped["error_code"] == "PROPOSAL_FIRST" and "proposal_open" in stopped["error"] and stopped["effect_not_dispatched"]
    call("games__proposal_open", OPEN)
    assert "not_in_the_proposal" not in call("games__game_update", RISE)
    assert app.original == [] and app.apart == [RISE]


def test_an_app_that_does_not_hear_the_conversation_never_writes_while_its_proposal_is_open(monkeypatch):
    app = App(hears=False)
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", "Mira el juego")                       # opened by the agent on its own: the promise is the same
    call("games__proposal_open", OPEN)
    stopped = call("games__game_update", RISE)
    assert "proposal_add" in stopped["error"] and app.original == []
    call("games__proposal_add", {"proposal": "P1", "changes": [RISE]})
    call("games__proposal_ready", {"proposal": "P1"})
    guard.turn("talk-1", "Vale, y ahora sube la nota a 9")
    call("games__game_update", RISE)
    assert app.original == [RISE]


def test_an_app_without_proposals_is_left_alone_and_the_answer_says_so(monkeypatch):
    app = App(proposes=False)
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", ASK)
    stopped = call("games__game_update", RISE)
    assert "has no proposals" in stopped["error"] and "Nothing has been changed" in stopped["error"] and app.original == []
    guard.turn("talk-1", "Sí, hazlo")
    assert call("games__game_update", RISE)["exit_code"] == 0 and app.original == [RISE]


def test_a_proposal_opened_through_the_hub_is_not_bypassed_by_the_apps_own_connector(monkeypatch):
    app = App(proposes=False, hears=False)
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", ASK)
    through = lambda tool, given: call("hub__hub_call_app", {"app": "games", "tool": tool, "arguments": given})
    assert through("game_update", RISE)["error_code"] == "PROPOSAL_FIRST"
    through("proposal_open", OPEN)
    assert call("games__game_update", RISE)["error_code"] == "PROPOSAL_FIRST" and app.original == []
    assert through("game_update", RISE)["exit_code"] == 0
    assert app.original == [] and app.apart == [RISE]


def test_what_was_handed_over_is_not_finished_by_hand_and_the_rest_of_the_request_goes_on(monkeypatch):
    app, other = App(), App(proposes=False)
    call = house(monkeypatch, games=app, ledger=other)
    guard.turn("talk-1", "Apunta el gasto y déjame propuestos los cambios del juego")
    call("games__proposal_open", OPEN)
    call("games__game_update", RISE)
    call("ledger__game_update", {"amount": 12})
    call("games__proposal_ready", {"proposal": "P1"})
    assert "already been handed over" in call("games__game_update", {**RISE, "notes": "x"})["error"]
    assert call("games__game_update", {"id": "g2"})["exit_code"] == 0
    assert app.original == [{"id": "g2"}] and other.original == [{"amount": 12}]


def test_a_change_the_proposal_did_not_take_is_said(monkeypatch):
    app = App(misses=True)
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", ASK)
    call("games__proposal_open", OPEN)
    missed = call("games__game_update", RISE)
    assert "P1" in missed["not_in_the_proposal"] and "made this change at once" in format_tool_result("mcp: game_update", missed)


def test_nobody_else_notices(monkeypatch):
    app = App()
    call = house(monkeypatch, games=app)
    guard.turn("talk-1", ASK)
    guard.turn("talk-2", "Pon un 9 a Hades")
    assert call("games__game_update", RISE, talk="talk-2")["exit_code"] == 0
    assert call("games__game_update", RISE, talk="")["exit_code"] == 0 and len(app.original) == 2
    guard.turn("talk-1", "sigue")
    assert call("games__game_update", RISE)["error_code"] == "PROPOSAL_FIRST"


@pytest.mark.parametrize("name,reads", [("estimate_repository", True), ("list_excerpts", True), ("gamer_get", True), ("prepare_reader", False), ("photos_album", False),
                                        ("check_and_save", False), ("deliver_excerpt", False)])
def test_a_tool_that_does_not_say_whether_it_writes_goes_by_its_name(name, reads):
    assert guard.sounds_like_reading({"name": name}) is reads
    assert not guard.sounds_like_reading({"name": name, "annotations": {"readOnlyHint": False}})


def test_a_whole_turn_keeps_what_was_asked_first(monkeypatch, tmp_path):
    """The words of the person reach the guard from the turn itself, and the refusal reaches the model as something to put right."""
    import src.agent_loop as al
    from tests.test_agent_harness_loop import _collect, _patch_common, _scripted_stream

    app = App()
    call = house(monkeypatch, games=app)
    _patch_common(monkeypatch)
    answers = []

    async def execute(block, *_a, **_k):
        result = await asyncio.to_thread(call, "games__game_update", RISE, "talk-9")
        answers.append(result)
        return "mcp: games", result
    monkeypatch.setattr(al, "execute_tool_block", execute, raising=False)
    _scripted_stream(monkeypatch, [("```bash\necho x\n```", "tool_calls"), ("Listo.", "stop")])
    _collect(al.stream_agent_loop("http://127.0.0.1:11434/v1", "qwen3-coder:30b", [{"role": "user", "content": ASK}], session_id="talk-9",
                                  max_rounds=2, relevant_tools={"bash"}, workspace=str(tmp_path), security_gate_bypass=True))
    assert answers and answers[0]["error_code"] == "PROPOSAL_FIRST" and app.original == []
    from src.tool_result import effect_certainty, normalize_tool_result
    assert effect_certainty(normalize_tool_result(answers[0]), effect_class="external", raw=answers[0]) == "none"
