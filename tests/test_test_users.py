"""Test users: the catalogue, the reading of a visit, the fence and the change that comes out of it. No model."""
import json
import re
import shutil
import socket
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from src.test_users import apps, errands, mend, visitor

APP = '''
import http.server, json, os, sys, urllib.parse
STORE = os.path.join(os.environ["DEMO_DATA"], "notes.json")
PAGE = """<!doctype html><html lang=es><title>Notas</title><meta name=viewport content="width=device-width">
<nav><button id=a>Notas</button></nav><main><h1>Notas</h1><button id=n>Nota nueva</button><button id=dead>Compartir</button>
<dialog id=d><form method=dialog><label>Texto <input id=t></label><button id=s>%LABEL%</button></form></dialog><ul id=l></ul></main>
<script>const q=(i)=>document.getElementById(i);const draw=async()=>{const r=await(await fetch('/api/notes')).json();q('l').innerHTML=r.map(x=>'<li>'+x+'</li>').join('')};
q('n').onclick=()=>q('d').showModal();q('s').onclick=async()=>{await fetch('/api/notes',{method:'POST',body:q('t').value});draw()};draw()</script>""".replace("%LABEL%", open("label.txt").read().strip())
def read(): return json.load(open(STORE)) if os.path.exists(STORE) else []
class H(http.server.BaseHTTPRequestHandler):
    def out(self, body, kind="application/json"):
        body = body.encode(); self.send_response(200); self.send_header("Content-Type", kind + "; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_GET(self): self.out(PAGE, "text/html") if self.path == "/" else self.out(json.dumps(read() if self.path == "/api/notes" else {"ok": True}))
    def do_POST(self):
        text = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/api/agent/call": return self.out(json.dumps({"ok": True, "result": {"notes": [{"text": t} for t in read()]}}))
        json.dump(read() + [text], open(STORE, "w")); self.out("{}")
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["DEMO_PORT"])), H).serve_forever()
'''


@pytest.fixture
def checkout(tmp_path):
    folder = tmp_path / "demo"
    folder.mkdir()
    (folder / "server.py").write_text(APP, encoding="utf-8")
    (folder / "label.txt").write_text("Vale", encoding="utf-8")
    (folder / "texts.json").write_text(json.dumps({"save": "Vale", "share": "Compartir"}, indent=1), encoding="utf-8")
    (folder / "faustus-plugin.json").write_text(json.dumps({
        "id": "demo", "name": "Demo", "app": {"health": {"path": "/api/health"}, "launch_hint": {"executable": "{PYTHON}", "argv": ["server.py"]}},
        "x-family": {"isolated_instance": {"data_env": "DEMO_DATA", "port_env": "DEMO_PORT"}}}), encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "Start"]):
        subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)
    return apps.read_checkout(folder)


def _venv(tmp_path):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "env")], check=True, capture_output=True)
    site = next((tmp_path / "env").glob("lib/python*/site-packages"), None) or tmp_path / "env" / "Lib" / "site-packages"
    (site / "test-users.pth").write_text("")
    return next(path for path in (tmp_path / "env" / "bin" / "python", tmp_path / "env" / "Scripts" / "python.exe") if path.exists())


def test_every_shipped_errand_is_complete_and_its_dates_move():
    book = errands.catalogue()
    assert len(book) >= 12
    for app, row in book.items():
        for errand in row["errands"]:
            errands.validate({key: value for key, value in errand.items() if key != "origin"})
            assert errand["es"] and errand["en"], (app, errand["id"])
            assert "{" not in errands.text(errand, "es") + errands.text(errand, "en")
    assert errands.expand("{next:03-03} {day:+5}", today=date(2026, 12, 21)) == "2027-03-03 2026-12-26"
    assert errands.expand("{say:03-03}", today=date(2027, 1, 2)) == "3 de marzo"
    assert errands.expand("{say:03-03}", today=date(2026, 12, 21), lang="en") == "3 March 2027"


def test_an_answer_that_repeats_the_question_is_not_a_hit():
    class Fake:
        data = {"query": "taladro", "items": []}

        def call(self, tool, args):
            return self.data
    check = {"tool": "find", "args": {"text": "taladro"}, "has": ["taladro"]}
    assert not errands.done(check, instance=Fake())
    Fake.data = {"query": "taladro", "items": [{"name": "Taladro", "place": {"name": "Trastero"}}]}
    assert errands.done(check, instance=Fake())
    assert errands.done({**check, "has": ["taladro", "trastero"]}, instance=Fake())
    assert not errands.done({**check, "has": ["taladro", "cocina"]}, instance=Fake())


