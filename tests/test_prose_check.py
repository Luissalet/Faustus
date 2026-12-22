"""What Faustus writes for the person goes over the prose rules before it counts as delivered (src/prose_check.py)."""
import json

import pytest

from src import prose_check as pc

COLD = ("Es importante destacar que, en un mundo cada vez más conectado, la gestión del tiempo no es solo una habilidad, sino un pilar fundamental. "
        "Espero que este correo te encuentre bien. La reunión es el jueves a las diez en la oficina de Ramón, con los tres presupuestos y la lista de materiales que pediste la semana pasada.")
PLAIN = ("La reunión es el jueves a las diez en la oficina de Ramón. Llevo los tres presupuestos en papel y la lista de materiales que pediste la semana pasada. "
         "Falta el precio de la madera: el almacén lo da el miércoles por la tarde. Si te viene mal el jueves, dímelo hoy y lo paso al lunes.")


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    pc.reset()
    monkeypatch.setattr(pc, "voice", lambda genre, about="": "")
    monkeypatch.setattr(pc, "_previous", lambda doc_id, version: "")


def _doc(text, version=1, **more):
    return {"action": "create", "doc_id": "d1", "title": "Reunión", "language": "markdown", "content": text, "version": version, **more}


def test_a_plain_text_goes_through_untouched():
    result = _doc(PLAIN)
    pc.stamp("create_document", PLAIN, result, "s")
    assert "prose_check" not in result
    assert pc.hold("send_email", json.dumps({"to": "a@b.es", "subject": "Reunión", "body": PLAIN}), "s") is None


def test_a_document_comes_back_with_what_to_correct_twice_at_most():
    for attempt in (1, 2):
        result = _doc(COLD + " x" * attempt, attempt)
        pc.stamp("create_document" if attempt == 1 else "update_document", "", result, "s")
        said = result["prose_check"]
        assert said["attempt"] == attempt and said["of"] == 2 and any("te encuentre bien" in place for place in said["reads_as_machine"])
        assert result["content"].startswith("Es importante")                     # the text is there, whole
    third = _doc(COLD + " y otra vez", 3)
    pc.stamp("update_document", "", third, "s")
    assert "prose_check" not in third


def test_only_what_faustus_wrote_is_judged(monkeypatch):
    monkeypatch.setattr(pc, "_previous", lambda doc_id, version: COLD)
    result = _doc(COLD + "\n\n" + PLAIN, 2)
    pc.stamp("update_document", "", result, "s")
    assert "prose_check" not in result
    edit = _doc(COLD, 3)
    pc.stamp("edit_document", f"<<<FIND>>>x<<<REPLACE>>>{PLAIN}<<<END>>>", edit, "s")
    assert "prose_check" not in edit


def test_code_and_failures_are_left_alone():
    for result in (_doc(COLD, language="python"), {"error": "No session"}, None):
        pc.stamp("create_document", "", result, "s")
        assert not result or "prose_check" not in result


def test_an_email_waits_until_it_is_corrected_and_the_persons_own_words_go():
    call = lambda body: json.dumps({"to": "a@b.es", "subject": "Reunión", "body": body})  # noqa: E731
    first = pc.hold("send_email", call(COLD), "s")
    assert first["sent"] is False and first["exit_code"] == 1 and first["prose_check"]["reads_as_machine"]
    assert pc.hold("send_email", call(COLD), "s") is None                        # the same words again: they are meant
    assert pc.hold("send_email", call(PLAIN), "s") is None
    pc.reset()
    held = [pc.hold("reply_to_email", json.dumps({"uid": "7", "body": COLD + " x" * i}), "s") is not None for i in range(4)]
    assert held == [True, True, False, False]
    assert pc.hold("read_email", call(COLD), "s") is None


def test_the_first_round_brings_how_the_person_writes(monkeypatch):
    monkeypatch.setattr(pc, "voice", lambda genre, about="": "Frases de 9 palabras." if genre == "mail" else "")
    body = lambda extra: json.dumps({"to": "a@b.es", "subject": "Reunión", "body": COLD + extra})  # noqa: E731
    assert pc.hold("send_email", body(""), "s")["prose_check"]["how_the_person_writes"] == "Frases de 9 palabras."
    assert "how_the_person_writes" not in pc.hold("send_email", body(" x"), "s")["prose_check"]


def test_the_executor_asks_before_an_email_leaves_and_after_a_document_is_written():
    import inspect
    from src import tool_execution as te
    source = inspect.getsource(te._execute_tool_block_core)
    assert source.index("hold as _hold_prose") < source.index("capture_pdf_call") < source.index("stamp as _stamp_prose")
    assert "if exact_approval is None:\n        from src.prose_check" in source
