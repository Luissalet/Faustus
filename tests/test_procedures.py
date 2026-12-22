"""Compiling solved cases into programs, reading pages with rules, recognising requests, and correcting a program."""
import datetime as dt
import json
import time

import pytest

from src import constants, procedures
from src.procedures import ProcedureError, detect, match, pages, repair, store
from src.procedures.compiler import CannotCompile, Compiler
from src.procedures.program import Env, check, normalise, resolve
from src.procedures.trace import case_from, useful

NOW = time.time()


@pytest.fixture(autouse=True)
def own_data(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))


def case(i, request, steps, answer):
    return {"id": f"c{i}", "request": request, "answer": answer, "at": NOW + i * 86400, "tokens": 40_000, "seconds": 20,
            "steps": [{"ok": True, "effect": "read", "ms": 100, **s} for s in steps]}


def product(i, name, rows, pid, price, stock, request="cuánto cuesta {}", answer="{} cuesta {} € y quedan {}."):
    return case(i, request.format(name), [
        {"tool": "mcp__shop__search", "args": {"query": name, "limit": 5 + i}, "payload": {"items": rows}},
        {"tool": "mcp__shop__search", "args": {"query": name + " oferta"}, "payload": {"items": []}},
        {"tool": "mcp__shop__product", "args": {"id": pid}, "payload": {"id": pid, "name": name, "price": price, "stock": stock}}],
        answer.format(name, f"{price:.2f}".replace(".", ","), stock))


def products(**how):
    return [product(0, "Taza azul", [{"id": "p1", "name": "Taza roja"}, {"id": "p2", "name": "Taza azul"}], "p2", 12.5, 4, **how),
            product(1, "Mantel", [{"id": "p7", "name": "Mantel"}], "p7", 30, 11, **how),
            product(2, "Vela grande", [{"id": "p4", "name": "Vela"}, {"id": "p6", "name": "Vela grande"}], "p6", 8.95, 27, **how)]


def test_constants_inputs_and_wires_are_told_apart_and_useless_calls_left_out():
    proc = detect.compile_cases("ada", products())
    search, item = proc["steps"]
    assert search["args"] == {"query": {"$input": "query"}, "limit": 7}
    assert item["args"] == {"id": {"$result": "search", "in": "/items", "where": {"field": "/name", "op": "eq", "value": {"$input": "query"}}, "at": "/id"}}
    assert proc["answer"]["text"] == "{{query}} cuesta {{product:/price|es}} € y quedan {{product:/stock}}."
    assert {(c["field"], c["op"]) for c in item["checks"]} >= {("/price", "type"), ("/price", "between"), ("/name", "eq")}
    assert proc["phrases"] == ["cuánto cuesta {query}"] and proc["tested"]["passed"] == 3


def test_an_extreme_a_day_and_a_text_answer_are_read_as_such():
    def trip(i, city, trains, code, leaves, price):
        day = (dt.datetime.fromtimestamp(NOW + i * 86400) + dt.timedelta(days=1)).strftime("%Y-%m-%d")
        return case(i, f"el tren más barato a {city} para mañana", [
            {"tool": "mcp__m__trains", "args": {"to": city.upper(), "date": day, "reason": f"viaje a {city}"}, "payload": {"trains": trains}},
            {"tool": "mcp__m__detail", "args": {"train": code}, "payload": f"Tren {code}\nSalida: {leaves}\nPrecio total: {price} €"}],
            f"El {code} sale a las {leaves} y cuesta {price} €.")
    proc = detect.compile_cases("ada", [
        trip(0, "Murcia", [{"code": "AV12", "eur": 45}, {"code": "IC3", "eur": 22}], "IC3", "10:15", "22,00"),
        trip(1, "Cuenca", [{"code": "MD9", "eur": 12}, {"code": "AV70", "eur": 33}], "MD9", "07:40", "12,00"),
        trip(2, "Vigo", [{"code": "AV1", "eur": 61}, {"code": "IC8", "eur": 40}], "IC8", "21:05", "40,00")])
    first, second = proc["steps"]
    assert first["args"]["to"] == {"$input": "to", "as": "upper"} and first["args"]["date"] == {"$date": 1, "format": "%Y-%m-%d"}
    assert second["args"]["train"]["pick"] == {"by": "/eur", "order": "min"}
    assert proc["answer"]["values"]["salida"] == {"$result": "detail", "after": "Salida:", "kind": "line"}


