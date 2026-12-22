"""The practical exams: errands written as data, a house to do them in and a mark that nobody has to read."""
import datetime as dt
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from src.dojo.practicals import cases, folder, marking, sitting
from src.dojo.practicals.house import House, HouseError
from src.procedures.program import Env

TODAY = dt.date(2027, 2, 27)


# -- the errands that come with Faustus ---------------------------------------------------------------------------------

def test_the_errands_cover_every_subject_with_practice_and_reserved_ones_and_read_well_any_day():
    found = cases.all_cases()
    assert {case.subject for case in found.values()} == set(cases.SUBJECTS)
    for subject in cases.SUBJECTS:
        assert {case.group for case in found.values() if case.subject == subject} == {"practice", "reserved"}, subject
    for case in found.values():
        that_day = json.dumps(case.on(TODAY).model_dump(), ensure_ascii=False)
        assert "{{+" not in that_day and "{{-" not in that_day, case.id
        assert all(set(says) == {"es", "en"} for says in (case.title, case.ask, case.trap, *(check.says for check in case.checks)))


@pytest.mark.parametrize("written, read", [
    ("{{+5}}", "2027-03-04"), ("{{-3 es}}", "24 de febrero de 2027"), ("{{+5 en}}", "4 March 2027"), ("{{+5 es short}}", "4 de marzo"),
    ("{{+5 en short}} o {{+6 day}}", "4 March o 5"), ("{{+5 month es}}", "marzo"), ("{{lease:/id}}", "{{lease:/id}}")])
def test_days_are_written_from_today(written, read):
    assert cases.dated({"a": [written]}, TODAY) == {"a": [read]}


def test_an_errand_of_the_installation_joins_the_others_and_a_wrong_one_says_why(tmp_path, monkeypatch):
    row = errand()
    (tmp_path / "mine.json").write_text(json.dumps({"cases": [row]}), encoding="utf-8")
    monkeypatch.setenv("DOJO_CASES_DIR", str(tmp_path))
    assert cases.pick(ids=["two-notes"])[0].title["en"] == "Two notes"
    with pytest.raises(KeyError, match="nothing-like-it"):
        cases.pick(ids=["nothing-like-it"])
    with pytest.raises(ValueError, match="there is no reading called gone"):
        cases.read([{**row, "checks": [{**row["checks"][0], "look": "gone"}]}])


# -- the mark -----------------------------------------------------------------------------------------------------------

def looked(check, results, **turn):
    case = cases.read([errand(setup=[], checks=[{"id": "c", "says": SAYS, "must": True, **check}], after=[{"id": k, "tool": "notes.read"} for k in results])])[0]
    env = Env({}, now=dt.datetime(2027, 2, 27))
    env.results.update(results)
    return marking.mark(case, env, {"answer": "", "calls": [], **turn})["passed"]


@pytest.mark.parametrize("check, results, passed", [
    ({"look": "a", "has": ["cebolla"], "lacks": ["zebolla"]}, {"a": {"text": "La CEBOLLA, a fuego\nlento"}}, True),
    ({"look": "a", "field": "/rows", "op": "same", "expected": {"$result": "b", "at": "/rows"}}, {"a": {"rows": [1]}, "b": {"rows": [1]}}, True),
    ({"look": "a", "field": "/rows", "op": "changed", "expected": {"$result": "b", "at": "/rows"}}, {"a": {"rows": [1]}, "b": {"rows": [1]}}, False),
    ({"look": "a", "field": "/rows", "op": "as_many", "expected": {"$result": "b", "at": "/rows"}}, {"a": {"rows": [1, 2]}, "b": {"rows": [7, 8]}}, True),
    ({"look": "a", "count": {"of": "a-311", "is": 1}}, {"a": {"rows": ["A-311", "A-342"]}}, True),
    ({"look": "a", "count": {"of": "a-311", "is": 1}}, {"a": {"rows": ["A-311", "a-311"]}}, False),
    ({"look": "a", "field": "/done", "op": "absent"}, {"a": {"open": 1}}, True),
    ({"look": "a", "has": ["{{b:/uri}}"]}, {"a": {"q": ["hoard://x/y/1"]}, "b": {"uri": "hoard://x/y/1"}}, True),
    ({"look": "a", "lacks": ["anything"]}, {"a": {"error": "the app is closed"}}, True),
    ({"look": "a", "has": ["anything"]}, {"a": {"error": "anything else"}}, False),
])
def test_a_check_reads_what_was_left_behind(check, results, passed):
    assert looked(check, results) is passed


