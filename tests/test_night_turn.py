"""The night turn (src/night): what it chooses, how it makes a piece, and what the person decides in the morning."""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from src.night import brain as brain_mod, checks, choose, edits, family, gaps, offers, shift, sources, store, targets

OWNER = "ana"

REPORT = """# Memoria del proyecto

## Resumen

El proyecto reunió a 14 personas durante tres meses y terminó dentro del plazo previsto, con dos entregas públicas.

## Presupuesto

## Riesgos

TODO: escribir los riesgos con lo que salió en la reunión

## Cierre

Las dos entregas públicas se hicieron en marzo y en mayo, y las dos salieron en la fecha prevista.
"""


@pytest.fixture(autouse=True)
def _apart(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "root", lambda: str(tmp_path / "night"))
    monkeypatch.setattr(family, "hub", lambda *a, **k: (None, None))
    monkeypatch.setattr(brain_mod, "QUIET_S", 0.0)
    monkeypatch.setattr(brain_mod, "POLL_S", 0.01)
    monkeypatch.setattr(brain_mod, "person_active", lambda: False)
    family._proposers.clear()
    shift._stop.clear()

    async def look(page, image):
        return checks.row("looks", None, "sin navegador", "no browser")
    monkeypatch.setattr(checks, "look", look)

    async def no_visits(brain, owner, day):
        return []
    monkeypatch.setattr(shift, "_visits", no_visits)        # they have their own tests
    from core.database import Base, engine, get_db_session, Document, Session, Note, ChatMessage
    Base.metadata.create_all(engine)
    yield
    with get_db_session() as db:
        for model in (ChatMessage, Document, Note, Session):
            for row in db.query(model).all():
                db.delete(row)
        db.commit()


def add_chat(messages, *, name="Memoria", owner=OWNER, hours=5, folder=None, meta=None):
    from core.database import ChatMessage, Session, get_db_session
    ident, at = str(uuid.uuid4()), datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    with get_db_session() as db:
        db.add(Session(id=ident, name=name, endpoint_url="http://127.0.0.1:1/v1", model="m", owner=owner, folder=folder, last_message_at=at))
        for i, (role, text) in enumerate(messages):
            db.add(ChatMessage(id=str(uuid.uuid4()), session_id=ident, role=role, content=text, timestamp=at + timedelta(seconds=i),
                               meta_data=json.dumps(meta) if meta and i == len(messages) - 1 else None))
        db.commit()
    return ident


def add_document(text=REPORT, *, title="Memoria del proyecto", owner=OWNER, session_id=None, language="markdown"):
    from core.database import Document, DocumentVersion, get_db_session
    ident = str(uuid.uuid4())
    with get_db_session() as db:
        db.add(Document(id=ident, title=title, language=language, current_content=text, version_count=1, owner=owner, session_id=session_id))
        db.add(DocumentVersion(id=str(uuid.uuid4()), document_id=ident, version_number=1, content=text))
        db.commit()
    return ident


def document(ident):
    from core.database import Document, get_db_session
    with get_db_session() as db:
        d = db.query(Document).filter(Document.id == ident).first()
        return d.current_content, d.version_count, d.archived


class Model:
    """A model that answers by the part of the work it is asked for."""

    def __init__(self, monkeypatch, **answers):
        self.answers, self.asked = answers, []
        from src import fresh_llm

        async def ask(owner, messages, **kw):
            system = messages[0]["content"]
            part = ("judge" if "without them" in system else "brief" if "write the brief" in system else "changes" if "with the changes" in system
                    else "reread" if "You did not write it" in system else "app" if "inside one of their apps" in system else "draft")
            self.asked.append((part, messages[-1]["content"]))
            answer = self.answers.get(part, "{}")
            if isinstance(answer, list):
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
            answer = answer(messages[-1]["content"]) if callable(answer) else answer
            if isinstance(answer, Exception):
                raise answer
            return (json.dumps(answer, ensure_ascii=False) if isinstance(answer, dict) else answer), {"model": "sim", "endpoint": "http://127.0.0.1:1", "source": "test"}
        monkeypatch.setattr(fresh_llm, "ask", ask)
        monkeypatch.setattr(brain_mod.Brain, "_url", lambda self: "http://127.0.0.1:1/v1")

    def count(self, part):
        return sum(p == part for p, _ in self.asked)


BRIEF = {"title": "Memoria del proyecto", "form": "document", "aim": "Completar la memoria", "requirements": ["Explica el presupuesto", "Dice los riesgos"],
         "words": 120, "summary": "La memoria con el presupuesto y los riesgos escritos.", "needs_person": ""}
JUDGE = {"unfinished": True, "missing": "Faltan el presupuesto y los riesgos.", "title": "Memoria del proyecto", "alone": 0.9, "needs_person": "", "checkable": 0.9}
FILLED = ("<change><where>gap 1</where><text>El gasto se repartió entre las dos entregas y no hubo que pedir más.</text><why>sección vacía</why></change>"
          "<change><where>gap 2</where><text>El riesgo principal fue llegar tarde a la segunda entrega.</text><why>hueco</why></change>")
PASSED = {"requirements": [{"n": 1, "met": True, "quote": "El gasto se repartió entre las dos entregas"},
                           {"n": 2, "met": True, "quote": "El riesgo principal fue llegar tarde"}], "invented": [], "wrong": [], "verdict": "deliver"}


# -- what is missing -------------------------------------------------------------

def test_gaps_are_empty_sections_marks_and_cut_endings_not_ordinary_words():
    found = gaps.find(REPORT)
    assert [(g.kind, g.where) for g in found] == [("empty_section", "Presupuesto"), ("placeholder", "Riesgos")]
    assert not gaps.find("# Plan\n\nTodo va bien. Falta poco (falta el aire), y la cita [...] sigue. Mira [completar el registro](https://x.es).")
    assert gaps.find("value = 1  # TODO: read it from the file\n", "python")[0].kind == "placeholder"
    assert gaps.find("Una frase larga. " * 30 + "\n\nY la última frase que se quedó cortada justo aquí en el")[0].kind == "cut_ending"