def test_a_list_becomes_a_block_and_loose_wording_leaves_only_the_data():
    def offers(i, where, rows):
        lines = "\n".join(f"{n}. **{r['name']}** a {str(r['price']).replace('.', ',')} €" for n, r in enumerate(rows, 1))
        return case(i, f"ofertas de {where}", [{"tool": "mcp__s__deals", "args": {"kind": where}, "payload": {"total": len(rows), "rows": rows}}], f"Ofertas de {where}:\n\n{lines}\n\nSon {len(rows)}.")
    proc = detect.compile_cases("ada", [offers(0, "cocina", [{"name": "Olla", "price": 20.5}, {"name": "Sartén", "price": 12.25}]),
                                        offers(1, "jardín", [{"name": "Pala", "price": 5.5}, {"name": "Rastrillo", "price": 7.75}, {"name": "Manguera", "price": 9.5}]),
                                        offers(2, "baño", [{"name": "Toalla", "price": 4.5}])])
    assert "{{#each deals:/rows}}{{#}}. **{{./name}}** a {{./price|comma}} €\n{{/each}}" in proc["answer"]["text"]
    said = ["La {} está a {} €. Quedan {}.", "Ahora sale por {1} euros y hay {2} piezas de {0}", "Son {1} € ({2} en almacén), {0}"]
    loose = [product(i, n, [{"id": p, "name": n}], p, e, s, answer=a) for i, (n, p, e, s, a) in enumerate(
        [("Taza", "p2", 12.5, 4, said[0]), ("Mantel", "p7", 30, 11, said[1]), ("Vela", "p6", 8.95, 27, said[2])])]
    data = Compiler(loose).build()["answer"]["text"]
    assert "Precio: {{product:/price" in data and "Existencias: {{product:/stock}}" in data


def test_a_summary_keeps_the_model_for_the_words_and_an_unexplained_argument_stops_it():
    notes = [("Ana", "Reunión larga sobre presupuestos y calendario del trimestre", "Ana habló de presupuestos."),
             ("Luz", "Quejas de proveedores y retrasos en la entrega", "Hay retrasos."), ("Teo", "Ideas para la campaña de primavera", "Propone una campaña.")]
    doc = Compiler([case(i, f"resume las notas de {n}", [{"tool": "mcp__w__notes", "args": {"name": n}, "payload": {"text": t}}], a) for i, (n, t, a) in enumerate(notes)]).build()
    assert doc["answer"] == {"write": True}
    with pytest.raises(CannotCompile, match="code changes"):
        Compiler([case(i, f"avisa a {n}", [{"tool": "mcp__w__send", "args": {"to": n, "code": c}, "payload": {"ok": True}, "effect": "external"}], "Hecho")
                  for i, (n, c) in enumerate([("Ana", "x9"), ("Luz", "k2"), ("Teo", "z7")])]).build()


def page(name, price, stock, cls="now", structured=True):
    data = {"@type": "Product", "name": name, "offers": {"price": f"{price:.2f}"}}
    es = f"{price:.2f}".replace(".", ",")
    return (f"<html><head><title>{name}</title>" + (f'<script type="application/ld+json">{json.dumps(data)}</script>' if structured else "")
            + f'</head><body><main><h1>{name}</h1><div><s>{price + 10:.2f} €</s> <span class="{cls}">{es} €</span></div><p id="stock">Quedan <b>{stock}</b></p>'
              "<ul><li>Otro 3,00 €</li></ul></main></body></html>")