def test_edits_to_the_catalogue_can_be_taken_back(tmp_path):
    undo = errands.save("kafka", {"id": "itv", "es": "Otra cosa", "check": {"screen": "Hecho"}}, tmp_path)
    assert undo["before"] is None and errands.find("kafka", "itv", tmp_path)["es"] == "Otra cosa"
    errands.save("kafka", {"id": "itv", "off": True}, tmp_path)
    assert "itv" not in [row["id"] for row in errands.catalogue(tmp_path)["kafka"]["errands"]]
    errands.forget("kafka", "itv", tmp_path)
    assert errands.find("kafka", "itv", tmp_path)["es"].startswith("Apunta que la ITV")
    with pytest.raises(errands.ErrandError):
        errands.save("kafka", {"id": "x", "es": "Sin forma de comprobarlo"}, tmp_path)


def test_the_model_only_gets_what_shows_and_a_bad_step_is_asked_again():
    view = {"title": "Demo", "dialog": False, "more": False, "lines": [{"text": "Notas", "big": True}],
            "controls": [{"n": 1, "role": "button", "text": "", "icon": "plus"}, {"n": 2, "role": "button", "text": "Guardar", "off": True}]}
    diary = {"lang": "es", "errand": {"text": "Apunta algo"}, "steps": []}
    asked = []
    answers = ['{"action": "click", "target": 9}', '<think>mm</think>{"action": "click", "target": 1, "sure": 1, "unclear": "no"}']

    def ask(talk, picture):
        asked.append(talk)
        return answers[len(asked) - 1]
    step = visitor.ModelChooser(ask).choose(view, diary, None)
    assert (step["action"], step["target"], step["sure"], step["unclear"]) == ("click", 1, 1, [])
    assert "icono sin texto: plus" in asked[0][1]["content"] and "Guardar», apagado" in asked[0][1]["content"]
    assert "number from the list" in asked[1][-1]["content"]


def _step(n, **extra):
    return {"n": n, "url": "/", "action": "click", "label": "Guardar", "text": "", "effect": True, "sure": 3, "unclear": [], "expects": "", **extra}


def test_the_worst_stretch_is_the_one_that_hurt():
    steps = [_step(1, label="Abrir"), _step(2, label="Vale", effect=False, sure=1), _step(3, label="Vale", effect=False), _step(4, label="Lista"), _step(5, action="done", effect=None)]
    diary = {"state": "says_done", "done": True, "errand": {"clicks": 2}, "steps": steps}
    snag = visitor.worst(diary)
    assert (snag["first"], snag["last"]) == (2, 3) and "no pasa nada" in snag["text"]["es"]
    wrong = visitor.worst({**diary, "done": False, "steps": [_step(1), _step(2, action="done", effect=None)]})
    assert "wrong_belief" in wrong["why"] and wrong["points"] >= 5


def test_a_change_is_only_taken_when_the_second_visit_is_better(checkout, tmp_path, monkeypatch):
    monkeypatch.setattr(apps, "prepare", lambda *a, **k: None)
    diary = {"app_name": "Demo", "errand": {"text": "Apunta algo"}, "lang": "es", "state": "gave_up", "done": False,
             "steps": [_step(1, label="Vale", effect=False), _step(2, action="give_up", label="", effect=None)]}
    diary["errand"]["clicks"] = 3
    diary["measures"], diary["snag"] = visitor.measures(diary), visitor.worst(diary)
    answer = json.dumps({"possible": True, "why": "w", "summary_es": "s", "summary_en": "s",
                         "edits": [{"file": "texts.json", "find": '"save": "Vale"', "replace": '"save": "Guardar"'}]})
    good = {**diary, "done": True, "measures": {"wrong_belief": False}, "snag": None}
    for second, taken in ((good, True), (diary, False)):
        tried = []

        def again(copy):
            tried.append((copy.folder / "texts.json").read_text(encoding="utf-8"))
            return {"id": "v_1", "state": "done", "diary": second, "measures": {"steps": 3, "done": True}}
        if taken:
            made = mend.mend(lambda s, u: answer, again, checkout, diary, tmp_path / "work")
            assert re.search(r'^\+ "save": "Guardar"', made["patch"], re.M)
        else:
            with pytest.raises(mend.NoMend):
                mend.mend(lambda s, u: answer, again, checkout, diary, tmp_path / "work")
        assert '"Guardar"' in tried[0]
    assert '"Vale"' in (checkout.folder / "texts.json").read_text(encoding="utf-8")
    with pytest.raises(mend.NoMend):
        mend.propose(lambda s, u: json.dumps({"edits": [{"file": "/etc/passwd", "find": "a", "replace": "b"}]}), checkout, diary)