def test_changes_leave_every_other_character_alone_and_survive_a_moved_text():
    found = gaps.find(REPORT)
    changes, problems = edits.parse(FILLED, REPORT, found)
    result = edits.apply(REPORT, changes)
    assert not problems and not gaps.find(result) and edits.untouched(REPORT, result, changes)
    moved = "Nota previa.\n\n" + REPORT.replace("El proyecto reunió", "Este proyecto reunió")
    text, placed, lost = edits.merge(moved, changes)
    assert placed == [1, 2] and not lost and text.startswith("Nota previa.") and "El riesgo principal" in text and "TODO" not in text
    _, placed, lost = edits.merge(moved.replace("TODO: escribir los riesgos con lo que salió en la reunión", "Ya los escribí yo."), changes)
    assert placed == [1] and lost == [2]


def test_the_page_shows_what_was_written_and_only_that():
    base = "# A\n\nYa estaba.\n\n## B\n\nTODO: esto\n\nLlegan TODO: cuántas"
    first, second = gaps.find(base)
    changes = [edits.make(base, first.start, first.end, "Nuevo uno.\n\n- punto\n- otro"), edits.make(base, second.start, second.end, "catorce")]
    page = checks.rendered(edits.dressed(base, changes), "markdown")
    assert '<p class="new">Nuevo uno.</p>' in page and '<li class="new">punto</li>' in page and "<mark>catorce</mark>" in page
    assert "<p>Ya estaba.</p>" in page and edits.NEW not in page and edits.END not in page


def test_a_change_whose_place_is_not_there_is_a_problem_not_a_guess():
    changes, problems = edits.parse("<change><where>replace: una frase que no existe</where><text>x</text></change>", REPORT, [])
    assert not changes and "not in the text exactly once" in problems[0]


# -- choosing ---------------------------------------------------------------------

async def test_own_unfinished_things_are_found_and_machine_chats_are_not():
    mine = add_chat([("user", "Escribe la memoria del proyecto con los apuntes"), ("assistant", "Aquí va la primera parte"), ("user", "mañana seguimos con el presupuesto")])
    add_chat([("user", "Escribe el resumen de cada noticia")], name="[Task] noticias")
    add_chat([("user", "Redacta el informe")], folder="Tasks")
    add_chat([("user", "gracias"), ("assistant", "De nada")], name="Charla")
    add_chat([("user", "Escribe el acta"), ("assistant", "¿Cuál prefieres, la corta o la larga?")], name="Acta")
    doc = add_document()
    found, _, failed = sources.gather(OWNER)
    keys = {c.key: c for c in found}
    assert not failed and f"chat:{mine}" in keys and f"doc:{doc}" in keys
    assert [s.code for s in keys[f"chat:{mine}"].signals] == ["no_reply", "later"]
    assert not any("Task" in c.title or c.title == "Charla" for c in found)


async def test_the_choice_puts_marks_first_varies_and_says_what_it_leaves_out(monkeypatch):
    doc = add_document()
    add_document(REPORT.replace("Memoria", "Otra memoria"), title="Informe de compras")
    waiting = add_chat([("user", "Redacta la carta al ayuntamiento"), ("assistant", "Necesito que me digas la dirección. ¿Cuál es?")], name="Carta")
    store.add_mark(OWNER, title="Guion del vídeo", ask="Escribe el guion de un vídeo de dos minutos sobre el proyecto")
    monkeypatch.setattr(sources, "calendar", lambda owner: [{"id": "k", "title": "Entrega memoria del proyecto", "due": time.time() + 86400}])
    plan = await choose.plan(OWNER, limit=3, spare=0)
    titles = [c.title for c in plan["chosen"]]
    assert titles[0] == "Guion del vídeo" and titles[1] == "Memoria del proyecto" and "mañana" in plan["chosen"][1].why["es"]
    assert plan["chosen"][1].key == f"doc:{doc}"
    assert waiting and all(c.title != "Carta" for c in plan["chosen"])


async def test_what_was_discarded_does_not_come_back(monkeypatch):
    doc = add_document()
    cand = next(c for c in sources.documents(OWNER) if c.key == f"doc:{doc}")
    choose.score(cand)
    assert choose.refuse(cand, [], []) == ""
    once = [{"key": cand.key, "verdict": "discarded", "created": time.time() + 5, "title": cand.title}]
    assert "no ha cambiado" in choose.refuse(cand, once, [])
    changed = [{**once[0], "created": cand.touched - 100}]
    assert choose.refuse(cand, changed, []) == ""
    assert "dos veces" in choose.refuse(cand, changed * 2, [])
    alike = [{"key": "doc:other", "verdict": "discarded", "created": 0, "title": "La memoria de aquel proyecto"}]
    assert "se parece" in choose.refuse(cand, alike, [])


async def test_the_model_can_say_that_it_was_already_finished(monkeypatch):
    add_document()
    Model(monkeypatch, judge={**JUDGE, "unfinished": False})
    plan = await choose.plan(OWNER, brain=brain_mod.Brain(OWNER, deadline=time.time() + 60))
    assert not plan["chosen"] and plan["left_out"][0]["reason"] == "ya estaba terminado"


# -- a night, from the choice to the decision -----------------------------------------

async def night(monkeypatch, **answers):
    model = Model(monkeypatch, **{"judge": JUDGE, "brief": BRIEF, "changes": FILLED, "reread": PASSED, **answers})
    done = await shift.run(OWNER, "2026-12-22", time.time() + 600)
    return model, done