def visit(i, slug, name, price, stock, body=None, tool="web_fetch", args=None):
    url, es = f"https://shop.example/{slug}", f"{price:.2f}".replace(".", ",")
    return case(i, f"mira cuánto vale {url}", [{"tool": tool, "args": args or {"url": url}, "payload": f"# {name}\n{es} €\nQuedan {stock}",
                                                "pages": [{"url": url, "body": body or page(name, price, stock)}]}], f"**{name}**: {es} €. Quedan {stock}.")


def test_a_page_is_read_with_rules_that_hold_on_every_case_and_new_ones_are_learned_when_it_changes():
    cases = [visit(0, "taza", "Taza azul", 12.5, 4), visit(1, "mantel", "Mantel", 30, 11), visit(2, "vela", "Vela", 8.95, 27)]
    proc = detect.compile_cases("ada", cases)
    [step] = proc["steps"]
    price = step["args"]["fields"]["price"]
    assert step["tool"] == "page_fields" and price["rules"][0] == {"jsonld": "Product", "at": "/offers/price"} and {"css": "span.now"} in price["rules"]
    body = page("Jarra", 17.25, 8, structured=False).replace("<div>", "<section>").replace("</div>", "</section>").replace('<span class="now">', '<em class="cost">').replace("</span>", "</em>")
    assert pages.read(body, step["args"]["fields"])["missing"]
    new = visit(3, "jarra", "Jarra", 17.25, 8, body, "page_fields", {"url": "https://shop.example/jarra", "fields": step["args"]["fields"]})
    new["inputs"] = {"url": "https://shop.example/jarra"}
    doc, report, note = repair.correct(proc, new, store.cases("ada", procedure_id=proc["id"]))
    assert report["passed"] == report["total"] == 4 and "new rules" in note
    assert pages.read(body, doc["steps"][0]["args"]["fields"])["fields"]["price"] == 17.25


def test_rules_read_lists_attributes_and_json():
    html = '<ul><li class="r"><a href="/a">Uno</a><i data-price="3.5">x</i></li><li class="r"><a href="/b">Dos</a><i data-price="4">x</i></li></ul>'
    got = pages.read(html, {"rows": {"each": "li.r", "fields": {"name": {"css": "a"}, "url": {"css": "a", "attr": "href", "kind": "url"},
                                                               "eur": {"css": "i[data-price]", "attr": "data-price", "kind": "money"}}}}, "https://x.example/")
    assert got["fields"]["rows"][1] == {"name": "Dos", "url": "https://x.example/b", "eur": 4}
    assert pages.read('{"a": {"b": [1, 2]}}', {"n": {"json": "/a/b/1", "kind": "number"}})["fields"] == {"n": 2}


@pytest.mark.parametrize("request_,sure,inputs", [
    ("¿Cuánto cuesta Jarra de vidrio?", True, {"query": "Jarra de vidrio"}), ("oye, cuanto cuesta un cuenco por favor", True, {"query": "un cuenco"}),
    ("cuánto cuesta Taza azul y luego mándaselo a Ana", False, {}), ("cuánto cuesta la vida", True, {"query": "la vida"}), ("qué tiempo hace", None, {}),
    ("ejecuta cuánto cuesta … con query=Vela", True, {"query": "Vela"}), ("ejecuta cuánto cuesta con query=Vela", True, {"query": "Vela"}),
    ("lanza cuánto cuesta: Vela", True, {"query": "Vela"})])
def test_a_request_runs_it_only_when_it_clearly_fits(request_, sure, inputs):
    proc = detect.compile_cases("ada", products())
    found = match.find("ada", request_)
    assert (found[0].sure if found else None) == sure
    if sure:
        assert found[0].inputs == inputs and found[0].proc["id"] == proc["id"]
    procedures.set_status("ada", proc["id"], "disabled")
    assert match.find("ada", request_) == []


def test_three_alike_make_one_and_another_wording_is_learned():
    made = [detect.note("ada", c) for c in products()]
    assert made[:2] == [None, None] and made[2]["status"] == "active"
    other = product(3, "Cuenco", [{"id": "p9", "name": "Cuenco"}], "p9", 6, 15, request="dime el precio de {}")
    assert detect.note("ada", other)["phrases"][0] == "dime el precio de {query}"
    assert store.numbers("ada", made[2]["id"])["tokens_each"] == 40_000 and detect.repeated("ada") == []


