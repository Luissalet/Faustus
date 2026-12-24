"""The kit of the mini apps in a real browser: what is promised to the apps already made.

Every finished app that comes with Faustus (patterns/ and examples/) is used as `probe.py` uses a new one: everything
pressed, on a phone, empty and four hundred days later. A change of the kit that breaks one of them breaks this test:
that is the contract that lets an app of today open in a year.
"""
from __future__ import annotations

import json

import pytest

from src import constants as constants_mod
from src.miniapps import data, kits, probe, shell, store

FINISHED = sorted([*(probe.JS.parent.parent / "patterns").glob("*.js"), *(probe.JS.parent.parent / "examples").glob("*.js")])
THINGS = [{"uri": f"hoard://demo/x/{i}", "app": "demo", "app_name": "Demo", "kind": "x", "type": "x", "title": t, "summary": "uno"} for i, t in enumerate(("Lentejas", "Paella", "Tortilla", "Gazpacho"))]


@pytest.fixture(scope="module", autouse=True)
def browser():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no browser: {str(exc).splitlines()[0][:120]}")


def reader(what, args):
    return {"ok": True, "things": THINGS} if what == "things" else {"ok": True, "json": {"title": "Lentejas"}} if what == "thing" else {"ok": True, "result": {"items": []}}


def use(code, name="Prueba", kept=None, **kw):
    page = shell.compose(name, code)
    raw = probe.run(page, {"id": "prueba", "name": name, "lang": "es", "data": kept or {}}, reader=reader, **kw)
    return probe.report(raw, first_line=shell.line_offset(page)), raw


@pytest.mark.parametrize("path", FINISHED, ids=lambda p: p.stem)
def test_a_finished_app_keeps_working_today_and_in_a_year(path):
    found, raw = use(path.read_text(encoding="utf-8"), path.stem)
    assert found["problems"] == [] and len(raw["views"]) == 4
    assert any(p["does"] == "data" for p in found["pressed"]) or any((raw["views"]["wide"]["after"].get("lists") or {}).values())          # a wheel writes when it stops


def test_every_ready_made_app_is_in_both_languages():
    assert {p.stem for p in FINISHED if p.parent.name == "examples"} == {f"{r['id']}{end}" for r in store.examples() for end in ("", ".en")}


def test_each_fault_is_said_with_its_place():
    found, _ = use("""function Mal() {
  const xs = useList('xs');
  const [n, setN] = useState(0);
  return html`<App title="Mal">
    <Button onClick=${() => xs.ad({ a: 1 })}>Sumar</Button>
    <Button onClick=${() => { n + 1; }}>Nada</Button>
    <Button onClick=${() => { while (true) { n; } }}>Colgar</Button>
    <Text>Suma ${undefined + 1}</Text>
    <Tarjeta>hola</Tarjeta>
    <div style="width:700px">ancho</div>
  </App>`;
}
run(Mal);""")
    text = "\n".join(found["problems"])
    for part in ("Al pulsar «Sumar»: Uncaught TypeError: xs.ad is not a function (línea 5)", "Bucle sin fin en la línea 7", "«Nada» no hace nada", "No existe el componente <Tarjeta>", "se lee «NaN", "En el móvil: se sale"):
        assert part.lower() in text.lower(), (part, text)
    assert "Uncaught SyntaxError" in use("function A() { return 1;; ]\nrun(A);")[0]["problems"][0]


def test_the_test_of_time():
    code = """function Viajes() {
  const v = useList('viajes');
  if (!v.length) return html`<App title="Viajes"><Empty title="Sin viajes" /></App>`;
  const proximo = v.find(x => x.dia >= today());
  return html`<App title="Viajes"><Big value=${daysBetween(now(), proximo.dia)} label=${proximo.nombre} /></App>`;
}
run(Viajes);"""
    from datetime import date, timedelta
    kept = {"lists": {"viajes": [{"id": "1", "nombre": "Lisboa", "dia": (date.today() + timedelta(days=40)).isoformat()}]}, "values": {}, "seq": 1}
    found, raw = use(code, kept=kept)
    assert raw["views"]["wide"]["problems"] == []
    assert len(found["problems"]) == 1 and found["problems"][0].startswith("Dentro de un año, con los datos de hoy") and "línea 5" in found["problems"][0]