async def test_a_night_completes_a_document_without_touching_it_and_keeping_it_writes_a_version(monkeypatch):
    doc = add_document()
    model, done = await night(monkeypatch)
    assert done["state"] == "done" and model.count("reread") == 1
    assert document(doc)[:2] == (REPORT, 1)                      # nothing of the person's changed
    seen = shift.deliveries(OWNER)
    piece = seen["pieces"][0]
    assert seen["waiting"] == 1 and piece["state"] == "ready" and piece["actions"] == ["keep", "discard", "continue"]
    assert "Presupuesto" in piece["changes_text"]["es"] and all(c["ok"] is not False for c in piece["checks"])
    assert piece["preview"]["url"].endswith("/preview")
    kept = targets.decide(OWNER, piece["id"], "keep")
    text, version, _ = document(doc)
    assert version == 2 and "El riesgo principal" in text and "14 personas" in text and kept["result"]["version"] == 2
    targets.decide(OWNER, piece["id"], "undo")
    assert document(doc)[0] == REPORT


async def test_only_some_of_the_changes_can_be_kept(monkeypatch):
    doc = add_document()
    await night(monkeypatch)
    piece = shift.deliveries(OWNER)["pieces"][0]
    targets.decide(OWNER, piece["id"], "keep", changes=[1])
    text = document(doc)[0]
    assert "El gasto se repartió" in text and "TODO" in text


async def test_a_piece_that_does_not_pass_is_corrected_and_if_it_still_fails_it_is_not_delivered(monkeypatch):
    add_document()
    half = "<change><where>gap 1</where><text>El gasto se repartió entre las dos entregas.</text></change>"
    model, done = await night(monkeypatch, changes=[half, FILLED])
    assert done["state"] == "done" and model.count("changes") == 2 and model.count("reread") == 1
    store.save_piece({**store.pieces(OWNER)[0], "state": "discarded", "key": "x"})
    invented = {**PASSED, "invented": [{"quote": "El riesgo principal fue llegar tarde", "why": "no está en los apuntes"}], "verdict": "correct"}
    model = Model(monkeypatch, judge=JUDGE, brief=BRIEF, changes=FILLED, reread=invented)
    done = await shift.run(OWNER, "2026-12-23", time.time() + 600)
    assert done["state"] == "empty" and model.count("reread") == 4
    seen = shift.deliveries(OWNER, day="2026-12-23")
    assert not seen["pieces"] and "no pasó sus comprobaciones" in seen["not_delivered"][0]["reason"]


async def test_a_marked_request_becomes_a_new_document_in_its_chat(monkeypatch):
    chat = add_chat([("user", "Quiero un guion de dos minutos sobre el huerto"), ("assistant", "Vale")], name="Huerto")
    asked = shift.queue(OWNER, {"session_id": chat, "title": "Guion del huerto", "instruction": "Escribe el guion"})
    script = "# Guion del huerto\n\n" + "El huerto se riega al amanecer y se recoge por la tarde, con calma y sin prisa. " + "Cada bancal tiene su momento y su cuidado. " * 3 + \
             "\n\n## Final\n\nLa cámara se queda en la puerta mientras las vecinas cierran el huerto y vuelven a casa hablando de lo que plantarán en primavera, que ya está cerca."
    ok = {"requirements": [{"n": 1, "met": True, "quote": "se riega al amanecer"}], "invented": [], "wrong": []}
    _, done = await night(monkeypatch, brief={**BRIEF, "title": "Guion del huerto", "requirements": ["Habla del riego"], "words": 80}, draft=f"<piece>{script}</piece>", reread=ok)
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert done["state"] == "done" and piece["asked"] and piece["mark"] == asked["id"] and piece["preview"]["text"].startswith("# Guion")
    kept = targets.decide(OWNER, piece["id"], "keep")["result"]
    assert kept["new"] and kept["url"] == f"/studio?s={chat}&doc={kept['document_id']}" and document(kept["document_id"])[0].startswith("# Guion")
    assert store.marks(OWNER, state="queued") == []
    targets.decide(OWNER, piece["id"], "undo")
    assert document(kept["document_id"])[2] is True


async def test_a_question_only_the_person_can_answer_is_asked_in_the_morning(monkeypatch):
    asked = shift.queue(OWNER, {"title": "Carta", "instruction": "Escribe la carta"})
    await night(monkeypatch, brief={**BRIEF, "needs_person": "¿A quién va dirigida?"})
    seen = shift.deliveries(OWNER)
    assert seen["questions"][0]["mark"] == asked["id"]
    assert not seen["pieces"] and seen["questions"][0]["question"] == "¿A quién va dirigida?"
    mark = shift.queue(OWNER, {"answer_to": seen["questions"][0]["id"], "instruction": "A la directora"})
    assert mark["when"] == "now" and mark["ask"].endswith("¿A quién va dirigida?\nA la directora") and not shift.deliveries(OWNER)["questions"]


async def test_what_the_person_keeps_and_discards_is_read_before_and_told_after(monkeypatch):
    from src import family_taste
    told, asked = [], []
    monkeypatch.setattr(family_taste, "brief", lambda uri, **kw: asked.append((uri, kw["proposal"])) or "- No añadas adverbios en -mente (descartó 18 de 20)")
    monkeypatch.setattr(family_taste, "tell", lambda group, cases, **kw: told.append((group, [c["verdict"] for c in cases])))
    ident = add_document()
    model, _done = await night(monkeypatch)
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert asked == [(f"hoard://faustus/document/{ident}", f"faustus:{piece['id']}")]
    assert all("No añadas adverbios" in text for part, text in model.asked if part == "changes") and model.count("changes") == 1
    targets.decide(OWNER, piece["id"], "keep", changes=[2])
    targets.decide(OWNER, piece["id"], "undo")
    assert told == [(piece["id"], ["discarded", "kept"]), (piece["id"], [])]


