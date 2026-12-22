"""How the person writes their email, from what they have sent (src/mail_voice.py), and drafts corrected before they are seen."""
import asyncio
from email.message import EmailMessage

from src import mail_voice as mv
from src import prose_check as pc

NAMES = ["Ana", "Pedro", "Lola", "Ramón", "Nuria", "Iker"]
THINGS = ["el presupuesto", "las fotos", "la factura", "el plano", "las llaves", "el contrato"]


def _body(n):
    return (f"Hola, {NAMES[n % 6]}:\n\nTe paso {THINGS[n % 6]} de la semana {n}. Falta una firma, la pido mañana. "
            f"Si te viene mal, lo dejamos para el jueves {n % 28 + 1} y ya está. Míralo con calma.\n\nUn abrazo,\nMarta")


def _raw(n, body=None, **headers):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = f"Asunto {n}", "yo@example.com", "tu@example.com"
    for name, value in headers.items():
        msg[name.replace("_", "-")] = value
    msg.set_content(body or _body(n))
    msg.add_attachment(b"x" * 200, maintype="application", subtype="pdf", filename="plano.pdf")
    return msg.as_bytes()


class Imap:
    """A Sent folder; it only answers what a read-only client may ask."""

    def __init__(self, raws):
        self.raws, self.asked = raws, []

    def search(self, _charset, what):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.raws)))]

    def fetch(self, ids, what):
        self.asked.append((ids, what))
        assert "PEEK" in what
        return "OK", [part for i in ids.split(b",") for part in ((i + b" (BODY[]<0> {9}", self.raws[int(i) - 1]), b")")]


def test_only_their_own_words_are_read():
    whole = _body(1) + "\n\nEl lun, 21 dic 2026 a las 9:12, Ana <ana@example.com> escribió:\n> Es importante destacar que esto lo escribió otra persona\n"
    assert mv.own_words(whole).endswith("Marta") and "otra persona" not in mv.own_words(whole)
    assert mv.own_words("Vale, a las diez.\n\n-- \nMarta\nTel. 600") == "Vale, a las diez."
    assert mv.own_words("Listo.\nEnviado desde mi teléfono") == "Listo."
    assert mv.own_words("Va.\nEste mensaje es confidencial y no debe reenviarse") == "Va."
    assert mv.text_of(_raw(1, Auto_Submitted="auto-replied")) == "" and mv.text_of(_raw(1)).startswith("Hola, Pedro")
    assert mv.text_of(_raw(1)[:900]).startswith("Hola, Pedro")                    # only its beginning was fetched


def test_a_voice_comes_out_of_the_sent_folder_without_a_line_of_anybodys():
    imap = Imap([_raw(n) for n in range(60)] + [_raw(99, "Hello John, please find the report attached. Let me know what you think about it.")])
    texts = mv.sent_texts(imap)
    assert len(texts) == 61 and len(imap.asked) == 3
    learnt = mv.learn(texts, "Correo")
    assert learnt["profile"]["genre"] == "mail" and learnt["profile"]["lang"] == "es" and learnt["messages"] == 60
    assert not learnt["profile"].get("examples") and "<<<" not in learnt["style"] and "palabras de media" in learnt["style"]
    assert mv.learn(["Vale."], "Correo") is None and mv.learn([], "Correo") is None
    assert mv.style_text(learnt["style"], "Write emails in this style: seco.").startswith("Write emails in this style: seco.\n\n")


def test_the_voice_goes_to_the_hub_and_its_absence_is_not_a_failure(monkeypatch):
    from src import family_memory
    calls = []
    monkeypatch.setattr(family_memory, "hub_call", lambda *a, **k: calls.append(a) or (200, {"ok": True}))
    assert mv.share({"name": "Correo"}, "Yo@Example.com") and calls[0][:2] == ("POST", "/api/prose/voices") and calls[0][2]["id"] == "correo-yo-example-com"

    def off(*a, **k):
        raise OSError("no Hub")
    monkeypatch.setattr(family_memory, "hub_call", off)
    assert mv.share({"name": "Correo"}, None) is False


def test_a_draft_is_corrected_twice_at_most_and_the_better_one_stays():
    cold = ("Espero que este correo te encuentre bien. Es importante destacar que la reunión del jueves 24 a las 10:30 es fundamental para el éxito del proyecto. "
            "La reunión no es solo una reunión, sino una oportunidad única. Llevaré los 3 presupuestos y la lista de materiales que pediste la semana pasada. No dudes en contactarme.")
    plain = "La reunión es el jueves 24 a las 10:30. Llevo los 3 presupuestos y la lista de materiales que pediste la semana pasada. Si te viene mal, dímelo hoy y la paso al lunes, que tengo la mañana libre y la sala también."
    asked = []

    def model(*answers):
        answers = list(answers)

        async def again(advice):
            asked.append(advice)
            return answers.pop(0)
        return again
    run = lambda *answers: asyncio.run(pc.correct(cold, "mail", model(*answers)))  # noqa: E731
    assert run(plain) == plain and "te encuentre bien" in asked[0]
    assert run(plain.replace("10:30", "11")) == cold                                 # a figure is gone
    assert run("Vale, el 24 a las 10:30 con los 3.") == cold                         # half the message is gone
    asked.clear()
    assert run(cold, plain) == cold and len(asked) == 1                              # no better: nobody insists
    assert asyncio.run(pc.correct(plain, "mail", model())) == plain


def _endpoint(router, path):
    return next(r.endpoint for r in router.routes if r.path.endswith(path) and "POST" in r.methods)


def test_the_button_of_the_mail_settings_writes_the_style_down(monkeypatch):
    """The route itself, with a Sent folder and a model that are not real; also without any model."""
    from contextlib import contextmanager

    from routes import email_routes as er
    saved, shared, imap = {}, [], Imap([_raw(n) for n in range(60)])
    imap.select = lambda *a, **k: ("OK", [b"60"])

    @contextmanager
    def box(account_id=None, owner=""):
        yield imap
    monkeypatch.setattr(er, "_imap", box)
    monkeypatch.setattr(er, "_detect_sent_folder", lambda conn: "Sent")
    monkeypatch.setattr(er, "_load_settings", lambda: saved)
    monkeypatch.setattr(er, "_save_settings", lambda settings: saved.update(settings))
    monkeypatch.setattr(mv, "share", lambda profile, account_id: shared.append(profile) or True)

    async def tone(url, model, messages, **more):
        assert "Es importante" not in messages[1]["content"] and "Te paso" in messages[1]["content"]
        return "Write emails in this style: directo y cordial."
    monkeypatch.setattr(er, "llm_call_async", tone)
    learn = _endpoint(er.setup_email_routes(), "/extract-style")
    ask = lambda: asyncio.run(learn(er.ExtractStyleRequest(), account_id=None, owner="ana"))  # noqa: E731
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint", lambda *a, **k: ("http://x", "m", {}))
    got = ask()
    assert got["success"] and got["shared"] and got["messages"] == 60 and got["style"].startswith("Write emails in this style") and "palabras de media" in got["style"]
    assert saved["email_writing_style"] == got["style"] and shared[0]["genre"] == "mail" and not shared[0].get("examples")
    monkeypatch.setattr("src.endpoint_resolver.resolve_endpoint", lambda *a, **k: (None, None, None))
    got = ask()
    assert got["success"] and "palabras de media" in got["style"] and "Write emails" not in got["style"]
