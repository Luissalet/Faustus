"""Mini apps (src/miniapps): what they keep, their versions, the kit each one stays on, the maker with a model that answers
from a script, the routes and the tools. What needs a browser is in test_miniapps_kit.py."""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src import constants as constants_mod
from src import panels, tool_index, tool_schemas
from src.agent_tools import TOOL_HANDLERS, TOOL_TAGS
from src.miniapps import data, health, host, house, jobs, kits, maker, probe, reminders, shell, store, tell, things, words

CODE = """function Lavadoras() {
  const cargas = useList('cargas', { order: 'newest' });
  return html`<App title="Lavadoras"><Button onClick=${() => cargas.add({ tipo: 'Blanca' })}>Blanca</Button></App>`;
}
run(Lavadoras);"""
TOUCHED = []            # what would have been told to the Hub
REAL_TOUCHED = things.touched
TOOLS = ["miniapp_make", "miniapp_change", "miniapp_list", "miniapp_data", "miniapp_keep"]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(constants_mod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(house, "_hub", lambda *a, **k: (None, None))
    monkeypatch.setattr(things, "touched", lambda app_id, what="changed": TOUCHED.append((app_id, what)))
    house._cache.clear()
    jobs._jobs.clear()
    TOUCHED.clear()
    yield


def app(name="Lavadoras", code=CODE, **kw):
    return store.create(name, code, request=kw.pop("request", "Hazme un contador de lavadoras"), **kw)


def put(app_id, name, *rows, who="person"):
    return data.write(app_id, [{"l": name, "k": r["id"], "t": "put", "v": r} for r in rows], who=who)


# -- what it keeps ----------------------------------------------------------------------------------------------------------
def test_two_devices_change_the_same_item_and_neither_loses_its_part():
    a = app()["id"]
    seen = put(a, "cargas", {"id": "1", "tipo": "Blanca"}, {"id": "2", "tipo": "Color"})
    data.write(a, [{"l": "cargas", "k": "1", "t": "set", "v": {"grados": 40}}])                     # the phone
    data.write(a, [{"l": "cargas", "k": "1", "t": "set", "v": {"nota": "sábanas"}}, {"l": "cargas", "k": "2", "t": "del"}])      # the PC, which had not seen it
    got = data.read(a, seen)
    assert got["lists"]["cargas"] == [{"id": "1", "tipo": "Blanca", "grados": 40, "nota": "sábanas"}] and got["gone"] == {"cargas": ["2"]}
    data.write(a, [{"l": "cargas", "k": "2", "t": "set", "v": {"tipo": "Negra"}}])                   # changing what another device removed does not bring back half of it
    assert [i["id"] for i in data.read(a)["lists"]["cargas"]] == ["1"]
    assert data.read(a, data.read(a)["seq"])["changed"] is False


def test_the_data_can_be_read_and_put_back_as_it_was():
    a = app()["id"]
    put(a, "cargas", {"id": "1", "tipo": "Blanca"})
    data.write(a, [{"k": "meta", "t": "put", "v": 3}])
    then = time.time()
    time.sleep(0.02)
    data.write(a, [{"l": "cargas", "k": "1", "t": "del"}, {"k": "meta", "t": "put", "v": 9}, {"l": "otras", "k": "x", "t": "put", "v": {"n": 1}}], who="agent")
    was = data.at(a, then)
    assert was["lists"] == {"cargas": [{"id": "1", "tipo": "Blanca"}]} and was["values"] == {"meta": 3}
    data.put_back(a, was)
    now = data.read(a)
    assert now["lists"] == {"cargas": [{"id": "1", "tipo": "Blanca"}]} and now["values"] == {"meta": 3}
    assert {h["who"] for h in data.history(a)} == {"person", "agent"}


def test_bad_operations_change_nothing():
    a = app()["id"]
    for ops in ([{"l": "x", "k": "", "t": "put", "v": {}}], [{"l": "x", "k": "1", "t": "put", "v": 3}], [{"l": "x", "k": "1", "t": "drop"}], "no"):
        with pytest.raises(panels.PanelError):
            data.write(a, [{"l": "x", "k": "bien", "t": "put", "v": {"n": 1}}, *ops] if isinstance(ops, list) else ops)
    assert data.read(a)["lists"] == {}


# -- the page -------------------------------------------------------------------------------------------------------------------
def test_the_code_comes_back_out_of_the_page_as_it_went_in():
    odd = CODE.replace("Blanca</Button>", "Blanca </script> y ${'`'} </Button>")
    page = shell.compose("Uno & <dos>", odd, ".x{color:red}")
    assert shell.parts(page) == {"code": odd, "css": ".x{color:red}", "title": "Uno & <dos>", "lang": "es"}
    assert shell.is_app(page) and not shell.is_app("<html></html>") and page.count("</script>") == 3
    assert shell.with_run("const A = 1;\nfunction Cosa() { return 1; }").endswith("run(Cosa);") and shell.with_run(CODE) == CODE


def test_every_loop_gets_its_brake_and_nothing_else_changes():
    code = "for (const x of xs) { a(x) }\nwhile (b(1, (2))) {\n  const t = html`<p>while (x) { ${xs.map(y => { do { y-- } while (y); return y / 2 / 1 })} for (;;) { </p>`;\n}\n// for (;;) {\nconst r = /for (a) {/, s = 'while (1) {';"
    out = shell.guard_loops(code)
    assert re.sub(r"kit\.loop\(\d+\);", "", out) == code
    assert re.findall(r"kit\.loop\((\d+)\)", out) == ["1", "2", "3"]


def test_an_app_saved_to_a_file_needs_nobody_and_can_be_brought_back(tmp_path):
    a = app(icon="shirt", size=[500, 800])["id"]
    picture = store.add_file(a, "data:image/png;base64,iVBORw0KGgo=")
    put(a, "cargas", {"id": "1", "tipo": "Blanca </script>", "foto": picture})
    text = store.single_file(a)
    assert not re.search(r"(?:src|href)=\"(?:https?:)?/", text) and "/api/miniapps/kit/" not in text.split("<script id=\"miniapp-data\">")[0]
    store.remove(a)
    back = store.bring(text)
    assert back["state"] == "saved" and back["name"] == "Lavadoras" and back["icon"] == "shirt" and back["size"] == [500, 800]
    assert store.get(back["id"])["code"] == CODE
    row = data.read(back["id"])["lists"]["cargas"][0]
    assert row["tipo"] == "Blanca </script>" and (store.files_dir(back["id"]) / row["foto"]).read_bytes() == b"\x89PNG\r\n\x1a\n"
    with pytest.raises(panels.PanelError):
        store.bring("<html>otra cosa</html>")


# -- versions, drafts, the bin ---------------------------------------------------------------------------------------------------
def test_a_change_is_a_version_with_its_words_and_going_back_can_take_the_data_too():
    a = app()["id"]
    put(a, "cargas", {"id": "1", "tipo": "Blanca"})
    time.sleep(0.02)
    store.change(a, code=CODE.replace("Blanca</", "Una</"), note="cambia el botón")
    put(a, "cargas", {"id": "2", "tipo": "Color"})
    rows = store.versions(a)
    assert [(r["version"], r["note"], r["current"]) for r in rows] == [(2, "cambia el botón", True), (1, "Hazme un contador de lavadoras", False)]
    only = store.restore(a, 1)
    assert only["version"] == 3 and store.get(a)["code"] == CODE and len(data.read(a)["lists"]["cargas"]) == 2
    store.restore(a, 1, with_data=True)
    assert [i["id"] for i in data.read(a)["lists"]["cargas"]] == ["1"]
    assert store.versions(a)[0]["from"] == 1


def test_a_draft_is_in_no_list_until_it_is_kept_and_what_is_removed_comes_back():
    a = app()["id"]
    assert store.list_apps(drafts=False) == [] and [x["id"] for x in store.list_apps()] == [a]
    assert store.keep(a)["state"] == "saved" and [x["id"] for x in store.list_apps(drafts=False)] == [a]
    put(a, "cargas", {"id": "1"})
    store.remove(a)
    assert store.list_apps() == []
    assert store.bring_back(a)["state"] == "saved" and len(data.read(a)["lists"]["cargas"]) == 1


def test_an_app_can_be_called_like_one_of_our_addresses():
    assert app(name="Kit")["id"] == "kit-1" and app(name="Jobs")["id"] == "jobs-1" and app(name="Lavadoras")["id"] == "lavadoras" and app(name="Lavadoras")["id"] == "lavadoras-2"


# -- the kit --------------------------------------------------------------------------------------------------------------------------
def test_an_app_stays_on_the_kit_it_was_tested_with_until_it_passes_with_the_next(monkeypatch):
    a = app(state="saved")["id"]
    store.change(a, code=CODE.replace("Blanca</", "Una</"), note="otra")
    first = kits.current()
    assert store.meta(a)["app"]["build"] == first and f"/kit/{first}/kit.js" in store.served(a)
    old_js = kits.body(first, "kit.js")[0]
    now, js, css = kits._read()
    monkeypatch.setattr(kits, "_read", lambda: ("0123456789ab", js + b"\n/* next */", css))
    assert kits.current() == "0123456789ab" and kits.body(first, "kit.js")[0] == old_js and f"/kit/{first}/kit.js" in store.served(a)

    async def fails(app_id, *, build=None):
        return {"ok": build == first, "tested": True, "problems": [] if build == first else ["algo"]}
    monkeypatch.setattr(maker, "check", fails)
    out = asyncio.run(health.look(a))
    assert out["ok"] and out["stays"] and store.meta(a)["app"]["build"] == first

    async def passes(app_id, *, build=None):
        return {"ok": True, "tested": True, "problems": []}
    monkeypatch.setattr(maker, "check", passes)
    assert health.due()
    asyncio.run(health.round_())
    assert store.meta(a)["app"]["build"] == "0123456789ab" and b"next" in kits.body("0123456789ab", "kit.js")[0] and not health.due()
    store.restore(a, 1)
    assert store.meta(a)["app"]["build"] == first       # an old version runs with the kit of its day


def test_an_app_that_no_longer_works_is_marked(monkeypatch):
    a = app(state="saved")["id"]

    async def broken(app_id, *, build=None):
        return {"ok": False, "tested": True, "problems": ["Dentro de un año: falla"]}
    monkeypatch.setattr(maker, "check", broken)
    asyncio.run(health.round_(force=True))
    assert store.get(a)["health"]["ok"] is False and health.state()["failing"] == [a]


# -- the maker --------------------------------------------------------------------------------------------------------------------------
class Script:
    """A model that says what it is told to, in order."""

    def __init__(self, *answers):
        self.answers, self.seen = list(answers), []

    async def __call__(self, messages):
        self.seen.append(messages)
        return self.answers.pop(0), "guion"


ANSWER = f"NAME: Lavadoras\nICON: washing-machine\nABOUT: Cuenta lavadoras\nSIZE: 480x720\n```js\n{CODE}\n```"


@pytest.fixture
def tests_say(monkeypatch):
    """What the test finds each time, in order; the last one repeats."""
    found = []

    def run(page, boot, **kw):
        run.boots.append((page, boot))
        return {}
    run.boots = []
    monkeypatch.setattr(probe, "run", run)
    monkeypatch.setattr(probe, "report", lambda raw, **kw: {"ok": True, "tested": True, "problems": [], "controls": ["Blanca"], "uses": [], **(found.pop(0) if len(found) > 1 else found[0] if found else {})})
    return found, run


def test_reading_an_answer_whatever_comes_around_it():
    got = maker.parse("Claro:\n**NAME:** Mis Lavadoras\nICON: `shirt`\nSIZE: 1000 x 700\n```jsx\nimport { h } from 'preact';\nconst { html, useList } = kit;\n" + CODE + "\n```\nEspero que te guste")
    assert (got["name"], got["icon"], got["size"], got["code"]) == ("Mis Lavadoras", "shirt", [1000, 700], CODE)
    assert maker.parse("NEEDS: cookhoard")["needs"] == "cookhoard" and maker.parse("No puedo")["code"] is None
    assert maker.parse("```js\nrun(A)")["code"] == "run(A)"          # cut before the closing fence


def test_edits_find_their_place_or_say_so():
    code = "function A() {\n    const x = 1;\n    return x;\n}"
    new, lost = maker.apply_edits(code, [("const x = 1;\nreturn x;", "const x = 2;\nreturn x + 1;"), ("no está", "nada")])
    assert new == "function A() {\n    const x = 2;\n    return x + 1;\n}" and lost == ["no está"]
    assert maker.apply_edits("a\na", [("a", "b")])[1] == ["a"]        # two places: neither


def test_what_fails_goes_back_to_the_writer_with_the_code_as_it_stands(tests_say):
    found, run = tests_say
    found += [{"ok": False, "problems": ["Al pulsar «Blanca»: cargas.ad is not a function (línea 3)"]}, {}]
    model = Script(ANSWER.replace("cargas.add", "cargas.ad"), "<<<<<<< SEARCH\ncargas.ad({ tipo: 'Blanca' })\n=======\ncargas.add({ tipo: 'Blanca' })\n>>>>>>> REPLACE")
    steps = []

    async def progress(p):
        steps.append(p["step"])
    out = asyncio.run(maker.make("Hazme un contador de lavadoras", ask=model, progress=progress))
    assert out["state"] == "draft" and out["calls"] == 2 and out["test"]["ok"] and store.get(out["id"])["code"] == CODE
    assert steps == ["write", "test", "fix", "test", "done"]
    asked = model.seen[1][-1]["content"]
    assert "cargas.ad is not a function" in asked and "   3 " in asked and "cargas.ad(" in model.seen[1][-2]["content"]


def test_the_best_try_is_kept_and_one_that_does_not_paint_is_not(tests_say):
    found, _ = tests_say
    found += [{"ok": False, "problems": ["el botón «X» no hace nada"]}, {"ok": False, "problems": ["no llega a pintarse"]}]
    worse = "```js\n" + CODE.replace("Blanca</", "Peor</") + "\n```"
    out = asyncio.run(maker.make("Hazme un contador", ask=Script(ANSWER, worse, worse, worse)))
    assert out["test"]["problems"] == ["el botón «X» no hace nada"] and store.get(out["id"])["code"] == CODE
    found[:] = [{"ok": False, "problems": ["no llega a pintarse"]}]
    with pytest.raises(maker.MakerError, match="No ha salido"):
        asyncio.run(maker.make("Hazme otra", ask=Script(ANSWER, ANSWER, ANSWER, ANSWER)))
    assert len(store.list_apps()) == 1
    with pytest.raises(maker.MakerError, match="no ha escrito"):
        asyncio.run(maker.make("Hazme otra", ask=Script("No sé", "Tampoco")))


def test_a_change_is_tried_on_the_real_data_and_may_not_lose_a_list_or_a_button(tests_say):
    found, run = tests_say
    a = app(state="saved")["id"]
    store.set_app(a, test={"ok": True, "controls": ["Blanca", "Exportar"]})
    put(a, "cargas", {"id": "1", "tipo": "Blanca"})
    found += [{"controls": ["Blanca"]}, {"controls": ["Blanca", "Exportar", "Deshacer"]}]
    renamed = "```js\n" + CODE.replace("'cargas'", "'lavados'") + "\n```"
    good = "```js\n" + CODE.replace("</App>", "<UndoButton /></App>") + "\n```"
    model = Script(renamed, good)
    out = asyncio.run(maker.change(a, "ponle un botón para deshacer", ask=model))
    assert out["version"] == 2 and out["before"] == 1 and "<UndoButton" in store.get(a)["code"]
    back = model.seen[1][-1]["content"]
    assert "ya no usa la lista «cargas»" in back and "«Exportar»" in back
    assert run.boots[0][1]["data"]["lists"]["cargas"] == [{"id": "1", "tipo": "Blanca"}]
    assert "`cargas`: 1 items" in model.seen[0][1]["content"] and data.read(a)["lists"]["cargas"][0]["tipo"] == "Blanca"


def test_a_change_that_breaks_the_app_leaves_it_as_it_was(tests_say):
    found, _ = tests_say
    a = app(state="saved")["id"]
    found[:] = [{"ok": False, "problems": ["no llega a pintarse"]}]
    bad = "```js\n" + CODE.replace("Blanca</", "Mal</") + "\n```"
    with pytest.raises(maker.MakerError, match="se queda como estaba"):
        asyncio.run(maker.change(a, "algo", ask=Script(bad, bad, bad, bad)))
    assert store.get(a)["version"] == 1 and store.get(a)["code"] == CODE


def test_without_a_browser_the_app_is_delivered_untested(monkeypatch):
    def nothing(*a, **k):
        raise RuntimeError("no browser: not installed")
    monkeypatch.setattr(probe, "run", nothing)
    out = asyncio.run(maker.make("Hazme un contador de lavadoras", ask=Script(ANSWER)))
    assert out["test"]["tested"] is False and out["test"]["why"].startswith("no browser")


def test_what_is_seen_without_running_it():
    assert len(maker.lint("if (confirm('x')) localStorage.a = 1; html`<img src=\"https://a.b/c.png\">`; const c = '#ff0000'")) == 4
    assert maker.lint(CODE + " // confirm('x')") == []


# -- the other apps -------------------------------------------------------------------------------------------------------------------------
class Hub:
    def __init__(self):
        self.asked = []

    def __call__(self, method, path, body=None, timeout=0):
        self.asked.append((method, path, body))
        if path.startswith("/api/materials/convert"):
            return 200, {"ok": True, "id": "m1", "state": "done", "result": {"uri": "hoard://cicero/deck/1", "title": "Cenas", "open": "http://x/"}}
        if path.startswith("/api/materials"):
            return 200, {"ok": True, "apps": [
                {"app": "cookhoard", "name": "CookHoard", "things": [{"kind": "recipe", "type": "recipe", "label": {"es": "Receta", "en": "Recipe"}, "formats": ["recipe/json", "text/markdown"]}], "accepts": [{"tool": "recipe_save", "types": ["recipe"], "does": {"es": "Guarda la receta"}}]},
                {"app": "writer", "name": "Writer", "things": [{"kind": "chapter", "type": "text", "label": {"es": "Capítulo", "en": "Chapter"}, "formats": ["text/markdown"]}], "accepts": []}]}
        if path.startswith("/api/things/one"):
            return 200, {"ok": True, "thing": {"uri": "hoard://cookhoard/recipe/1", "title": "Lentejas", "formats": ["recipe/json"]}}
        if path.startswith("/api/things/material"):
            return 200, {"ok": True, "type": "recipe/json", "json": {"title": "Lentejas", "servings": 4}} if "recipe%2Fjson" in path else {"ok": True, "type": "table/csv", "text": "a;b\n1;x\n2,5;007\n"}
        if path.startswith("/api/things"):
            return 200, {"ok": True, "things": [{"uri": "hoard://cookhoard/recipe/1", "app": "cookhoard", "kind": "recipe", "type": "recipe", "title": "Lentejas", "formats": ["recipe/json"]}]}
        if path == "/api/apps/cookhoard/tools":
            return 200, {"tools": [{"name": "recipe_save", "description": "Save", "inputSchema": {"properties": {"title": {"type": "string"}}, "required": ["title"]}}, {"name": "recipe_list", "annotations": {"readOnlyHint": True}, "inputSchema": {}}]}
        return 404, {"ok": False, "error": "no"}


def test_a_request_brings_the_apps_it_talks_about_with_a_real_sample(monkeypatch, tests_say):
    hub = Hub()
    monkeypatch.setattr(house, "_hub", hub)
    text, apps = house.context_for("una ruleta con mis recetas")
    assert apps == ["cookhoard"] and "servings" in text and "callApp('cookhoard', 'recipe_save', {title: string})` (writes)" in text and "`writer` (capítulo)" in text
    model = Script("NEEDS: writer", ANSWER)
    asyncio.run(maker.make("cuenta algo mío", ask=model))
    assert "### Writer, app `writer`" in model.seen[1][1]["content"]
    assert house.things({"type": "recipe", "limit": "5"})[0]["title"] == "Lentejas"
    assert house.content("hoard://cookhoard/recipe/1", "json")["json"]["servings"] == 4
    assert house.content("hoard://x/y/1", "table")["rows"] == [{"a": 1, "b": "x"}, {"a": "2,5", "b": "007"}]
    house.send({"json": [{"id": "1", "cena": "Lentejas | arroz"}], "to": "deck"})
    assert hub.asked[-1][2]["text"] == "| cena |\n|---|\n| Lentejas / arroz |"


def test_a_page_under_test_reads_for_real_and_never_writes(monkeypatch):
    monkeypatch.setattr(house, "_hub", Hub())
    calls = []
    monkeypatch.setattr(house, "call", lambda app, tool, args, timeout=0: calls.append(tool) or {"items": []})
    assert house.probe_reader("call", {"app": "cookhoard", "tool": "recipe_save", "args": {"title": "x"}})["result"]["simulated"] is True and calls == []
    assert "le falta: title" in house.probe_reader("call", {"app": "cookhoard", "tool": "recipe_save"})["error"]
    assert "no tiene la herramienta" in house.probe_reader("call", {"app": "cookhoard", "tool": "inventada"})["error"]
    house.probe_reader("call", {"app": "cookhoard", "tool": "recipe_list"})
    assert calls == ["recipe_list"]


# -- notices --------------------------------------------------------------------------------------------------------------------------------------
def test_a_notice_is_told_once_at_its_time_even_after_a_restart(monkeypatch):
    a, told = app()["id"], []
    monkeypatch.setattr(reminders, "tell", lambda app_id, text, **kw: told.append(text) or {})
    reminders.set_(a, "lavadora", minutes=95, text="Tender")
    reminders.set_(a, "lavadora", minutes=5, text="Tender ya")
    reminders.set_(a, "otra", minutes=5, text="No")
    reminders.set_(a, "otra", off=True)
    assert reminders.due_now(time.time() + 60) == 0 and reminders.due_now(time.time() + 400) == 1 and told == ["Tender ya"] and reminders.pending() == []
    day = reminders.set_(a, "dia", at="2030-01-02", text="Podar")["due"]
    assert datetime.fromtimestamp(day).isoformat() == "2030-01-02T09:00:00"
    reminders.set_(a, "dia", off=True)
    reminders.set_(a, "vieja", at=time.time() - 3 * 86400, text="Tarde")
    assert reminders.due_now() == 0 and reminders.pending() == []
    with pytest.raises(panels.PanelError):
        reminders.set_(a, "x", at="cuando sea")


# -- routes and tools ------------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def client(monkeypatch):
    from routes import miniapp_routes, panel_routes
    for m in (miniapp_routes, panel_routes):
        monkeypatch.setattr(m, "require_admin", lambda request: None)
    monkeypatch.setattr(miniapp_routes, "effective_user", lambda request: "ada")
    api = FastAPI()
    api.include_router(panel_routes.setup_panel_routes())
    api.include_router(miniapp_routes.setup_miniapp_routes())
    return TestClient(api)


def test_the_window_and_what_the_page_needs(client):
    a = app(state="saved")["id"]
    window = client.get(f"/apps/{a}").text
    boot = json.loads(re.search(r'<script id="host-data" type="application/json">(.*?)</script>', window, re.S).group(1))
    assert boot["app"]["name"] == "Lavadoras" and boot["kit"] is True and "/apps/_/host.js" in window
    page = client.get(f"/apps/{a}/page?theme=light").text
    build = re.search(r"/api/miniapps/kit/([0-9a-f]{12})/kit\.js", page).group(1)
    kit = client.get(f"/api/miniapps/kit/{build}/kit.js")
    assert "immutable" in kit.headers["cache-control"] and kit.headers["content-type"].startswith("text/javascript")
    assert client.get(f"/api/miniapps/kit/{build}/fonts/radio-canada.woff2").content[:4] == b"wOF2" and client.get("/api/miniapps/kit/1/../../x").status_code == 404
    assert client.get("/apps/sw.js").headers["service-worker-allowed"] == "/apps/" and client.get(f"/apps/{a}/manifest.webmanifest").json()["start_url"] == f"/apps/{a}"
    sent = client.post(f"/api/miniapps/{a}/data", json={"since": 0, "ops": [{"l": "cargas", "k": "1", "t": "put", "v": {"tipo": "Blanca"}}]}).json()
    assert sent["seq"] == 1 and client.get(f"/api/miniapps/{a}/data?since=1").json()["changed"] is False
    client.post(f"/api/miniapps/{a}/summary", json={"summary": "  1 esta\nsemana "})
    assert client.get(f"/api/miniapps/{a}").json()["summary"] == "1 esta semana"
    assert client.get("/apps/no-existe").status_code == 404 and client.get("/api/miniapps/no-existe/data").status_code == 404


def test_a_panel_written_by_hand_still_works_and_opens_in_the_same_window(client):
    panels.create("Viejo", "<!doctype html><html><head><title>V</title></head><body>hola</body></html>")
    app()
    listed = client.get("/api/panels").json()["panels"]
    assert [p["id"] for p in listed] == ["viejo"]          # the draft of the conversation is not in the sidebar
    window = client.get("/apps/viejo").text
    assert '"kit": false' in window and 'data-panel="viejo"' in client.get("/apps/viejo/page").text
    assert client.post("/api/miniapps/viejo/change", json={"request": "algo"}).status_code == 409


def test_making_one_from_outside_a_conversation(client, monkeypatch, tests_say):
    model = Script(ANSWER)
    monkeypatch.setattr(maker, "_asker", lambda *a, **k: model)
    with client:
        job = client.post("/api/miniapps/make", json={"request": "Hazme un contador de lavadoras"}).json()
        for _ in range(100):
            job = client.get(f"/api/miniapps/jobs/{job['id']}").json()
            if job["state"] != "running":
                break
            time.sleep(0.02)
        assert job["state"] == "done" and job["result"]["state"] == "saved" and [x["step"] for x in job["log"]] == ["write", "test", "done"]
    assert client.post("/api/miniapps/make", json={}).status_code == 400


def test_the_question_an_app_asks_comes_back_in_its_shape():
    got = asyncio.run(maker.answer("ideas", shape={"ideas": ["texto"]}, ask=Script("aquí van", '```json\n{"ideas": ["una", "dos"]}\n```')))
    assert got["json"] == {"ideas": ["una", "dos"]}
    with pytest.raises(maker.MakerError):
        asyncio.run(maker.answer("ideas", shape=["texto"], ask=Script("no", "nada")))


def _tool(name, args, ctx=None):
    return asyncio.run(TOOL_HANDLERS[name](json.dumps(args), ctx or {"session_id": "s1"}))


def test_the_tools_are_offered_and_an_agent_keeps_the_data_by_words(tests_say, monkeypatch):
    names = {s["function"]["name"] for s in tool_schemas.FUNCTION_TOOL_SCHEMAS}
    assert set(TOOLS) <= names and set(TOOLS) <= set(TOOL_TAGS) and all(t in tool_index.BUILTIN_TOOL_DESCRIPTIONS for t in TOOLS)
    model = Script(ANSWER, "```js\n" + CODE.replace("</App>", "<UndoButton /></App>") + "\n```")
    monkeypatch.setattr(maker, "_asker", lambda *a, **k: model)
    said = []

    async def progress(p):
        said.append(p["message"])
    made = _tool("miniapp_make", {"request": "Hazme un contador de lavadoras"}, {"session_id": "s1", "progress_cb": progress, "task_text": "hazme un contador de lavadoras, que vivo solo"})
    assert "/apps/lavadoras" in made["output"] and made["result"]["state"] == "draft" and said[0] == "Escribiéndola"
    assert "que vivo solo" in model.seen[0][1]["content"]
    added = _tool("miniapp_data", {"id": "Lavadoras", "action": "add", "list": "cargas", "items": [{"tipo": "Blanca"}, {"tipo": "Color", "at": "2026-11-03T10:00:00+01:00"}]})
    assert added["exit_code"] == 0
    odd = _tool("miniapp_data", {"id": "lavadoras", "action": "add", "list": "cargas", "items": [{"clase": "x"}]})["result"]
    assert "clase" in odd["note"]
    november = _tool("miniapp_data", {"id": "lavadoras", "list": "cargas", "since": "2026-11-01", "until": "2026-11"})["result"]
    assert november["count"] == 1 and november["items"][0]["tipo"] == "Color"
    assert _tool("miniapp_data", {"id": "lavadoras", "action": "update", "list": "cargas", "items": [{"id": odd["added"][0], "tipo": "Negra"}]})["result"]["changed"] == 1
    assert _tool("miniapp_data", {"id": "lavadoras", "action": "remove", "list": "cargas", "items": ["no"]})["exit_code"] == 1
    changed = _tool("miniapp_change", {"request": "ponle un botón para deshacer"})
    assert changed["result"]["version"] == 2 and "version 2" in changed["output"]
    assert "saved" in _tool("miniapp_keep", {"id": "lavadoras"})["output"]
    assert _tool("miniapp_keep", {"id": "lavadoras", "version": 1})["result"]["version"] == 3
    listed = _tool("miniapp_list", {"id": "lavadoras"})["output"]
    assert "list `cargas`: 3 items" in listed and "ponle un botón" in listed
    assert _tool("miniapp_list", {"id": "nada"})["exit_code"] == 1


# -- things of the family ----------------------------------------------------------------------------------------------------------------------
@pytest.fixture
def family():
    api = FastAPI()
    things.install(api)
    with TestClient(api) as c:
        yield lambda path, **q: c.get(f"/api/family/{path}", params=q)


def test_a_kept_app_is_a_thing_with_its_picture_and_its_files(family):
    a = app(state="saved", size=[420, 640])["id"]
    app("Borrador")
    put(a, "cargas", {"id": "1", "tipo": "Blanca", "at": "2026-12-20T10:00:00"}, {"id": "2", "tipo": "Color"})
    data.write(a, [{"k": "things:cookhoard/recipe", "t": "put", "v": [1]}])
    store.summary(a, "2 esta semana")
    rows = family("things").json()["things"]
    assert [(r["title"], r["type"], r["summary"], r["formats"]) for r in rows] == [("Lavadoras", "miniapp", "2 esta semana", ["miniapp/html", "table/csv", "data/json"])]
    uri = rows[0]["uri"]
    assert uri == f"hoard://faustus/miniapp/{a}" == things.uri(a) and family("things", uri=uri).json()["things"][0]["title"] == "Lavadoras"
    (store._folder(a) / "card.png").write_bytes(b"\x89PNG card")
    view = family("things/preview", uri=uri).json()["blocks"]
    assert [b["as"] for b in view] == ["image", "facts", "table"] and (view[0]["width"], view[0]["height"]) == (420, 640)
    assert view[2]["columns"] == ["tipo", "at"] and view[2]["rows"][0] == ["Color", None]
    kept = family("material", uri=uri, type="data/json").json()["json"]
    assert len(kept["lists"]["cargas"]) == 2 and "things:cookhoard/recipe" not in kept["values"]
    assert shell.is_app(family("material", uri=uri, type="miniapp/html").json()["text"])
    assert family("material", uri=uri, type="table/csv").json()["text"].splitlines() == ["tipo,at", "Blanca,2026-12-20 10:00", "Color,"]
    assert family("things/preview", uri="hoard://faustus/miniapp/nada").status_code == 404


def test_with_the_model_away_a_page_waits_and_a_conversation_does_not(monkeypatch, tests_say):
    monkeypatch.setattr(maker, "AWAY_EVERY_S", 0.01)
    said, asked = [], []

    async def ask(messages):
        asked.append(1)
        if len(asked) < 4:
            raise maker.ModelAway("El modelo está descargado hasta las 7:00")
        return ANSWER, "guion"

    async def progress(p):
        said.append(p["text"])
    made = asyncio.run(maker.make("Un contador", ask=ask, by="person", progress=progress))
    assert made["name"] == "Lavadoras" and len(asked) == 4 and "El modelo está descargado hasta las 7:00. La hago en cuanto vuelva" in said and said[-1] == "Lista"
    asked.clear()
    with pytest.raises(maker.MakerError, match="hasta las 7:00"):
        asyncio.run(maker.make("Un contador", ask=ask))
    assert len(asked) == 1


def test_the_wait_keeps_the_turn_of_the_person_and_gives_up_on_a_model_that_is_stuck(monkeypatch, tests_say):
    from src import fresh_llm
    from src.hoard_link import modelq
    monkeypatch.setattr(maker, "AWAY_EVERY_S", 0.001)
    turns = []

    async def stuck(*a, **kw):
        turns.append(modelq.current().get("turn"))
        if len(turns) < 6:
            raise HTTPException(503, "Modelo descargado")
        raise asyncio.TimeoutError
    monkeypatch.setattr(fresh_llm, "ask", stuck)

    async def run():
        modelq.open_turn("miniapps", "faustus")
        return await maker.make("Un contador", by="person")
    with pytest.raises(maker.MakerError, match="El modelo no contesta"):
        asyncio.run(run())
    assert len(turns) == 8 and all(turns) and len(set(turns)) == 8          # each time it asks as the person, whose turn runs out


def test_what_was_asked_for_goes_on_after_a_restart(client, monkeypatch, tests_say):
    away = {"on": True}

    async def ask(messages):
        if away["on"]:
            raise maker.ModelAway("El modelo está descargado hasta las 7:00")
        return ANSWER, "guion"
    monkeypatch.setattr(maker, "_asker", lambda *a, **k: ask)
    monkeypatch.setattr(maker, "AWAY_EVERY_S", 0.01)

    async def night():
        asked = jobs.start("make", "Hazme un contador de lavadoras", state="saved", by="person")
        left = jobs.start("make", "Una ruleta", state="saved", by="person")
        await asyncio.sleep(0.05)
        assert jobs.stop(left["id"])
        await asyncio.sleep(0.02)
        assert jobs.get(left["id"])["state"] == "stopped"
        return asked["id"]                                   # and here the server stops, with one waiting

    async def morning(job_id):
        assert jobs.get(job_id)["state"] == "running"        # the page that follows it does not lose it
        assert jobs.resume() == 1
        for _ in range(200):
            if jobs.get(job_id)["state"] != "running":
                break
            await asyncio.sleep(0.01)
        return jobs.get(job_id)
    job_id = asyncio.run(night())
    jobs._jobs.clear()
    away["on"] = False
    done = asyncio.run(morning(job_id))
    assert done["state"] == "done" and done["result"]["state"] == "saved" and not jobs._noted()
    jobs._jobs.clear()
    assert jobs.get(job_id) is None and jobs.resume() == 0


def test_a_request_that_is_there_every_time_faustus_falls_is_left(monkeypatch):
    jobs._write({"id": "m0000000001", "kind": "make", "app": "", "request": "Algo", "owner": "", "more": {}, "started": time.time(), "tries": jobs.TRIES})
    assert jobs.resume() == 0 and jobs.get("m0000000001")["state"] == "failed" and not jobs._noted()


def test_what_the_model_says_when_it_is_away(monkeypatch):
    from src import fresh_llm

    async def gone(*a, **kw):
        raise RuntimeError("503: local endpoint is having an outage (HTTP 503). El modelo está descargado hasta las 7:00")
    monkeypatch.setattr(fresh_llm, "ask", gone)
    with pytest.raises(maker.ModelAway, match="^El modelo está descargado hasta las 7:00$"):
        asyncio.run(maker._asker("")([{"role": "user", "content": "x"}]))

    async def queue(*a, **kw):
        fault = HTTPException(status[0], status[1])
        fault.error_class = "model_away"
        raise fault
    monkeypatch.setattr(fresh_llm, "ask", queue)
    status = [503, "Modelo descargado, vuelve a las 7:00"]
    with pytest.raises(maker.ModelAway, match="^Modelo descargado, vuelve a las 7:00$"):
        asyncio.run(maker._asker("")([{"role": "user", "content": "x"}]))

    async def nobody(*a, **kw):
        raise HTTPException(503, "Cannot reach 10.0.0.3:8888: All connection attempts failed")
    monkeypatch.setattr(fresh_llm, "ask", nobody)
    with pytest.raises(maker.ModelAway, match="^El modelo no contesta$"):
        asyncio.run(maker._asker("")([{"role": "user", "content": "x"}]))
    monkeypatch.setattr(fresh_llm, "ask", queue)
    status = [429, "Parado por ti en la cola"]
    with pytest.raises(maker.MakerError, match="Parado por ti") as stopped:
        asyncio.run(maker._asker("")([{"role": "user", "content": "x"}]))
    assert not isinstance(stopped.value, maker.ModelAway)


def test_on_a_phone_a_thing_opens_where_the_phone_can_go(monkeypatch):
    door = {"open": True, "url": "https://casa.example.ts.net:5199"}
    monkeypatch.setattr(house, "_get", lambda path, *a, **kw: {"phone": door} if path == "/api/travel" else {"ok": True, "url": "http://127.0.0.1:5190/#/recipes/7"})
    assert house.where("hoard://cookhoard/recipe/7")["url"].startswith("http://127.0.0.1:5190/")
    assert house.where("hoard://cookhoard/recipe/7", True)["url"] == "https://casa.example.ts.net:5190/#/recipes/7"
    door["open"] = False
    with pytest.raises(panels.PanelError, match="ordenador"):
        house.where("hoard://cookhoard/recipe/7", True)


def test_the_queue_of_the_model_knows_that_a_person_waits(client, monkeypatch):
    from src.hoard_link import modelq
    said = []
    monkeypatch.setattr(jobs, "start", lambda kind, request, **kw: said.append((kind, modelq.current().get("need"))) or {"id": "m1"})
    a = app(state="saved")["id"]
    client.post("/api/miniapps/make", json={"request": "Un contador"})
    client.post(f"/api/miniapps/{a}/change", json={"request": "ponle un botón"})
    assert said == [("make", "person"), ("change", "person")]


def test_what_an_app_asks_of_another_goes_with_its_name(client, monkeypatch):
    from src import panel_actions
    from src.hoard_link import family as line
    sent = []
    monkeypatch.setattr(panel_actions, "family_ready", lambda: None)
    monkeypatch.setattr(line, "_post", lambda path, body, timeout: sent.append((path, body)) or (200, {"ok": True, "result": {"added": 2}}) if len(sent) < 1 else (None, None))
    a = app(state="saved")["id"]
    ask = {"app": "cookhoard", "tool": "shopping_add", "args": {"items": ["Pan"]}}
    assert client.post(f"/api/miniapps/{a}/call", json=ask).json()["result"] == {"added": 2}
    assert sent[0][0] == "/api/apps/cookhoard/call" and sent[0][1]["reason"] == "Lavadoras (miniapp)" and sent[0][1]["arguments"] == {"items": ["Pan"]}
    assert "no contesta" in client.post(f"/api/miniapps/{a}/call", json=ask).json()["error"]


def test_a_notice_due_in_seconds_is_told_in_seconds(monkeypatch):
    a, told = app(state="saved")["id"], []
    monkeypatch.setattr(reminders, "tell", lambda app_id, text, **kw: told.append((text, time.time())) or {})

    async def run():
        watching = asyncio.create_task(reminders.watch())
        await asyncio.sleep(0.05)                        # nothing waits: it is asleep for a while
        due = (await asyncio.to_thread(reminders.set_, a, "ya", seconds=1, text="Ya"))["due"]
        for _ in range(40):
            await asyncio.sleep(0.1)
            if told:
                break
        watching.cancel()
        return due
    due = asyncio.run(run())
    assert told and told[0][0] == "Ya" and told[0][1] - due < 1.6


def test_a_kept_app_is_told_at_once_and_its_picture_taken_once(monkeypatch):
    a, told, shots = app(state="saved")["id"], [], []
    monkeypatch.setattr(things, "tell", lambda app_id, what, title="": told.append((what, title)) or True)

    def picture(page, boot, path, **kw):
        shots.append(kw["size"])
        path.write_bytes(b"\x89PNG")
        return {"summary": "3 esta semana"}
    monkeypatch.setattr(probe, "picture", picture)
    REAL_TOUCHED(a, "kept")
    for _ in range(60):
        time.sleep(0.05)
        if len(told) > 1:
            break
    assert told == [("changed", "Lavadoras")] * 2 and shots == [[480, 720]] and things._fresh(a)
    assert store.get(a)["summary"] == "3 esta semana"            # its line is right although nobody has opened it
    put(a, "cargas", {"id": "1"})
    assert not things._fresh(a)


def test_the_next_day_the_line_changes_and_the_app_is_no_more_recent(family, monkeypatch):
    a, b = app(state="saved", code=CODE.replace("return html", "const hoy = today(); return html", 1))["id"], app("Fija", state="saved")["id"]
    assert "today(" in store.get(a)["code"]
    monkeypatch.setattr(probe, "picture", lambda page, boot, path, **kw: path.write_bytes(b"\x89PNG") and {"summary": line})
    line = "2 hoy"
    things.shoot(a), things.shoot(b)
    before = next(r for r in family("things").json()["things"] if r["title"] == "Lavadoras")
    asked = []
    monkeypatch.setattr(things, "touched", lambda app_id, what="changed": asked.append((app_id, what)))
    assert things.new_day() == 0
    for x in (a, b):
        card = store._folder(x) / "card.json"
        card.write_text(json.dumps({**json.loads(card.read_text(encoding="utf-8")), "day": "2026-12-01"}), encoding="utf-8")
    assert things.new_day() == 1 and asked == [(a, "day")]           # the one that does not speak of days is left alone
    line = "0 hoy"
    things.shoot(a)
    after = next(r for r in family("things").json()["things"] if r["title"] == "Lavadoras")
    assert after["summary"] == "0 hoy" and after["updated"] == before["updated"] and after["revision"] != before["revision"]


def test_when_and_how_it_is_told(family):
    a = app(state="saved")["id"]
    put(a, "cargas", {"id": "1", "tipo": "Blanca", "at": "2026-12-20T10:00:33.120"})
    (store._folder(a) / "card.png").write_bytes(b"\x89PNG card")
    row = family("things").json()["things"][0]
    today = datetime.now(timezone.utc)
    assert all(abs((datetime.fromisoformat(row[k].replace("Z", "+00:00")) - today).total_seconds()) < 60 for k in ("created", "updated"))      # `panels` writes the hour of this computer
    assert family("things/preview", uri=things.uri(a)).json()["blocks"][2]["rows"] == [["Blanca", "2026-12-20 10:00"]]
    again = app(state="saved")
    assert again["name"] == "Lavadoras 2" and app()["name"] == "Lavadoras 3"            # two on the Desk are told apart
    store.remove(a)
    assert app(state="saved")["name"] == "Lavadoras"


def test_the_apps_a_request_is_about(monkeypatch):
    def one(app_id, *labels):
        return {"app": app_id, "name": app_id.title(), "takes": [], "things": [{"kind": f"k{i}", "type": "x", "label": label, "label_en": "", "formats": []} for i, label in enumerate(labels)]}
    monkeypatch.setattr(house, "catalogue", lambda: [one("cookhoard", "Receta", "Lista de la compra"), one("writer", "Tablero", "Personaje", "Lugar"), one("ledger", "Cuenta", "Movimiento"), one("nightingale", "Libro para colorear")])
    chosen = lambda text: [a["app"] for a in house.relevant(text)]  # noqa: E731
    assert chosen("Una ruleta con mis recetas") == ["cookhoard"] and chosen("Cartas con un personaje y un lugar") == ["writer"] and chosen("Cuánto hay en cada cuenta") == ["ledger"]
    for text in ("Un tablero para los puntos", "Una lista para la maleta", "Una cuenta atrás para el viaje", "Lavadoras de color"):
        assert chosen(text) == [], text


def test_the_habits_of_another_way_of_writing_templates_are_mended_alone():
    habits = """function A() {
  const [q, setQ] = useState(''), re = /[`{]/g, s = `hola {q}`;   // ` y {
  return html`<App title="A" summary={s}>{/* lista */}<><Field value={q} onChange={v => { setQ(v); }} style={{ color: 'x' }} />{q && html`<Text>{q.length} de ${"`"}</Text>`}</></App>`;
}
run(A);"""
    good = maker.tidy(habits)
    assert "summary=${s}" in good and "lista" not in good and "value=${q} onChange=${v => { setQ(v); }} style=${{ color: 'x' }}" in good and "${q && html`<Text>${q.length} de ${\"`\"}</Text>`}</${Fragment}>" in good
    assert "`hola {q}`;   // ` y {" in good and maker.tidy(good) == good
    for f in (Path(maker.__file__).parent / "patterns").glob("*.js"):
        code = f.read_text(encoding="utf-8").strip("\n")
        assert maker._templates(code + "\n//={") == code + "\n//={"
    assert "title=${x}" in maker.apply_edits("a = html`<Item />`", [("<Item />", "<Item title={x} />")])[0]


def test_a_button_with_nothing_to_choose_from_is_asked_about_once(tests_say):
    tests_say[0].append({"ok": False, "problems": ["El botón «Otra» no hace nada"]})
    ask = Script(ANSWER, ANSWER)
    made = asyncio.run(maker.make("Cartas de ideas", ask=ask))
    assert len(ask.seen) == 2 and "disable it" in ask.seen[1][-1]["content"]
    note = store.meta(made["id"])["app"]["test"]
    assert note["ok"] and not note.get("problems")


def test_the_version_of_another_day_can_be_seen(family):
    a = app(state="saved")["id"]
    was = family("things").json()["things"][0]["revision"]
    store.change(a, code=CODE.replace("Blanca</", "Una</"), note="cámbiale el nombre")
    uri = things.uri(a)
    old = family("things/preview", uri=uri, revision=was).json()
    assert "Blanca</Button>" in old["blocks"][0]["text"] and old["revision"].startswith("1.")
    assert family("things/preview", uri=uri, revision="9.0").status_code == 404


def test_what_changes_a_kept_app_is_told():
    a = app()["id"]
    assert TOUCHED == []                      # a draft is nobody's business
    store.keep(a)
    put(a, "cargas", {"id": "1"})
    data.write(a, [{"k": "things:x", "t": "put", "v": [1]}])           # an answer of another app kept to open at once: not a change of the person's
    store.keep(a, False)
    store.keep(a)
    store.remove(a)
    store.bring_back(a)
    assert TOUCHED == [(a, "kept"), (a, "changed"), (a, "removed"), (a, "kept"), (a, "removed"), (a, "kept")]


def test_the_home_lists_brings_back_and_follows(client):
    a = app(state="saved")["id"]
    assert "home.js" in client.get("/apps/").text and client.get("/apps").status_code == 200 and "Hacerla" in client.get("/apps/_/home.js").text
    assert client.get("/apps/manifest.webmanifest").json()["start_url"] == "/apps/" and client.get("/apps/icon.svg").status_code == 200
    client.post(f"/api/miniapps/{a}/remove")
    assert [r["id"] for r in client.get("/api/miniapps").json()["removed"]] == [a]
    client.post(f"/api/miniapps/{a}/unremove")
    assert client.get("/api/miniapps").json()["removed"] == []


def test_an_app_about_something_in_hand_knows_what_it_is(monkeypatch, tests_say):
    monkeypatch.setattr(house, "_hub", Hub())
    ask = Script(ANSWER)
    asyncio.run(maker.make("Una ruleta con esto", ask=ask, uris=["hoard://cookhoard/recipe/7"]))
    said = ask.seen[0][-1]["content"]
    assert "hoard://cookhoard/recipe/7" in said and "readThing(uri)" in said


def test_asking_for_one_is_heard_without_the_index():
    make = ["Hazme un contador de lavadoras", "una ruleta con mis recetas", "un tablero para los puntos de la partida", "necesito algo para apuntar cuándo riego", "quiero una app que me diga cuánto hace que cambié el filtro",
            "make me a small app to track filament", "build a scoreboard for tonight", "¿qué miniapps tengo?"]
    assert [q for q in make if "miniapp_make" not in tool_index.ToolIndex.keyword_tools_for_query(q)] == []
    other = ["¿Qué tiempo hace mañana?", "resume este capítulo", "ponle un título al informe", "guárdala en la carpeta", "what does this function do"]
    assert [q for q in other if words.tools_for(q)] == []
    app("Lavadoras", state="saved", session="s1")
    assert words.tools_for("apunta otra", "s1") >= {"miniapp_data", "miniapp_change"} and words.tools_for("apunta otra", "s2") == set()
    assert "miniapp_data" in words.tools_for("apunta una lavadora de color") and "miniapp_change" in words.tools_for("ponle un botón para deshacer")
    assert "miniapp_keep" in words.tools_for("guárdala") and words.tools_for("¿Qué tiempo hace mañana?") == set()


def test_the_worker_of_the_chat_leaves_the_windows_of_the_apps_alone():
    from pathlib import Path
    code = (Path(panels.__file__).resolve().parents[1] / "static" / "sw.js").read_text(encoding="utf-8")
    assert code.index("^\\/apps(") < code.index("caches.open(CACHE_NAME).then(async cache")      # it once answered their frames with the page of the chat


def _rows(*values, **always):
    return [{"id": str(i), "at": f"2026-12-{10 + i}T10:00:00+01:00", **always, **v} for i, v in enumerate(values)]


@pytest.mark.parametrize("name, lists, text, wanted", [
    ("Lavadoras", {"lavadoras": _rows({"tipo": "Color"}, {"tipo": "Blanca"}, {"tipo": "Color"}, {"tipo": "Delicada"})}, "Apunta una lavadora de color", [{"tipo": "Color"}]),
    ("Lavadoras", {"lavadoras": _rows({"tipo": "Color"}, {"tipo": "Blanca"})}, "añade dos blancas a lavadoras", [{"tipo": "Blanca"}] * 2),
    ("Lavadoras", {"lavadoras": _rows({}, {})}, "apunta una lavadora", [{}]),
    ("La compra", {"cosas": _rows({"texto": "Pan"}, {"texto": "Huevos"}, {"texto": "Café molido"}, hecho=False)}, "Apunta leche de avena en la compra", [{"texto": "Leche de avena", "hecho": False}]),
    ("Gastos", {"gastos": _rows({"importe": 12.5, "de": "Súper"}, {"importe": 40, "de": "Gasolina"}, dia="")}, "apunta 23,40 € de gasolina en gastos", [{"importe": 23.4, "de": "Gasolina", "dia": ""}]),
    ("Agua", {"vasos": _rows({}, {})}, "log a glass in agua", None),                                                       # a word with no place
    ("Lavadoras", {"lavadoras": _rows({"tipo": "Color"}, {"tipo": "Blanca"})}, "apunta una lavadora de lana", None),       # a value it has not seen
    ("Lavadoras", {"lavadoras": _rows({"tipo": "Color"}, {"tipo": "Color"})}, "apunta una lavadora", None),                # which one was not said
    ("La compra", {"cosas": _rows({"texto": "Pan"}, {"texto": "Huevos"}, {"texto": "Café"})}, "apunta leche, pan y huevos en la compra", None),
    ("Puntos", {"tiradas": _rows({"quien": "Ana", "puntos": 3}, {"quien": "Leo", "puntos": 5})}, "apunta 7 puntos a Ana", [{"quien": "Ana", "puntos": 7}]),
    ("Puntos", {"tiradas": _rows({"quien": "Ana", "puntos": 3}, {"quien": "Leo", "puntos": 5})}, "quita 7 puntos a Ana", None),
])
def test_a_sentence_goes_where_the_app_would_put_it(name, lists, text, wanted):
    found = tell.understood({"lists": lists}, lists, name, text)
    assert (found and found[1]) == wanted


def test_telling_a_closed_app_and_taking_it_back(client, monkeypatch):
    made = app()
    for i, kind in enumerate(("Color", "Blanca", "Color")):
        data.write(made["id"], [{"l": "lavadoras", "k": f"a{i}", "t": "put", "v": {"tipo": kind, "at": "2026-12-01T10:00:00+01:00"}}])
    monkeypatch.setattr(maker, "_asker", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model is needed")))
    said = client.post(f"/api/miniapps/{made['id']}/tell", json={"text": "Apunta una lavadora blanca"}).json()
    rows = data.read(made["id"])["lists"]["lavadoras"]
    assert said["said"] == "Blanca" and not said["model"] and len(rows) == 4 and rows[-1]["tipo"] == "Blanca" and rows[-1]["at"][:10] == time.strftime("%Y-%m-%d")
    client.post(f"/api/miniapps/{made['id']}/data", json={"ops": said["undo"]})
    assert len(data.read(made["id"])["lists"]["lavadoras"]) == 3


def test_what_is_not_clear_is_read_by_the_model_with_the_code_in_front(monkeypatch):
    made = app()
    data.write(made["id"], [{"l": "lavadoras", "k": "a0", "t": "put", "v": {"tipo": "Color"}}])
    model = Script('{"add": [{"list": "otra", "item": {}}]}', '```json\n{"set": [{"list": "lavadoras", "id": "a0", "fields": {"tipo": "Lana"}}], "values": {"meta": 3}, "said": "La última era de lana."}\n```')
    out = asyncio.run(tell.tell(made["id"], "la última era de lana, y la meta son tres", ask=model))
    now = data.read(made["id"])
    assert out["said"] == "La última era de lana" and now["lists"]["lavadoras"][0]["tipo"] == "Lana" and now["values"]["meta"] == 3
    store.set_app(made["id"], changed="2026-12-01T10:00:00+01:00")
    data.write(made["id"], out["undo"])
    assert store.get(made["id"])["changed"][:10] == time.strftime("%Y-%m-%d")              # it goes first in the lists again
    now = data.read(made["id"])
    assert now["lists"]["lavadoras"] == [{"tipo": "Color", "id": "a0"}] and "meta" not in now["values"]
    with pytest.raises(panels.PanelError, match="De qué tipo"):
        asyncio.run(tell.tell(made["id"], "apunta algo raro", ask=Script('{"ask": "¿De qué tipo?"}')))
    with pytest.raises(panels.PanelError, match="dilo de otra manera"):
        asyncio.run(tell.tell(made["id"], "apunta algo raro", ask=Script("hecho", "hecho")))


def test_an_answer_without_code_is_asked_for_again_with_less_thinking(monkeypatch, tests_say):
    from src import endpoint_resolver
    from src.swarm import capacity, runner
    efforts = []

    async def call(url, model, messages, *, effort="", **kw):
        efforts.append(effort)
        return "Voy a pensar en los colores…" if len(efforts) == 1 else ANSWER

    async def parallel(url):
        return {"local": False}
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda role, owner=None: ("http://127.0.0.1:9/v1/chat/completions", "guion", {}))
    monkeypatch.setattr(capacity, "effective_parallel", parallel)
    monkeypatch.setattr(runner, "_llm_call", call)
    assert asyncio.run(maker.make("Hazme un contador de lavadoras"))["name"] == "Lavadoras" and efforts == ["", "low"]


def test_the_same_request_twice_is_two_answers(monkeypatch):
    """What the app or the person asks again is asked again: the reply kept from before is not another idea."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from src import endpoint_resolver
    from src.swarm import capacity
    asked = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            asked.append(self.path)
            body = json.dumps({"id": "x", "object": "chat.completion", "model": "guion", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"Idea {len(asked)}"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def parallel(url):
        return {"local": False}
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda role, owner=None: (f"http://127.0.0.1:{server.server_port}/v1/chat/completions", "guion", {}))
    monkeypatch.setattr(capacity, "effective_parallel", parallel)
    try:
        said = [asyncio.run(maker.answer("dame una idea"))["text"] for _ in range(2)]
    finally:
        server.shutdown()
    assert said == ["Idea 1", "Idea 2"]


# -- the ready-made ones and the language of the interface --------------------------------------------------------------------
def test_ready_made_apps_follow_the_language_until_somebody_changes_them():
    assert [r["name"] for r in store.examples("en")][:2] == ["Laundry", "What's for dinner"] and store.examples("es")[0]["name"] == "Lavadoras"
    assert all("en" not in r for r in store.examples("es")) and {r["lang"] for r in store.examples("en")} == {"en"}
    a = store.from_example("lavadoras", lang="en")
    assert a["name"] == "Laundry" and a["lang"] == "en" and a["example"] == "lavadoras" and "this week" in store.get(a["id"])["code"]
    put(a["id"], "lavadoras", {"id": "1", "tipo": "Blanca"})
    assert store.follow(a["id"], "en") is False and store.follow(a["id"], "es") is True
    now = store.get(a["id"])
    assert now["name"] == "Lavadoras" and now["lang"] == "es" and "esta semana" in now["code"] and now["description"].startswith("Cuenta las lavadoras")
    assert data.read(a["id"])["lists"]["lavadoras"][0]["tipo"] == "Blanca"
    store.change(a["id"], code=now["code"].replace("esta semana", "estos días"))
    assert store.follow(a["id"], "en") is False and store.get(a["id"])["name"] == "Lavadoras"
    assert store.follow(app()["id"], "en") is False                                # one asked for in a sentence keeps the language of the sentence


def test_the_two_languages_of_a_ready_made_app_keep_the_same_data():
    stores = lambda code: set(re.findall(r"use(?:List|Value|Timer)\('([\w-]+)'", code))                                  # noqa: E731
    for row in store.examples("en"):
        es, en = store._made(row["id"], "es")[1], store._made(row["id"], "en")[1]                                      # noqa: SLF001
        assert stores(es) == stores(en) and es != en and not re.search(r"[áéíóúñ¿¡]", en.replace("Pokémon", "")), row["id"]