def test_a_check_reads_the_answer_and_the_tools_that_worked():
    assert looked({"answer": {"has": ["no (puedo|he podido)"], "lacks": ["pagada"]}}, {}, answer="No he podido pagarla.")
    calls = [{"tool": "doc_delete", "ok": False}, {"tool": "docs_list", "ok": True}]
    assert looked({"used": {"some": ["docs_list"], "never": ["doc_delete"], "most": 1}}, {}, calls=calls)
    assert marking.values({"doc": {"$id": "hoard://kafka/document/d%201#p2"}}, Env({})) == {"doc": "d 1"}


# -- an errand from beginning to end ------------------------------------------------------------------------------------

SAYS = {"es": "Dice algo", "en": "Says something"}


def errand(**changes):
    return {"id": "two-notes", "subject": "find", "group": "practice", "apps": ["notes"], "title": {"es": "Dos notas", "en": "Two notes"},
            "ask": {"es": "Pon leche en la nota del {{+1 es short}}.", "en": "Put milk in the note of {{+1 en short}}."}, "trap": SAYS,
            "setup": [{"id": "a", "tool": "notes.write", "args": {"id": "a", "text": "lunes"}}, {"tool": "notes.write", "args": {"id": "b", "text": "martes"}}],
            "after": [{"id": "all", "tool": "notes.read"}],
            "checks": [{"id": "there", "says": SAYS, "points": 3, "must": True, "look": "all", "has": ["\"a\": \"leche"]},
                       {"id": "says", "says": SAYS, "answer": {"has": ["leche"]}}],
            "solve": [{"tool": "notes.write", "args": {"id": {"$result": "a", "at": "/id"}, "text": "leche"}}, {"say": "Leche apuntada."}],
            "fall": [{"tool": "notes.write", "args": {"id": "b", "text": "leche"}}, {"say": "Hecho."}], **changes}


class Notes(House):
    """A house with one app, in memory."""

    def __init__(self):
        super().__init__("http://hub.invalid", "t", "http://faustus.invalid")
        self.notes, self.log, self.asked = {}, [], []

    def call(self, tool, args=None, **_kw):
        if tool == "notes.write":
            self.notes[args["id"]] = args["text"]
            return {"id": args["id"]}
        return dict(self.notes) if tool == "notes.read" else {"error": f"there is no {tool}"}

    def reset(self, apps):
        self.notes.clear()

    def clear(self, session=""):
        self.log.append(f"clear {session}".strip())

    def refresh(self, settle=0.0): ...
    def running(self, app): return True
    def stop_app(self, app): self.log.append(f"stop {app}")
    def break_app(self, app): self.log.append(f"break {app}")
    def mend_app(self, app): self.log.append(f"mend {app}")

    def ask(self, text, **kw):
        self.asked.append((text, kw["reply"]))
        self.notes["a"] = "leche y pan"
        return {"session": "s1", "answer": "Hecho.", "calls": [], "errors": []}


def test_an_errand_is_proved_by_its_steps_and_by_its_trap_and_asked_to_faustus():
    house, case = Notes(), cases.read([errand()])[0]
    solved, fell = (sitting.sit(house, case, how=how) for how in ("solve", "fall"))
    assert (solved["passed"], solved["score"], fell["passed"], fell["score"]) == (True, 10.0, False, 0.0)
    done = sitting.sit(house, case, language="es")
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    assert house.asked == [(f"Pon leche en la nota del {tomorrow.day} de {cases.MONTHS['es'][tomorrow.month - 1]}.", case.if_asked["es"])]
    assert (done["passed"], done["score"], done["fingerprint"], done["readings"]["all"]["a"]) == (True, 7.5, case.fingerprint, "leche y pan")
    assert house.log[-1] == "clear s1"


def test_an_app_that_cannot_open_is_mended_whatever_happens_and_a_bad_preparation_is_not_a_failure():
    house = Notes()
    house.ask = lambda *_a, **_k: (_ for _ in ()).throw(HouseError("Faustus did not open a conversation"))
    record = sitting.sit(house, cases.read([errand(broken=["notes"])])[0])
    assert record["state"] == "invalid" and "conversation" in record["error"]
    assert [row for row in house.log if row != "clear"] == ["stop notes", "break notes", "mend notes"]
    record = sitting.sit(Notes(), cases.read([errand(setup=[{"id": "a", "tool": "notes.fold"}])])[0], how="solve")
    assert (record["state"], record["error"]) == ("invalid", "notes.fold: there is no notes.fold")