async def test_discarding_leaves_a_lesson_the_next_piece_reads(monkeypatch):
    add_document()
    await night(monkeypatch)
    piece = shift.deliveries(OWNER)["pieces"][0]
    targets.decide(OWNER, piece["id"], "discard", reason="demasiado seco")
    assert store.lessons(OWNER)[0]["why"] == "demasiado seco"
    shift.queue(OWNER, {"title": "Otra", "instruction": "Escribe otra cosa"})
    model = Model(monkeypatch, brief={**BRIEF, "needs_person": "¿Cuál?"})
    await shift.run(OWNER, "2026-12-23", time.time() + 600)
    assert "demasiado seco" in dict(model.asked)["brief"]
    targets.decide(OWNER, piece["id"], "undo")
    assert store.lessons(OWNER) == []


# -- the clock, the person and the budget ------------------------------------------------

def test_the_window_crosses_midnight_and_is_named_by_its_morning(monkeypatch):
    conf = {"start": "01:30", "end": "07:30"}
    at = lambda h, m=0, d=22: datetime(2026, 12, d, h, m).timestamp()  # noqa: E731
    assert shift.window(at(3), conf) == (at(1, 30), at(7, 30), True)
    assert shift.window(at(23, d=21), conf) == (at(1, 30), at(7, 30), False)
    late = {"start": "23:00", "end": "06:00"}
    assert shift.window(at(23, 30, d=21), late) == (at(23, d=21), at(6), True)
    assert shift.day_of(at(6)) == "2026-12-22"


async def test_the_clock_starts_the_night_once_and_announces_it_once(monkeypatch):
    add_document()
    Model(monkeypatch, judge=JUDGE, brief=BRIEF, changes=FILLED, reread=PASSED)
    told = []
    monkeypatch.setattr(family, "emit", lambda event, data: told.append((event, data)) or True)
    monkeypatch.setattr(shift, "owners", lambda: [OWNER])
    monkeypatch.setattr(offers, "find", lambda owner, now=None: None)
    inside = datetime.now().replace(hour=3, minute=0, second=0, microsecond=0)
    real = time.time
    monkeypatch.setattr(brain_mod.Brain, "check", lambda self: None)
    await shift.tick(inside.timestamp())
    await shift._running[OWNER]
    await shift.tick(inside.timestamp() + 60)
    assert len(store.pieces(OWNER)) == 1 and not told
    after = inside.replace(hour=7, minute=31).timestamp()
    await shift.tick(after)
    await shift.tick(after + 60)
    assert [e for e, _ in told] == ["night.ready"] and told[0][1]["count"] == 1 and real() > 0


async def test_a_turn_started_by_hand_leaves_the_night_its_place_and_goes_on_after_a_restart(monkeypatch):
    add_document()
    Model(monkeypatch, judge=JUDGE, brief=BRIEF, changes=FILLED, reread=PASSED)
    told = []
    monkeypatch.setattr(family, "emit", lambda event, data: told.append((event, data)) or True)
    monkeypatch.setattr(shift, "owners", lambda: [OWNER])
    monkeypatch.setattr(offers, "find", lambda owner, now=None: None)
    monkeypatch.setattr(shift, "window", lambda now=None, conf=None: (time.time() + 3600, time.time() + 7200, False))
    now = time.time()
    hand = f"{datetime.fromtimestamp(now - 60):%Y-%m-%dT%H%M%S}"
    store.save_night({"owner": OWNER, "day": hand, "state": "working", "started": now - 60, "ends": now + 600, "limit": 1, "tokens": 5, "plan": [], "left_out": []})
    left = store.save_piece({"id": store.new_id("p_"), "owner": OWNER, "day": hand[:10], "state": "making", "created": now - 50, "key": "x", "title": "A medias", "source": "mark", "ref": {}, "kind": "document"})
    order = store.add_mark(OWNER, title="Encargo", ask="Escribe algo", ref={}, when="now")
    store.set_mark(OWNER, order["id"], "making")
    await shift.tick()
    assert (await shift._running[OWNER])["state"] == "done"
    assert store.piece(OWNER, left["id"])["state"] == "interrupted" and store.mark(OWNER, order["id"])["tries"] == 1
    assert len(shift.deliveries(OWNER)["pieces"]) >= 1 and store.night(OWNER, hand[:10]) is None
    await shift.tick(time.time() + 1)
    await shift._running[OWNER]
    await shift.tick(time.time() + 2)
    assert [e for e, _ in told if e == "night.ready"] == ["night.ready"]


async def test_a_night_nobody_closed_is_closed_when_its_hour_came(monkeypatch):
    monkeypatch.setattr(shift, "owners", lambda: [OWNER])
    monkeypatch.setattr(offers, "find", lambda owner, now=None: None)
    monkeypatch.setattr(shift, "window", lambda now=None, conf=None: (time.time() + 3600, time.time() + 7200, False))
    now = time.time()
    store.save_night({"owner": OWNER, "day": "2026-12-01", "state": "working", "started": now - 9000, "ends": now - 60, "tokens": 0, "plan": [], "left_out": []})
    await shift.tick(now)
    assert store.night(OWNER, "2026-12-01")["state"] == "empty"


async def test_it_drops_the_call_when_the_person_starts_a_turn_and_makes_it_again(monkeypatch):
    import asyncio
    active, calls, seen = [False], [], []

    async def slow():
        calls.append(1)
        if len(calls) == 1:
            active[0] = True
            await asyncio.sleep(30)
        return "done"

    def person():
        value = active[0]
        if value and calls:
            active[0] = len(seen) < 2
            seen.append(1)
        return value
    monkeypatch.setattr(brain_mod, "person_active", person)
    brain = brain_mod.Brain(OWNER, deadline=time.time() + 30)
    monkeypatch.setattr(brain, "_url", lambda: None)
    assert await brain.yielding(slow) == "done" and len(calls) == 2