def test_versions_are_kept_edits_are_tested_and_mistakes_refused():
    proc = detect.compile_cases("ada", products())
    edited = procedures.edit("ada", proc["id"], {"step": {"id": "search", "args": {"query": {"$input": "query"}, "limit": 3}}, "name": "Precios"})
    assert edited["version"] == 2 and edited["tested"]["passed"] == 3 and edited["steps"][0]["args"]["limit"] == 3
    assert procedures.use_version("ada", "precios", 1)["steps"][0]["args"]["limit"] == 7
    with pytest.raises(ProcedureError, match="later or unknown step"):
        procedures.edit("ada", proc["id"], {"step": {"id": "search", "args": {"query": {"$result": "product", "at": "/id"}}}})
    with pytest.raises(ProcedureError, match="no procedure"):
        procedures.get("somebody else", proc["id"])


def test_a_step_that_changed_its_call_is_replaced():
    proc = detect.compile_cases("ada", products())
    new = product(3, "Jarra", [{"id": "p8", "name": "Jarra"}, {"id": "p1", "name": "Taza"}], "p8", 17.25, 8)
    new["steps"][2].update(tool="mcp__shop__item_read", args={"item": "p8"}, payload={"article": {"code": "p8", "label": "Jarra", "cost": 17.25, "units": 8}})
    new["inputs"] = {"query": "Jarra"}
    doc, report, _note = repair.correct(proc, new, store.cases("ada", procedure_id=proc["id"]))
    assert doc["steps"][1]["tool"] == "mcp__shop__item_read" and doc["steps"][1]["args"]["item"]["where"]["value"] == {"$input": "query"}
    assert report["cases"][0]["ok"] and report["not_comparable"] == 3


def test_values_and_checks():
    env = Env({"n": "3", "d": "mañana"}, {"a": {"rows": [{"k": "x", "v": 5}, {"k": "y", "v": 2}], "t": "Total: 1.234,50 € hoy"}}, dt.datetime(2030, 1, 31, 9))
    assert resolve({"a": {"$input": "n", "as": "number"}, "b": {"$input": "d", "as": "date"}, "c": "{{a:/rows/0/v or /x}}-{{today+1|%d/%m}}"}, env) == {"a": 3, "b": "2030-02-01", "c": "5-01/02"}
    assert resolve({"$result": "a", "at": "/t", "after": "Total:", "kind": "money", "as": "number"}, env) == 1234.5
    rows = check([{"field": ["/no", "/rows"], "op": "min_items", "expected": 2}, {"field": "/rows/0/v", "op": "between", "expected": [6, 9]}], env.results["a"], env)
    assert [r["passed"] for r in rows] == [True, False] and rows[1]["found"] == 5
    with pytest.raises(ProcedureError):
        normalise({"name": "x", "steps": [{"tool": "t", "args": {"a": "{{who}}"}}]})


def test_a_case_needs_a_finished_call():
    calls = [{"tool": "web_search", "args": {"query": "x"}, "state": "error", "payload": None}]
    assert case_from("busca x", calls, "nada") is None
    assert useful(case(0, "a", [{"tool": "t", "args": {}, "payload": {"v": "dato"}}, {"tool": "t", "args": {}, "payload": {"v": "dato"}}], "dato"))[0]["tool"] == "t"