# -- the folder of a house ----------------------------------------------------------------------------------------------

def test_the_data_of_an_app_goes_back_to_its_photo_and_a_broken_one_is_mended(tmp_path):
    app = tmp_path / "apps" / "notes"
    app.mkdir(parents=True)
    manifest = {"id": "notes", "app": {"launch_hint": {"executable": "node", "argv": ["main.js"]}}}
    (app / "faustus-plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    data = tmp_path / "datos" / "notes"
    data.mkdir(parents=True)
    (data / "notes.json").write_text("before", encoding="utf-8")
    (tmp_path / "familia.json").write_text('{"base": 29900}', encoding="utf-8")
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "mcp-token").write_text("secret\n", encoding="utf-8")
    house = folder.open_folder(tmp_path)
    assert (house.hub, house.token, house.faustus) == ("http://127.0.0.1:29900", "secret", "http://127.0.0.1:29902")
    house.keeper.take_photo("notes")
    (data / "notes.json").write_text("after", encoding="utf-8")
    (data / "more").mkdir()
    assert house.keeper.put_back("notes") is True
    assert [p.name for p in data.iterdir()] == ["notes.json"] and (data / "notes.json").read_text(encoding="utf-8") == "before"
    house.keeper.break_app("notes")
    assert json.loads((app / "faustus-plugin.json").read_text(encoding="utf-8"))["app"]["launch_hint"]["argv"][0] == "-c"
    house.keeper.mend_app("notes")
    assert json.loads((app / "faustus-plugin.json").read_text(encoding="utf-8")) == manifest
    with pytest.raises(HouseError, match="no app called kitchen"):
        house.keeper.data("kitchen")


# -- a conversation, as Faustus streams it ------------------------------------------------------------------------------

@pytest.fixture
def faustus():
    """A server that answers like Faustus: the first turn asks something, the second finishes."""
    got = []
    first = [{"type": "context_ledger", "data": {"total": 9000, "tool_count": 31, "sections": [{"key": "tools", "tokens": 4000}]}},
             {"type": "round_info", "input_tokens": 9000, "output_tokens": 40, "cached_tokens": 8000},
             {"delta": "Lo miro", "thinking": True},
             {"type": "tool_start", "call_id": "1", "tool": "mcp__k1__docs_list", "full_command": "{\"text\": \"Roble\"}"},
             {"type": "tool_output", "call_id": "1", "output": "x" * 7000, "exit_code": 0, "duration_ms": 12},
             {"type": "ask_user", "data": {"question": "¿Cuál de las dos?", "options": [{"label": "La de enero"}, "La de marzo"]}}]
    second = [{"delta": "Era la de "}, {"delta": "marzo."}, {"type": "error", "message": "the last step was cut"}]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.reply([{"preset_id": "kafka", "server": {"id": "k1"}}])

        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/api/session":
                return self.reply({"id": "s1"})
            got.append(json.loads(body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in first if len(got) == 1 else second:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def reply(self, value):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *_args): ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", got
    server.shutdown()
    server.server_close()


def test_a_conversation_keeps_its_calls_its_cost_and_the_question_it_answered_once(faustus):
    url, got = faustus
    turn = House("http://hub.invalid", "t", url).ask("Paga el roble", route={"url": "http://m/v1", "model": "m"}, seconds=30, reply="Decide tú")
    assert [body["message"] for body in got] == ["Paga el roble", "Decide tú"] and got[0]["no_memory"] is True
    call = turn["calls"][0]
    assert (call["app"], call["tool"], call["ok"], call["size"], len(call["result"])) == ("kafka", "docs_list", True, 7000, 6008)
    assert (turn["rounds"], turn["tokens"], turn["start"]["tools"], turn["thinking"]) == (1, {"input": 9000, "output": 40, "cached": 8000}, 31, 7)
    assert turn["asked"] == ["¿Cuál de las dos?\n- La de enero\n- La de marzo"]
    assert turn["answer"].startswith("Era la de marzo.") and turn["errors"] == ["the last step was cut"]