async def test_resting_tonight_ends_the_turn_that_waits_for_the_person(monkeypatch):
    import asyncio
    monkeypatch.setattr(brain_mod, "person_active", lambda: True)
    monkeypatch.setattr(brain_mod.Brain, "usable", lambda self: "")
    monkeypatch.setattr(brain_mod, "QUIET_S", 1.0)
    _start, end, _inside = shift.window()
    day = shift.day_of(end)
    shift._launch(OWNER, shift.run(OWNER, day, time.time() + 600))
    for _ in range(200):
        if (store.night(OWNER, day) or {}).get("waiting_for") == "person":
            break
        await asyncio.sleep(0.01)
    assert shift.running(OWNER) and shift.deliveries(OWNER)["state"] == "working"
    shift.tonight(OWNER, "skip")
    await asyncio.wait_for(shift._running[OWNER], 5)
    assert store.night(OWNER, day)["state"] == "skipped" and not shift.running(OWNER) and shift.overview(OWNER)["next"]["skipped"]
    assert shift.deliveries(OWNER)["state"] == "skipped"
    assert shift.tonight(OWNER, "resume")["night"]["state"] == "planning"


async def test_it_stops_at_the_hour_and_when_the_budget_is_spent(monkeypatch):
    Model(monkeypatch, draft="x" * 400)
    brain = brain_mod.Brain(OWNER, deadline=time.time() + 30, max_tokens=100)
    await brain.ask("s", "u")
    with pytest.raises(brain_mod.Stopped) as stop:
        await brain.ask("s", "u")
    assert stop.value.reason == "budget"
    with pytest.raises(brain_mod.Stopped) as stop:
        await brain_mod.Brain(OWNER, deadline=time.time() - 1).ask("s", "u")
    assert stop.value.reason == "window"


def test_a_paid_model_is_not_used_at_night_unless_allowed(monkeypatch):
    monkeypatch.setattr(brain_mod.Brain, "_url", lambda self: "https://api.example.com/v1")
    brain = brain_mod.Brain(OWNER, deadline=time.time() + 30)
    assert "paid" in brain.usable()
    monkeypatch.setattr(brain_mod, "setting", lambda key, default: True if key == "night_shift_hosted_models" else default)
    assert brain.usable() == ""


async def test_something_ordered_for_now_waits_for_the_night_when_there_is_no_model(monkeypatch):
    monkeypatch.setattr(brain_mod.Brain, "_url", lambda self: None)
    mark = shift.queue(OWNER, {"title": "Guion", "instruction": "Escríbelo", "when": "now"})
    assert (await shift.run_now(OWNER, store.mark(OWNER, mark["id"])))["state"] == "queued"
    assert store.marks(OWNER, state="queued")[0]["when"] == "tonight"


# -- a thing of an app, in a proposal ------------------------------------------------------

async def test_a_thing_of_an_app_is_changed_only_in_a_proposal(monkeypatch):
    uri, sent, kept = "hoard://writer/chapter/7", [], []
    chapter = "# La casa\n\nLlegaron de noche.\n\nTODO: la escena del desván\n\nSe fueron al alba."
    change = {"id": "P1-1", "n": 1, "op": "set", "path": "text", "label": "La casa", "before": "TODO: la escena del desván",
              "after": "Subieron al desván con una sola vela y encontraron las cartas.", "reason": "escena que faltaba"}

    def hub(method, path, body=None, timeout=0):
        if path.startswith("/api/things?"):
            return 200, {"things": [{"uri": uri, "app": "writer", "app_name": "Writer", "kind": "chapter", "type": "text", "title": "La casa",
                                     "updated": datetime.now(timezone.utc).isoformat()}]}
        if path.startswith("/api/things/material"):
            return 200, {"ok": True, "text": chapter, "revision": "r1"}
        if path == "/api/apps/writer/tools":
            return 200, {"tools": [{"name": n, "inputSchema": {}} for n in ("proposal_open", "proposal_add", "proposal_decide", "chapter_get", "chapter_update")]}
        if path == "/api/apps/writer/call":
            sent.append(body)
            return 200, {"ok": True, "result": {"ok": True, "proposal": {"id": "P1"}}}
        if path == "/api/proposals/writer/P1":
            return 200, {"ok": True, "proposal": {"id": "P1", "changes": [change]}}
        if path.startswith("/api/proposals/writer/P1/"):
            kept.append((path.rsplit("/", 1)[-1], body))
            return 200, {"ok": True, "kept": ["P1-1"]}
        return 404, {}
    monkeypatch.setattr(family, "hub", hub)
    steps = [{"tool": "chapter_get", "arguments": {"id": 7}}, {"tool": "chapter_update", "arguments": {"id": 7, "text": "x"}}, {"tool": "proposal_decide", "arguments": {}},
             {"done": True, "summary": "Escribo la escena del desván."}]
    reread = {"requirements": [{"n": 1, "met": True, "quote": "Subieron al desván con una sola vela"}], "invented": [], "wrong": []}
    await night(monkeypatch, app=steps, brief={**BRIEF, "title": "La casa", "requirements": ["Está la escena del desván"]}, reread=reread)
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert piece["kind"] == "app" and piece["proposal"]["id"] == "P1" and piece["changes"][0]["where"] == "La casa"
    calls = {c["tool"]: c for c in sent}
    assert calls["chapter_update"]["mode"] == "propose" and calls["chapter_update"]["proposal"] == "P1"
    assert calls["chapter_update"]["arguments"] == {"id": 7, "text": "x", "_mode": "propose", "_proposal": "P1"}
    assert "proposal_decide" not in calls and calls["proposal_ready"]["arguments"]["proposal"] == "P1"
    targets.decide(OWNER, piece["id"], "keep")
    assert kept == [("decide", {"keep": "all", "by": "person"})]
    targets.decide(OWNER, piece["id"], "undo")
    assert kept[-1][0] == "undo"
    assert shift.deliveries(OWNER)["pieces"][0]["state"] == "ready"
    change["status"] = "kept"           # decided change by change, on the app's own page
    assert shift.deliveries(OWNER)["pieces"][0]["state"] == "kept" and store.lessons(OWNER)[0]["verdict"] == "kept" and len(kept) == 2