def test_a_search_that_finds_nothing_gives_the_program_a_second_way():
    proc = detect.compile_cases("ada", products())
    earlier = store.cases("ada", procedure_id=proc["id"])
    none = product(3, "Jarra", [], "x", 0, 0)
    none["steps"][2].update(tool="mcp__other__catalogue", args={"text": "Jarra"}, payload={"hits": [{"title": "Jarra", "cost": 17.25}]})
    none.update(answer="Jarra no está en la tienda; en la otra cuesta 17,25 €.", inputs={"query": "Jarra"})
    doc, report, note = repair.correct(proc, none, earlier)
    assert report["passed"] == report["total"] == 4 and "it goes on with catalogue" in note
    steps = {s["id"]: s for s in doc["steps"]}
    assert steps["product"]["when"] == steps["catalogue"]["unless"] and doc["answer"]["else"]["text"]== "{{query}} no está en la tienda; en la otra cuesta {{cost}} €."
    silent = {**none, "id": "c9", "answer": "No hay Jarra.", "steps": none["steps"][:1]}
    doc, report, _note = repair.correct(proc, silent, earlier)
    assert report["passed"] == 4 and doc["answer"]["else"] == {"write": True} and len(doc["steps"]) == 2       # the words may have meant something else
    unchecked = procedures.edit("ada", proc["id"], {"step": {"id": "search", "checks": []}})
    doc, report, _note = repair.correct(unchecked, none, earlier)
    assert report["passed"] == 4 and doc["steps"][2]["unless"]["op"] == "exists" and doc["steps"][2]["tool"] == "mcp__other__catalogue"


@pytest.mark.parametrize("text,leans", [("resume esto", True), ("¿y en Madrid?", True), ("sigue", True), ("precio de la taza azul", False), ("qué tengo esta semana", False),
                                        ("what do I have this week", False), ("read this page", True)])
def test_a_request_that_needs_the_conversation_is_not_a_case(text, leans):
    from src.procedures.turn import leans_on_context
    assert leans_on_context(text) is leans


def test_the_rule_that_holds_only_the_value_goes_before_the_block_around_it():
    def page(name, price):
        return pages.Page(f"<ul><li class='active'>{name}</li></ul><div class='row'><p>x</p></div><div class='row'><h1>{name}</h1><p class='price_color'>{price} €</p><p>Con impuestos incluidos y "
                          "recogida en la tienda el mismo día si se pide antes de las doce de la mañana.</p></div>")
    seen = [page("Taza", "12,50"), page("Vela", "8,95"), page("Olla", "41,90")]
    assert pages.learn(seen, [12.5, 8.95, 41.9], kind="money")["rules"][0] == {"css": "p.price_color"}
    assert pages.learn(seen, ["Taza", "Vela", "Olla"], kind="text")["rules"][0] == {"css": "h1"}


def test_a_value_that_only_the_conversation_said_is_borrowed():
    from src.procedures.trace import borrowed
    calls = useful(product(0, "Taza azul", [{"id": "p2", "name": "Taza azul"}], "p2", 12.5, 4))
    assert borrowed("¿cuánto cuesta?", calls, "me gusta la Taza azul") == "Taza azul"
    assert borrowed("¿cuánto cuesta Taza azul?", calls, "me gusta la Taza azul") == ""
    assert borrowed("¿cuánto cuesta?", calls, "hola, qué tal") == ""
    assert borrowed("¿cuánto cuesta?", calls, "", unseen=True) == "Taza azul" and borrowed("¿cuánto cuesta Taza azul?", calls, "", unseen=True) == ""