def test_another_length_of_a_timer_counts_at_once():
    from playwright.sync_api import sync_playwright
    code = """function T() {
  const [m, setM] = useValue('m', 25);
  const t = useTimer('x', { minutes: m });
  return html`<App title="T"><Clock of=${t} /><Choice label="Duración" options=${[25, 50]} value=${m} onChange=${setM} /></App>`;
}
run(T);"""
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        _ctx, page = probe._open(b, shell.compose("T", code), {"id": "t", "name": "T", "lang": "es", "data": {}}, kits.current(), calls=[], width=400, height=600, theme="dark")
        says = lambda: page.locator(".k-reloj-n").inner_text()  # noqa: E731
        for press in ("Empezar", "Pausa"):
            page.get_by_role("button", name=press).click()
        assert says() in ("25:00", "24:59")
        page.get_by_role("button", name="50", exact=True).click()
        page.wait_for_function("document.querySelector('.k-reloj-n').innerText.startsWith('50') || document.querySelector('.k-reloj-n').innerText.startsWith('49')")
        assert page.get_by_text("Duración").is_visible()
        b.close()


def test_nothing_under_test_reaches_the_internet_or_another_app():
    found, raw = use("""function A() {
  const b = () => { fetch('https://example.com/x').catch(() => {}); callApp('kafka', 'deadline_add', { title: 'x' }); notify('hola'); toast('ya'); };
  return html`<App title="A"><Button onClick=${b}>Enviar</Button></App>`;
}
run(A);""")
    assert [c["what"] for c in raw["calls"]] == ["outside", "call", "notify"] and "internet" in found["problems"][0]