async def test_slides_asked_from_a_document_are_another_piece(monkeypatch):
    doc = add_document(title="Guía del huerto", text="# Guía del huerto\n\n## Riego\n\nCada dos días.\n\n## Poda\n\nTODO: cuándo se poda\n")
    shift.queue(OWNER, {"document_id": doc, "instruction": "Haz una presentación con esto"})
    deck = "# Guía del huerto\n\nPara quien llega nuevo\n\n## Riego\n\n- Se riega cada dos días\n- Mejor por la mañana temprano, antes de que apriete el sol\n\nNotas: enseñar la llave del agua y contar cómo se cierra para que no gotee por la noche\n\n## Poda\n\n- Falta decidir la fecha\n- Se pregunta en la próxima reunión\n\nNotas: preguntar quién se queda con las tijeras y cuándo viene\n"
    await night(monkeypatch, draft="<piece>" + deck + "</piece>", brief={**BRIEF, "title": "Guía del huerto", "form": "deck", "goes": "apart", "words": 40, "requirements": ["Dice cada cuánto se riega"]},
                reread={"requirements": [{"n": 1, "met": True, "quote": "Se riega cada dos días"}], "invented": [], "wrong": []})
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert piece["kind"] == "deck" and not store.piece(OWNER, piece["id"]).get("edits")


async def test_an_app_that_writes_for_real_is_left_at_once(monkeypatch):
    uri, sent = "hoard://writer/chapter/7", []

    def hub(method, path, body=None, timeout=0):
        if path.startswith("/api/things?"):
            return 200, {"things": [{"uri": uri, "app": "writer", "app_name": "Writer", "kind": "chapter", "type": "text", "title": "La casa",
                                     "updated": datetime.now(timezone.utc).isoformat()}]}
        if path.startswith("/api/things/material"):
            return 200, {"ok": True, "text": "# La casa\n\nTODO: la escena del desván\n\nSe fueron al alba.", "revision": "r1"}
        if path == "/api/apps/writer/tools":
            return 200, {"tools": [{"name": n} for n in ("proposal_open", "chapter_get", "chapter_update")]}
        if path == "/api/apps/writer/call":
            sent.append(body["tool"])
            return 200, {"ok": True, "result": {"id": "P1"} if body["tool"] == "proposal_open" else {"chapter": {"id": 7, "text": "x"}}}
        return 404, {}
    monkeypatch.setattr(family, "hub", hub)
    steps = [{"tool": "chapter_get", "arguments": {"id": 7}}, *[{"tool": "chapter_update", "arguments": {"id": 7, "text": "x"}}] * 3]
    await night(monkeypatch, app=steps, brief={**BRIEF, "title": "La casa", "requirements": ["Está la escena del desván"]})
    assert sent.count("chapter_update") == 1 and not shift.deliveries(OWNER)["pieces"]
    assert "no guardó el cambio como propuesta" in store.pieces(OWNER)[0]["reason"] and not family.takes_proposals("writer")


class Family:
    """A Hub with one document that can be turned into slides, by an app that can also delete them."""

    def __init__(self):
        self.jobs, self.called, self.revision, self.gone, self.states = 0, [], "d1", False, ["running", "done"]

    def __call__(self, method, path, body=None, timeout=0):
        deck = {"uri": "hoard://slides/deck/9", "app": "slides", "app_name": "Slides", "kind": "deck", "type": "deck", "title": "Contrato del agua"}
        paper = {"uri": "hoard://papers/document/4", "app": "papers", "app_name": "Papers", "kind": "document", "type": "document", "title": "Contrato del agua"}
        if path.startswith("/api/things/one"):
            return 200, {"thing": deck if "deck" in path else paper}
        if path.startswith("/api/materials/routes"):
            return 200, {"routes": [{"id": "r1", "to": "deck", "to_type": "deck", "to_label": {"es": "Presentación", "en": "Presentation"}, "app": "slides", "app_name": "Slides",
                                     "does": {"es": "Crea una presentación con el texto", "en": "Makes a presentation of the text"}}]}
        if path == "/api/materials/convert" and method == "POST":
            self.jobs += 1
            return 200, {"ok": True, "id": "mat-1", "state": "running"}
        if path.startswith("/api/materials/convert?id=mat-1"):
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return 200, {"ok": True, "id": "mat-1", "state": state, "result": {**{k: deck[k] for k in ("uri", "type", "title", "app", "kind")}, "revision": "d1"} if state == "done" else None}
        if path.startswith("/api/things/preview"):
            return (404, {"ok": False}) if self.gone else (200, {"ok": True, "title": "Contrato del agua", "revision": self.revision, "blocks": [{"as": "text", "text": "x"}]})
        if path == "/api/apps/slides/tools":
            return 200, {"tools": [{"name": "deck_delete", "inputSchema": {"properties": {"deck_id": {}, "confirm": {}, "reason": {}}, "required": ["deck_id", "reason"]}}]}
        if path == "/api/apps/slides/call":
            self.called.append(body)
            self.gone = True
            return 200, {"ok": True, "result": {"ok": True}}
        return 404, {}


@pytest.fixture
def around(monkeypatch):
    from src.night import convert
    made = Family()
    monkeypatch.setattr(family, "hub", made)
    monkeypatch.setattr(convert, "POLL_S", 0.0)
    return made