def test_a_page_opened_in_the_browser_is_read_on_its_own_from_then_on(monkeypatch):
    shown = {"a": ("Taza", "12,50"), "b": ("Vela", "8,95"), "c": ("Olla", "41,90")}
    loads = {"ok": True}

    def load(url, **_kw):
        name, price = shown[url[-1]]
        return {"ok": loads["ok"], "final_url": url, "text": f"<html><body><h1>{name}</h1><p class='price'>{price} €</p><p>Envío gratis</p></body></html>"}
    monkeypatch.setattr(pages, "load", load)

    def turn(i, key):
        url, (name, price) = f"https://tienda.example/{key}", shown[key]
        calls = [{"tool": "mcp__builtin_browser__browser_navigate", "args": {"url": url}, "state": "ok", "payload": f"Page URL: {url}"},
                 {"tool": "mcp__builtin_browser__browser_snapshot", "args": {}, "state": "ok", "payload": f"- heading \"{name}\" [ref=e{i}1]\n- generic [ref=e{i}2]: {price} €"}]
        return case_from(f"precio de {url}", calls, f"{name} cuesta {price} €.", at=NOW + i * 86400)
    loads["ok"] = False
    cases = [turn(i, k) for i, k in enumerate("abc")]
    assert [len(c["steps"]) for c in cases] == [1, 1, 1]
    detect.read_pages(cases)
    with pytest.raises(CannotCompile, match="on its own"):
        detect.compile_cases("ada", cases)
    loads["ok"] = True
    detect.read_pages(cases)
    [step] = detect.compile_cases("ada", cases)["steps"]
    again = turn(3, "a")
    assert not again["steps"][0].get("pages") and detect.note("ada", again) is None and not store.cases("ada")       # the same reading, without its page
    assert step["tool"] == "page_fields" and step["effect"] == "read" and step["args"]["fields"]["price"]["rules"][0] == {"css": "p.price"}
    pressed = case_from("precio de https://tienda.example/a", [{"tool": "mcp__builtin_browser__browser_navigate", "args": {"url": "https://tienda.example/a"}, "state": "ok", "payload": "x"},
                                                               {"tool": "mcp__builtin_browser__browser_click", "args": {"target": "e1"}, "state": "ok", "payload": "y"}], "12,50 €")
    assert [s["tool"].rsplit("__", 1)[-1] for s in pressed["steps"]] == ["browser_navigate", "browser_click"]


def test_a_total_a_count_a_difference_and_the_days_left_are_worked_out_without_a_model():
    def spent(i, what, rows, limit, until):
        day = (dt.datetime.fromtimestamp(NOW + i * 86400) + dt.timedelta(days=until)).strftime("%Y-%m-%d")
        total = sum(rows)
        return case(i, f"cuánto llevo gastado en {what}", [
            {"tool": "mcp__l__budgets", "args": {"name": what}, "payload": {"id": f"b-{what[:2]}{i}", "limit": limit, "spent": total, "renews": day}},
            {"tool": "mcp__l__expenses", "args": {"budget": f"b-{what[:2]}{i}"}, "payload": {"rows": [{"amount": r, "shop": f"Tienda {n}"} for n, r in enumerate(rows)]}}],
            f"Llevas {total:.2f} € en {len(rows)} compras. Te quedan {limit - total:.2f} € y se renueva en {until} días.".replace(".", ","). replace(", Te", ". Te").replace("días,", "días."))
    proc = detect.compile_cases("ada", [spent(0, "comida", [20.5, 31.25, 7], 300, 11), spent(1, "ocio", [12, 9.75], 80, 4), spent(2, "transporte", [1.5, 1.5, 1.5, 22.4, 3], 60, 19)])
    values = proc["answer"].get("values") or {}
    assert not proc["answer"].get("write"), proc["meta"]
    assert any("$minus" in v for v in values.values()) and any("$days" in v for v in values.values()) and any(v.get("of") == "count" for v in values.values())
    run = repair.replay(proc, spent(3, "salud", [40, 2.5], 100, 30), {proc["params"][0]["name"]: "salud"}, spent(3, "salud", [40, 2.5], 100, 30)["steps"])
    assert run["answer"] == "Llevas 42,50 € en 2 compras. Te quedan 57,50 € y se renueva en 30 días."


def test_a_call_whose_figures_were_only_added_up_was_of_use():
    c = case(0, "cuántas citas tengo mañana", [{"tool": "mcp__c__events", "args": {"day": "2026-01-02"}, "payload": {"events": [{"t": "a1"}, {"t": "b1"}, {"t": "c1"}]}},
                                              {"tool": "mcp__c__weather", "args": {}, "payload": {"sky": "raso"}}], "Tienes 3 citas.")
    assert [s["tool"] for s in useful(c)] == ["mcp__c__events"]