def test_a_file_saved_to_disk_opens_without_faustus_keeps_its_changes_and_saves_itself(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright
    monkeypatch.setattr(constants_mod, "DATA_DIR", str(tmp_path / "data"))
    a = store.create("Riegos", (probe.JS.parent.parent / "patterns" / "contador.js").read_text(encoding="utf-8"), state="saved")["id"]
    data.write(a, [{"l": "riegos", "k": "1", "t": "put", "v": {"planta": "Ficus", "at": "2026-12-20T10:00:00+01:00"}}])
    f = tmp_path / "Riegos.html"
    f.write_text(store.single_file(a), encoding="utf-8")
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        ctx = b.new_context(accept_downloads=True, offline=True)
        page = ctx.new_page()
        faults = []
        page.on("pageerror", lambda e: faults.append(str(e)))
        page.goto(f.as_uri())
        page.get_by_role("button", name="Cactus").click()
        page.wait_for_timeout(400)
        page.reload()
        page.wait_for_selector(".k-item")
        assert page.locator(".k-item").count() == 2 and faults == []
        with page.expect_download() as down:
            page.get_by_label("Guardar en un fichero").click()
        text = open(down.value.path(), encoding="utf-8").read()
        b.close()
    monkeypatch.setattr(constants_mod, "DATA_DIR", str(tmp_path / "otro"))
    back = store.bring(text)
    assert sorted(i["planta"] for i in data.read(back["id"])["lists"]["riegos"]) == ["Cactus", "Ficus"]


def test_two_windows_and_a_cut_network(tmp_path):
    """The kit against a server that comes and goes: what is done without it goes up later, once."""
    from playwright.sync_api import sync_playwright
    page_html = shell.compose("Riegos", (probe.JS.parent.parent / "patterns" / "contador.js").read_text(encoding="utf-8"))
    state = {"seq": 0, "items": {}, "down": False, "posts": 0}

    def answer(route):
        u = route.request.url
        if "/kit/" in u:
            body, kind = kits.body("1", u.split("/kit/")[1].split("/", 1)[1])
            return route.fulfill(body=body, content_type=kind)
        if u.endswith("/page"):
            return route.fulfill(body=shell.serve(page_html, {"id": "riegos", "name": "Riegos", "lang": "es", "mode": "server", "api": "/api/miniapps/riegos", "data": {}}, kits.current()), content_type="text/html")
        if "/data" not in u:
            return route.fulfill(json={"ok": True})
        if state["down"]:
            return route.abort()
        since = 0
        if route.request.method == "POST":
            sent = json.loads(route.request.post_data)
            since = sent["since"]
            state["posts"] += len(sent["ops"])
            for op in sent["ops"]:
                state["seq"] += 1
                state["items"][op["k"]] = (op["v"], state["seq"])
        else:
            since = int(u.split("since=")[1])
        route.fulfill(json={"ok": True, "seq": state["seq"], "lists": {"riegos": [v for v, s in state["items"].values() if s > since]}, "gone": {}, "values": {}, "changed": True})
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        ctx = b.new_context()
        ctx.route("**/*", answer)
        one, two = ctx.new_page(), ctx.new_page()
        for p in (one, two):
            p.goto("http://miniapp.test/apps/riegos/page")
            p.wait_for_selector(".k-app")
        one.get_by_role("button", name="Ficus").click()
        two.wait_for_selector(".k-item", timeout=6000)
        state["down"] = True
        one.get_by_role("button", name="Cactus").click()
        one.wait_for_timeout(600)
        assert one.locator(".k-item").count() == 2 and state["posts"] == 1
        one.close()
        state["down"] = False
        three = ctx.new_page()
        three.goto("http://miniapp.test/apps/riegos/page")        # opened again: what was left is still there and goes up
        three.wait_for_function("document.querySelectorAll('.k-item').length === 2")
        three.wait_for_timeout(800)
        assert state["posts"] == 2 and len(state["items"]) == 2
        b.close()


#: The slips of whoever writes in a hurry, each with what has to be read on the page.
SLIPS = {
    "<Table of=${xs} columns=${{ a: 'Uno', b: 'Dos' }} sort />": "Uno Dos x 2", "<Table of=${xs} columns=${['a']} sort=${{ key: 'a', dir: 'desc' }} />": "y x", "<List of=${xs} />": "x y", "<List items=${null} />": "Nada todavía",
    "<Facts items=${[['Palabras', 12]]} />": "Palabras 12", "<Chart data=${[['lunes', 1], ['martes', 2]]} />": "lunes martes", "<Chart data=${null} />": "Sin datos todavía", "<Clock of=${useTimer('t', 25)} />": "25:00",
    "<Text>${useList('s', [{ id: '1', a: 'hola' }]).length} ${useList('t', null).length}</Text>": "1 0", "<Text>[${day(null)}${ago(undefined)}${when('')}${time(null)}] ${clock(undefined)} ${sum(null)} ${avg([])}</Text>": "[] 0:00 0 0",
    "<Choice options=${{ a: 'Sí', b: 'No' }} value=\"a\" onChange=${() => 1} />": "Sí No", "<Form fields=${{ nombre: 'Nombre' }} onSubmit=${() => 1} />": "Nombre", "<Board of=${xs} by=\"a\" columns=${[{ key: 'x', label: 'Equis' }]} />": "Equis 2",
    "<Button icon=\"no-existe\">Seguir</Button>": "Seguir", "<Meter label=\"Nada\" value=${null} max=${0} />": "Nada", "<Wheel options=${null} />": "", "<Item title=${3} detail=${0} after=${0} />": "3",
}


def test_the_slips_of_whoever_writes_do_not_break_a_page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        for body, said in SLIPS.items():
            page = shell.compose("A", "function A() { const xs = useList('xs', { seed: [{ id: '1', a: 'x', b: 2 }, { id: '2', a: 'y', b: 1 }] });\n return html`<App title=\"A\">" + body + "</App>`; }\nrun(A);")
            ctx, tab = probe._open(b, page, {"id": "a", "name": "A", "lang": "es", "data": {}}, kits.current(), calls=[], width=420, height=500, theme="dark")
            tab.wait_for_selector(".k-main")
            text = " ".join(tab.inner_text(".k-main").split())
            assert said in " ".join(w for w in text.split() if w not in ("↑", "↓")) and "NaN" not in text and "undefined" not in text and "[object" not in text, (body, text)
            ctx.close()
        b.close()


def test_what_is_said_may_come_inside_an_object():
    from playwright.sync_api import sync_playwright
    sent = []
    code = """function A() {
  const [r, setR] = useState('');
  useKey(['g', 'h'], () => setR('tecla'));
  return html`<App title="A">
    <Button onClick=${() => toast({ text: 'Guardado' })}>Uno</Button>
    <Button onClick=${async () => setR(String(await sure({ title: '¿Seguro?', detail: 'No vuelve', yes: 'Sí' })))}>Dos</Button>
    <Button onClick=${async () => setR(JSON.stringify(await askFor({ title: 'Nombre', fields: ['nombre'] })))}>Tres</Button>
    <Button onClick=${() => { remind('Regar', 30); remind({ key: 'poda', text: 'Podar', when: '2030-01-02' }); callApp('cookhoard.shopping_add', { items: ['Pan'] }); notify({ text: 'Hola' }); }}>Cuatro</Button>
    <Text>${r}</Text></App>`;
}
run(A);"""

    def answer(route):
        u = route.request.url
        if "/kit/" in u:
            body, kind = kits.body("1", u.split("/kit/")[1].split("/", 1)[1])
            return route.fulfill(body=body, content_type=kind)
        if u.endswith("/page"):
            return route.fulfill(body=shell.serve(shell.compose("A", code), {"id": "a", "name": "A", "lang": "es", "mode": "server", "api": "/api/miniapps/a", "data": {}}, kits.current()), content_type="text/html")
        if route.request.method == "POST":
            sent.append((u.rsplit("/", 1)[1], json.loads(route.request.post_data)))
        return route.fulfill(json={"ok": True, "result": {}, "seq": 0, "lists": {}, "gone": {}, "values": {}})
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        page = b.new_context().new_page()
        page.route("**/*", answer)
        page.goto("http://miniapp.test/apps/a/page")
        page.get_by_role("button", name="Uno").click()
        page.get_by_text("Guardado").wait_for()
        page.get_by_role("button", name="Dos").click()
        assert "No vuelve" in page.inner_text("[role=dialog]")
        page.get_by_role("button", name="Sí").click()
        page.get_by_text("true").wait_for()
        page.get_by_role("button", name="Tres").click()
        page.wait_for_function("document.activeElement.closest('[role=dialog]') && document.activeElement.tagName === 'INPUT'")
        page.keyboard.type("Ana")
        page.keyboard.press("Enter")
        page.get_by_text('{"nombre":"Ana"}').wait_for()
        page.keyboard.press("h")
        page.get_by_text("tecla").wait_for()
        page.get_by_role("button", name="Cuatro").click()
        page.wait_for_timeout(300)
        b.close()
    said = [(what, {k: v for k, v in body.items() if k in ("key", "minutes", "at", "text", "app", "tool", "args")}) for what, body in sent if what in ("remind", "call", "notify")]
    assert said == [("remind", {"key": "Regar", "text": "Regar", "minutes": 30}), ("remind", {"key": "poda", "text": "Podar", "at": "2030-01-02"}),
                    ("call", {"app": "cookhoard", "tool": "shopping_add", "args": {"items": ["Pan"]}}), ("notify", {"text": "Hola"})]