async def test_a_conversion_left_for_the_night_is_made_without_a_model_and_can_be_taken_out(monkeypatch, around):
    shift.queue(OWNER, {"uri": "hoard://papers/document/4", "instruction": "Convertir en: Presentación. Crea una presentación con el texto"})
    monkeypatch.setattr(brain_mod.Brain, "usable", lambda self: "no model")
    night_ = await shift.run(OWNER, "2026-12-22", time.time() + 600)
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert night_["state"] == "waiting_model" and piece["kind"] == "conversion" and piece["kind_label"]["en"] == "Presentation"
    assert piece["thing"]["uri"] == "hoard://slides/deck/9" and piece["summary"] == "Crea una presentación con el texto" and not store.marks(OWNER, state="queued")
    assert targets.decide(OWNER, piece["id"], "keep")["result"]["uri"] == "hoard://slides/deck/9" and not around.called
    targets.decide(OWNER, piece["id"], "undo")
    around.revision = "d2"
    with pytest.raises(targets.DecisionError, match="has changed"):
        targets.decide(OWNER, piece["id"], "discard")
    around.revision = "d1"
    assert targets.decide(OWNER, piece["id"], "discard")["result"]["kind"] == "removed"
    assert around.called[0]["arguments"]["deck_id"] == "9" and around.called[0]["arguments"]["confirm"] is True
    assert shift.deliveries(OWNER)["pieces"][0]["actions"] == []


async def test_the_queue_says_what_a_thing_is_turned_into_and_keeps_the_last_thing_asked(around):
    from src.agent_tools import night_shift_tools as tools
    paper = "hoard://papers/document/4"
    presentation = {"to": "deck", "label": {"es": "Presentación", "en": "Presentation"}}
    assert shift.queue(OWNER, {"uri": paper, "instruction": "Terminar el final"})["convert"] is None
    assert shift.queue(OWNER, {"uri": paper, "convert": "deck"})["convert"] == presentation
    waiting = shift.overview(OWNER)["queue"]
    assert len(waiting) == 1 and waiting[0]["convert"] == presentation
    listed = await tools.night_shift_queue('{"action": "list"}', {"owner": OWNER})
    assert "Contrato del agua -> Presentation" in listed["output"]
    assert shift.queue(OWNER, {"uri": paper, "instruction": "Terminar solo el final"})["convert"] is None
    said = shift.queue(OWNER, {"uri": paper, "instruction": "Convertir en: Presentación. Crea una presentación con el texto"})
    assert said["convert"]["label"]["es"] == "Presentación"


async def test_a_conversion_the_night_cut_goes_on_the_next_one_instead_of_starting_again(monkeypatch, around):
    around.states = ["running"]
    mark = shift.queue(OWNER, {"uri": "hoard://papers/document/4", "convert": {"to": "deck", "route": "r1"}})
    assert (await shift.run(OWNER, "2026-12-22", time.time() + 0.3))["state"] == "done"
    assert store.mark(OWNER, mark["id"])["state"] == "queued" and store.mark(OWNER, mark["id"])["job"] == "mat-1"
    around.states = ["done"]
    monkeypatch.setattr(brain_mod.Brain, "usable", lambda self: "no model")
    await shift.run(OWNER, "2026-12-23", time.time() + 600)
    assert around.jobs == 1 and shift.deliveries(OWNER)["pieces"][0]["kind"] == "conversion"
    with pytest.raises(ValueError, match="no way"):
        shift.queue(OWNER, {"uri": "hoard://papers/document/4", "convert": "audio"})


async def test_set_phrases_are_sent_back_twice_and_never_keep_the_piece(monkeypatch):
    import sys
    import types
    seen = []
    rules = types.ModuleType("src.hoard_link.fam_prose")

    def check(text, genre="general", lang=None):
        seen.append(genre)
        return {"verdict": "mixed", "findings": [{"grade": "fault", "quote": "En definitiva", "why": "cierre de molde", "hint": "quítalo"}, {"grade": "note", "quote": "x"}]}
    rules.check = check
    import src.hoard_link as kit
    monkeypatch.setitem(sys.modules, "src.hoard_link.fam_prose", rules)
    monkeypatch.setattr(kit, "fam_prose", rules, raising=False)
    add_document()
    model, _ = await night(monkeypatch, brief={**BRIEF, "title": "Informe del proyecto"}, changes=FILLED, reread=PASSED)
    piece = shift.deliveries(OWNER)["pieces"][0]
    assert seen == ["report"] * 3 and [c["ok"] for c in piece["checks"] if c["name"] == "prose"] == [None]
    assert "«En definitiva»: quítalo" in [text for part, text in model.asked if part == "changes"][1]
    assert checks.prose("x = 1", "python", "general") == [] and checks.genre_of("Carta al casero") == "mail" and checks.genre_of("La casa", kind="chapter") == "novel"


def test_a_new_piece_can_be_kept_by_its_sections():
    from src.night import make
    text = "# Guía\n\nPara quien llega.\n\n## Riego\n\n### Verano\n\nCada día.\n\n### Invierno\n\nCada semana.\n\n## Poda\n\nEn enero.\n"
    assert [name for name, _ in make._sections(text, "Guía")] == ["Guía", "Verano", "Invierno", "Poda"]
    assert make.only_sections(text, [3]) == "# Guía\n\n## Riego\n\n### Invierno\n\nCada semana.\n"
    assert make.only_sections(text, [1, 4]) == "# Guía\n\nPara quien llega.\n\n## Poda\n\nEn enero.\n"
    assert make.only_sections(text, [1, 2, 3, 4]) == text


def test_a_deck_goes_to_the_presentations_app_one_heading_a_slide():
    text = "# Huerto\n\nCon la asociación\n\n## Agua\n\n- Goteo\n- Lluvia\n\nNotas: contar lo de julio\ny lo de agosto\n\n## Cierre\n\n- Gracias\n"
    assert targets.as_slides(text) == ("# Huerto\n\nCon la asociación\n\n# Agua\n\n- Goteo\n- Lluvia\n\n<!-- Notas: contar lo de julio\ny lo de agosto -->\n\n"
                                       "# Cierre\n\n- Gracias\n")


# -- the suggestion of the day --------------------------------------------------------------