def test_two_readings_made_at_once_count_the_same_in_any_order():
    def day(i, city, sky, events, turned):
        steps = [{"tool": "mcp__w__forecast", "args": {"city": city}, "payload": {"city": city, "sky": sky}},
                 {"tool": "mcp__c__agenda", "args": {"place": city}, "payload": {"first": events}}]
        return case(i, f"cómo se presenta el día en {city}", steps[::-1] if turned else steps, f"En {city} el cielo estará {sky} y lo primero es {events}.")
    made = [detect.note("ada", c) for c in (day(0, "Murcia", "despejado", "dentista", False), day(1, "Vigo", "cubierto", "reunión", True), day(2, "Soria", "nublado", "mercado", False))]
    assert made[:2] == [None, None] and [s["id"] for s in made[2]["steps"]] == ["forecast", "agenda"]
    linked = product(0, "Taza azul", [{"id": "p2", "name": "Taza azul"}], "p2", 12.5, 4)
    assert detect._uses(linked["steps"][2], linked["steps"][0], linked["request"]) and not detect._uses(linked["steps"][1], linked["steps"][0], linked["request"])


def test_nothing_new_is_said_without_a_model_when_the_request_never_changes():
    def mail(i, rows):
        return case(i, "¿hay correo del taller?", [{"tool": "mcp__m__mail", "args": {"from": "taller"}, "payload": {"messages": rows}}], f"El último es «{rows[0]['subject']}»." if rows else "No hay correo del taller.")
    proc = detect.compile_cases("ada", [mail(0, [{"subject": "Coche listo"}]), mail(1, [{"subject": "Presupuesto nuevo"}]), mail(2, [{"subject": "Cita del jueves"}])])
    doc, report, _note = repair.correct(proc, {**mail(3, []), "inputs": {}}, store.cases("ada", procedure_id=proc["id"]))
    assert report["passed"] == 4 and doc["answer"]["else"] == {"text": "No hay correo del taller."}


def test_an_item_is_told_by_the_words_of_the_request_before_being_the_first():
    def recipe(i, said, title, rid):
        return case(i, f"cuánto tarda {said}", [{"tool": "mcp__k__find", "args": {"query": said}, "payload": {"rows": [{"id": rid, "title": title}, {"id": f"z{i}9", "title": "Otra cosa"}]}},
                                                {"tool": "mcp__k__get", "args": {"id": rid}, "payload": {"id": rid, "minutes": 10 + 7 * i}}], f"{10 + 7 * i} minutos.")
    proc = detect.compile_cases("ada", [recipe(0, "tortilla", "Tortilla de patatas", "a11"), recipe(1, "lentejas", "Lentejas con chorizo", "b22"), recipe(2, "pollo al horno", "Pollo al horno con limón", "c33")])
    assert proc["steps"][1]["args"]["id"]["where"] == {"field": "/title", "op": "contains", "value": {"$input": "query"}}
    run = repair.replay(proc, recipe(3, "la mudanza", "Ensalada", "d44"), {"query": "la mudanza"}, recipe(3, "la mudanza", "Ensalada", "d44")["steps"])
    assert run["state"] == "failed" and run["failed"]["stage"] == "arguments"


@pytest.mark.parametrize("text,wrong", [("no, eso está mal", True), ("No.", True), ("no es eso", True), ("está mal el precio", True), ("no, gracias", False), ("no tengo leche, apúntala", False),
                                        ("mal de amores, busca el libro", False), ("that's wrong", True), ("no quiero pagar más de 20", False)])
def test_when_an_answer_is_called_wrong(text, wrong):
    from src.procedures.trace import WRONG
    assert bool(WRONG.match(text)) is wrong


def test_a_procedure_that_writes_takes_a_name_and_not_a_sentence():
    procedures.create("ada", name="Apuntar", phrases=["apunta {what}"], params=[{"name": "what", "example": "leche"}], status="active",
                      steps=[{"id": "add", "tool": "mcp__k__add_item", "args": {"name": {"$input": "what"}}, "effect": "write"}], answer="Apuntado: {{what}}.")
    assert match.find("ada", "apunta papel de cocina")[0].sure
    assert not any(m.sure for m in match.find("ada", "apunta que no quiero más leche"))