def test_an_instance_cannot_call_the_rest_of_the_family(checkout, tmp_path):
    """The app looks for a neighbour at a well-known port: the call must be refused, and nobody hears it."""
    with socket.socket() as neighbour:
        for port in range(21900, 21990):
            try:
                neighbour.bind(("127.0.0.1", port))
                break
            except OSError:
                continue
        neighbour.listen()
        neighbour.settimeout(0.3)
        probe = f"\nimport socket\ntry:\n    socket.create_connection(('127.0.0.1', {port}), 1); print('OUT')\nexcept ConnectionRefusedError: print('REFUSED')\n"
        server = checkout.folder / "server.py"
        server.write_text(probe + server.read_text(encoding="utf-8"), encoding="utf-8")
        instance = apps.start(checkout, tmp_path / "run", python=_venv(tmp_path))
        try:
            assert instance.request("GET", "/api/health")[0] == 200
            assert "REFUSED" in instance.log.read_text() and "OUT" not in instance.log.read_text()
            with pytest.raises(TimeoutError):
                neighbour.accept()
        finally:
            instance.stop()
        assert not instance.running()


def _browser():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _browser(), reason="needs Playwright with Chromium")
def test_a_visit_and_a_walk_over_a_real_page(checkout, tmp_path):
    from playwright.sync_api import sync_playwright

    from src.test_users import film, signals
    instance = apps.start(checkout, tmp_path / "run", python=_venv(tmp_path))
    errand = {"id": "leche", "app": "demo", "es": "Apunta comprar «leche»", "en": "", "clicks": 3, "check": {"tool": "notes", "args": {}, "has": ["leche"]}}
    try:
        folder = tmp_path / "visit"
        folder.mkdir()
        with sync_playwright() as playwright:
            browser = signals.launch(playwright)

            def ask(talk, picture):
                seen = talk[1]["content"].split("se puede tocar")[-1]
                number = {name: found[1] for name in ("Nota nueva", "Texto", "Vale") if (found := re.search(rf"^(\d+)\. .*«{name}»", seen, re.M))}
                if "Texto" in number and "vacío" in seen:
                    return json.dumps({"action": "type", "target": number["Texto"], "text": "leche", "sure": 3, "happened": "yes"})
                if "Vale" in number:
                    return json.dumps({"action": "click", "target": number["Vale"], "sure": 1, "happened": "yes", "unclear": ["Vale"]})
                return json.dumps({"action": "done", "sure": 3} if "leche" in talk[1]["content"].split("Lo que ves")[1] else {"action": "click", "target": number["Nota nueva"], "sure": 3})
            diary = visitor.Visit(browser, instance, errand, visitor.ModelChooser(ask, "scripted"), folder).run()
            browser.close()
        assert diary["done"] and diary["achieved_at"] == 3 and diary["state"] == "says_done", diary.get("error")
        assert diary["measures"]["unclear"] == ["Vale"]
        found = signals.audit(instance.url, seconds=60)
        assert not found["error"]
        dead = [row for row in found["findings"] if row["kind"] == "dead"]
        assert len(dead) == 1 and "Compartir" in dead[0]["what"] and "press «Compartir»" in dead[0]["how_en"]
    finally:
        instance.stop()
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        made = film.make(diary, folder, folder / "film.mp4", ffmpeg)
        assert made["seconds"] < 40 and (folder / "film.mp4").stat().st_size > 5000
    if film.recorder():                                       # a machine without ffmpeg still gets its video
        made = film.make(diary, folder, folder / "film.mp4")
        assert made["video"] == "film.webm" and (folder / "film.webm").stat().st_size > 5000