def _pair(monkeypatch, title="Seguimiento de clientes", event="Presentación de clientes", kind="audio", days=3, ident="e1"):
    now = time.time()
    monkeypatch.setattr(family, "things", lambda **k: [{"uri": "hoard://baird/recording/3", "type": kind, "title": title, "app_name": "Baird",
                                                       "updated": datetime.fromtimestamp(now - 86400, timezone.utc).isoformat()}])
    monkeypatch.setattr(sources, "calendar", lambda owner: [{"id": ident, "title": event, "due": now + days * 86400, "app": "kafka"}])


def test_a_recording_and_a_presentation_become_one_suggestion_and_ordering_it_queues_the_draft(monkeypatch):
    _pair(monkeypatch)
    offer = offers.today(OWNER, look=True)
    assert offer["type"] == "recording_to_deck" and "Grabaste «Seguimiento de clientes» ayer" in offer["text"]["es"]
    assert offers.today(OWNER, look=True)["id"] == offer["id"]            # one a day
    done = offers.order(OWNER, offer["id"])
    assert done["mark"]["brief"]["kind"] == "deck" and done["mark"]["when"] == "now" and done["mark"]["ref"]["uri"] == "hoard://baird/recording/3"
    assert offers.view(offers.today(OWNER))["state"] == "ordered"


def test_two_things_that_do_not_belong_together_are_not_offered(monkeypatch):
    _pair(monkeypatch, title="Receta de lentejas", event="Presentación de clientes", kind="document")
    assert offers.today(OWNER, look=True) is None


def test_a_type_dismissed_twice_is_not_offered_again(monkeypatch):
    for i in range(3):
        _pair(monkeypatch, title=f"Clientes parte {i}", event=f"Presentación de clientes {i}", ident=f"e{i}")
        found = offers.today(OWNER, now=time.time() + i * 86400, look=True)
        if i < 2:
            assert found["type"] == "recording_to_deck"
            offers.dismiss(OWNER, found["id"])
        else:
            assert found is None or found["type"] != "recording_to_deck"


# -- checks -----------------------------------------------------------------------------------

@pytest.mark.parametrize("text,language,ok", [
    ("a = 1\n", "python", True), ("def x(:\n", "python", False), ('{"a": 1}', "json", True), ("a,b\n1,2\n", "csv", True), ("a,b\n1\n", "csv", False),
    ("<p>x</p>", "html", True), ("<div><b>x</div>", "html", False), ("| a | b |\n|---|---|\n| 1 |\n", "markdown", False), ("```\nx\n", "markdown", False),
])
def test_a_piece_has_to_open_in_its_own_format(text, language, ok):
    assert checks.opens(text, language)["ok"] is ok


def test_figures_and_names_that_are_not_in_the_material_are_pointed_out():
    odd = checks.unsourced("En marzo gastamos 4.500 € con Lucía Pérez Mora, 3 veces.", "El gasto fue de 4500 € en marzo.")
    assert odd == ["Lucía Pérez Mora"]


# -- the routes and the tools ------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routes import night_shift_routes
    monkeypatch.setattr(night_shift_routes, "_owner", lambda request: OWNER)
    app = FastAPI()
    app.include_router(night_shift_routes.setup_night_shift_routes())
    return TestClient(app)


async def test_the_front_page_reads_and_decides_over_http(client, monkeypatch):
    doc = add_document()
    await night(monkeypatch)
    seen = client.get("/api/night-shift/deliveries").json()
    ident = seen["pieces"][0]["id"]
    page = client.get(seen["pieces"][0]["preview"]["url"])
    assert page.status_code == 200 and "sandbox" in page.headers["content-security-policy"] and "El riesgo principal" in page.text
    assert client.get(f"/api/night-shift/deliveries/{ident}").json()["piece"]["changes"][1]["before"].startswith("TODO")
    assert client.post(f"/api/night-shift/deliveries/{ident}/decide", json={"decision": "keep"}).json()["piece"]["state"] == "kept"
    assert document(doc)[1] == 2
    assert client.post(f"/api/night-shift/deliveries/{ident}/decide", json={"decision": "discard"}).status_code == 409
    assert client.post("/api/night-shift/deliveries/p_000000000000/decide", json={"decision": "keep"}).status_code == 404
    mark = client.post("/api/night-shift/queue", json={"title": "Guion", "uri": "hoard://writer/chapter/7"}).json()["mark"]
    assert [m["id"] for m in client.get("/api/night-shift/plan").json()["queue"]] == [mark["id"]]
    client.post(f"/api/night-shift/queue/{mark['id']}/remove")
    assert client.get("/api/night-shift/queue").json()["queue"] == []
    assert client.get("/api/night-shift/pick").json()["ok"] and client.get("/api/night-shift").json() == {"shifts": []}


async def test_the_tools_answer_in_the_chat(monkeypatch):
    from src.agent_tools import TOOL_HANDLERS
    chat = add_chat([("user", "Escribe el guion del huerto")], name="Huerto")
    said = await TOOL_HANDLERS["night_shift_queue"](json.dumps({"instruction": "Escribe el guion"}), {"owner": OWNER, "session_id": chat})
    assert said["mark"]["ref"] == {"session_id": chat} and "01:30" in said["output"]
    assert "Huerto" in (await TOOL_HANDLERS["night_shift_queue"]('{"action": "list"}', {"owner": OWNER}))["output"]
    assert "Tonight" in (await TOOL_HANDLERS["night_shift_pick"]("{}", {"owner": OWNER}))["output"]
    assert "01:30 to 07:30" in (await TOOL_HANDLERS["night_shift_plan"]("{}", {"owner": OWNER}))["output"]
    assert (await TOOL_HANDLERS["night_shift_decide"]('{"id": "p_000000000000", "decision": "keep"}', {"owner": OWNER}))["exit_code"] == 1
    assert re.search("no pieces", (await TOOL_HANDLERS["night_shift_deliveries"]("{}", {"owner": OWNER}))["output"])