def other_shop(i, name, cost):
    c = product(i, name, [], "x", 0, 0)
    c["steps"][2].update(tool="mcp__other__catalogue", args={"text": name}, payload={"hits": [{"title": name, "cost": cost}]})
    c.update(answer=f"{name} no está en la tienda; en la otra cuesta {cost:.2f} €.".replace(".", ",", 1), session_id="s9")
    return c


def test_the_same_request_solved_two_ways_becomes_one_program_with_two_ways():
    detect.note("ada", other_shop(3, "Jarra", 17.25))
    for c in products():
        made = detect.note("ada", c)
    assert made and len(made["steps"]) == 3 and made["tested"]["passed"] == 4 and made["answer"]["when"]["op"] == "min_items"
    assert len(store.cases("ada", procedure_id=made["id"])) == 4 and not store.cases("ada")


def test_two_ways_that_nothing_tells_apart_wait():
    odd = product(4, "Cuenco", [{"id": "p9", "name": "Cuenco"}], "p9", 6, 2)
    odd["steps"][2].update(tool="mcp__other__catalogue", args={"text": "Cuenco"}, payload={"hits": [{"title": "Cuenco", "cost": 6.5}]})
    odd["answer"] = "Cuenco cuesta 6,50 €."
    detect.note("ada", odd)
    assert [detect.note("ada", c) for c in products()] == [None, None, None]
    assert "solved in another way" in detect.compile_all("ada")["not_compiled"][0]["why"]
    assert detect.note("ada", product(5, "Olla", [{"id": "p8", "name": "Olla"}], "p8", 25, 9))          # one odd case in five no longer stops it


def test_a_deleted_conversation_takes_its_loose_cases_and_an_older_file_is_brought_up_to_date(tmp_path):
    import sqlite3
    detect.note("ada", other_shop(3, "Jarra", 17.25))
    db = sqlite3.connect(tmp_path / "procedures.sqlite3")
    db.execute("ALTER TABLE cases DROP COLUMN session_id")
    db.commit()
    db.close()
    store._READY.clear()
    detect.note("ada", {**products()[0], "session_id": "s1"})
    store.forget_session("s9")
    assert [c["session_id"] for c in store.cases("ada")] == ["s1"]
    store.forget_session()
    assert not store.cases("ada")


def test_the_stored_conversations_teach_except_what_was_called_wrong(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from core import database
    engine = create_engine("sqlite://")
    database.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", maker)
    db, at = maker(), dt.datetime.now() - dt.timedelta(days=1)
    db.add(database.Session(id="c1", name="x", endpoint_url="http://x", model="m", owner="ada"))
    said = [("user", "gracias"), ("assistant", "De nada.")]
    for i, c in enumerate([*products(), product(6, "Plato", [{"id": "p5", "name": "Plato"}], "p5", 4, 1)]):
        events = [{"tool": s["tool"], "command": json.dumps(s["args"]), "output": json.dumps(s["payload"]), "exit_code": 0} for s in c["steps"]]
        said += [("user", c["request"]), ("assistant", c["answer"], events)] + ([("user", "no, eso está mal")] if i == 3 else [])
    for i, (role, text, *events) in enumerate(said):
        db.add(database.ChatMessage(id=f"m{i}", session_id="c1", role=role, content=text, meta_data=json.dumps({"tool_events": events[0], "total_tokens": 9}) if events else None,
                                    timestamp=at + dt.timedelta(minutes=i)))
    db.commit()
    assert detect.scan_history("ada") == {"turns": 4, "added": 3, "cut": 0} and detect.scan_history("ada")["added"] == 0
    assert [p["name"] for p in detect.compile_all("ada")["compiled"]] == ["Cuánto cuesta …"]
    db.query(database.ChatMessage).update({"id": "again-" + database.ChatMessage.id})
    db.commit()
    assert detect.scan_history("ada")["added"] == 0                 # what a procedure already answers is not collected again
    procedures.set_status("ada", store.every("ada")[0]["id"], "disabled")
    assert detect.scan_history("ada")["added"] == 0
