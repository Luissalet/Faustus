"""A demonstration read by rules: which values belong to the case, which steps are a tool of the app and what is left to ask."""
from __future__ import annotations

import asyncio
import json

import pytest

from src import procedures
from src.teach_mode import lessons, naming, persistence, understand

APP = "gestoria-prueba"
TOOLS = [
    {"name": "invoices_list", "call": "mcp__gestoria__invoices_list", "description": "List the invoices.", "read_only": True, "input_schema": {"type": "object", "properties": {}}},
    {"name": "invoice_add", "call": "mcp__gestoria__invoice_add", "description": "Register an invoice with its supplier and due date.", "read_only": False,
     "input_schema": {"type": "object", "required": ["supplier", "concept"], "properties": {
         "supplier": {"type": "string"}, "concept": {"type": "string"}, "amount": {"type": "number"}, "due": {"type": "string", "description": "Due date, YYYY-MM-DD"},
         "direct_debit": {"type": "boolean"}, "notes": {"type": "string"}}}},
    {"name": "invoice_delete", "call": "mcp__gestoria__invoice_delete", "description": "Delete an invoice.", "read_only": False,
     "input_schema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}}},
    {"name": "supplier_add", "call": "mcp__gestoria__supplier_add", "description": "Add a supplier.", "read_only": False,
     "input_schema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "notes": {"type": "string"}}}},
]
FORM = ["Nueva factura"]


def step(n, action, name="", role="textbox", *, page="gestoria", **more):
    origin = {"gestoria": "http://127.0.0.1:21191", "correo": "http://127.0.0.1:21192"}[page]
    out = {"n": n, "at": float(n), "action": action, "commit": False, "seen": {}, "shots": {},
           "window": {"title": page.title(), "origin": origin, "path": "/", **({"service": APP} if page == "gestoria" else {})}, **more}
    if name:
        out["target"] = {"role": role, "name": name, **(more.pop("target", {}))}
        out["target"].setdefault("in", FORM if role != "button" or name == "Guardar" else [])
    return out


def invoice(*, said=(), supplier="Eléctrica Norte", amount="45,20", day="2026-12-31", extra=()):
    sent = {"proveedor": supplier, "concepto": "Luz diciembre", "importe": float(amount.replace(",", ".")), "vence": day, "domiciliada": True}
    return {"id": "demo-20261221-230000-abcd", "title": "Apuntar una factura", "language": "es", "state": "done", "surface": "web", "started_at": "2026-12-21T23:00:00",
            "windows": [], "said": [{"at": 2, "text": t, "via": "voice"} for t in said], "steps": [
                *extra,
                step(1, "open", url="http://127.0.0.1:21191/", text="Facturas\n1  Eléctrica Norte  Luz noviembre  61,20 €\n2  Papelería Sol  Folios  18,50 €"),
                step(2, "click", "Nueva factura", "button", proof=["Guardar Cancelar", "Domiciliada"]),
                step(3, "select", "Proveedor", "combobox", value=supplier, options=["Elige…", "Eléctrica Norte", "Aguas del Sur", "Papelería Sol"]),
                step(4, "type", "Concepto", value="Luz diciembre"), step(5, "type", "Importe", value=amount), step(6, "type", "Vence", value=day),
                step(7, "check", "Domiciliada", "checkbox"),
                step(8, "click", "Guardar", "button", commit=True, proof=["Nueva factura Factura 3 guardada"],
                     requests=[{"method": "POST", "url": "http://127.0.0.1:21191/api/invoices", "status": 201, "sent": sent, "answer": {"id": 3}}]),
                step(9, "click", "Buscar", "button", idle=True)]}


def kinds(plan):
    return {v["label"]: v["kind"] for v in plan["values"]}


def test_on_screen_the_values_of_the_case_become_parameters():
    plan = understand.build(invoice(said=["la casilla va siempre marcada, el importe cambia"]), tools={})
    assert kinds(plan) == {"Proveedor": "param", "Concepto": "param", "Importe": "param", "Vence": "param", "Domiciliada": "constant"}
    assert {p["name"]: (p["type"], p["example"]) for p in plan["params"]} == {
        "proveedor": ("text", "Eléctrica Norte"), "concepto": ("text", "Luz diciembre"), "importe": ("number", 45.2), "vence": ("date", "2026-12-31")}
    assert plan["params"][0]["choices"][1:3] == ["Eléctrica Norte", "Aguas del Sur"]
    by_id = {s["id"]: s for s in plan["steps"]}
    amount = next(s for s in plan["steps"] if s["args"].get("target", {}).get("name") == "Importe")
    assert amount["args"]["value"] == {"$input": "importe", "as": "dec2_comma"} and amount["rehearse"]["tool"].endswith("demo_try")
    save = plan["steps"][-1]
    assert save["args"]["commit"] and save["args"]["expect"] == [{"text": "guardada"}] and len(plan["steps"]) == 8 and plan["dropped"][0]["n"] == 9
    assert plan["steps"][0]["args"]["first"] is True and not any(s["args"].get("first") for s in plan["steps"][1:]) and by_id
    procedures.normalise({k: plan[k] for k in ("name", "intent", "phrases", "params", "steps", "answer")}) if hasattr(procedures, "normalise") else None
    from src.procedures.program import normalise
    normalise({k: plan[k] for k in ("name", "intent", "phrases", "params", "steps", "answer")})
    assert not plan["questions"]


def test_the_app_s_own_tool_replaces_the_presses():
    plan = understand.build(invoice(), tools={APP: TOOLS})
    assert [s["tool"] for s in plan["steps"]] == ["mcp__gestoria__invoice_add"]
    assert plan["steps"][0]["args"] == {"supplier": {"$input": "proveedor"}, "concept": {"$input": "concepto"}, "amount": {"$input": "importe"},
                                        "due": {"$input": "vence", "as": "date"}, "direct_debit": True}
    assert plan["replaced"][0]["tool"] == "invoice_add" and plan["from"][plan["steps"][0]["id"]] == list(range(1, 9)) and not plan["questions"]


def test_a_tool_that_would_lose_something_is_asked_about():
    poorer = [t for t in TOOLS if t["name"] != "invoice_add"] + [{**TOOLS[1], "input_schema": {**TOOLS[1]["input_schema"], "properties": {
        k: v for k, v in TOOLS[1]["input_schema"]["properties"].items() if k != "amount"}}}]
    plan = understand.build(invoice(), tools={APP: poorer})
    question = plan["questions"][0]
    assert "Importe" in question["question"] and question["options"] == ["Repite los pasos en la pantalla", "invoice_add"] and len(plan["steps"]) == 8
    again = understand.build(invoice(), tools={APP: poorer}, answers={question["id"]: "invoice_add"})
    assert [s["tool"] for s in again["steps"]] == ["mcp__gestoria__invoice_add"] and not again["questions"]


def test_the_family_s_pages_name_their_tool_themselves():
    kinds_of = {"type": "string", "enum": ["payment", "renewal", "itv"]}
    tools = [{"name": "deadline_add", "call": "mcp__k__deadline_add", "description": "", "read_only": False, "input_schema": {"type": "object", "required": ["title", "reason"], "properties": {
        "title": {"type": "string"}, "date": {"type": "string"}, "kind": kinds_of, "remind": {"type": "array"}, "reason": {"type": "string"}}}},
        {"name": "deadline_update", "call": "mcp__k__deadline_update", "description": "", "read_only": False, "input_schema": {"type": "object", "required": ["id"], "properties": {
            "id": {"type": "string"}, "done": {"type": "boolean"}}}}]
    demo = invoice()
    demo["steps"] = [step(1, "type", "Título", value="Seguro"), step(2, "type", "Fecha", value="2027-02-10"),
                     step(3, "select", "Tipo", "combobox", value="Renovación", option="renewal", options=["Pago", "Renovación", "ITV"], codes=["payment", "renewal", "itv"]),
                     step(4, "click", "Guardar", "button", commit=True, requests=[{"method": "POST", "url": "http://127.0.0.1:1/api/ui/call", "status": 200, "sent": {
                         "name": "deadline_add", "arguments": {"title": "Seguro", "date": "2027-02-10", "kind": "renewal", "notes": ""}}}])]
    plan = understand.build(demo, tools={APP: tools})
    add = plan["steps"][0]
    assert add["args"] == {"title": {"$input": "titulo"}, "date": {"$input": "fecha", "as": "date"}, "kind": {"$input": "tipo"}, "reason": "Procedimiento «Apuntar una factura»"}
    kind = plan["params"][2]
    assert kind["choices"] == ["payment", "renewal", "itv"] and kind["example"] == "renewal" and "renewal = Renovación" in kind["description"]
    demo["steps"].insert(3, step(5, "type", "Avisos", value="30, 7"))
    demo["steps"][-1]["requests"][0]["sent"]["arguments"]["remind"] = [30, 7]
    asked = understand.build(demo, tools={APP: tools})
    assert "Avisos" in asked["questions"][0]["question"]
    fixed = understand.build(demo, tools={APP: tools}, choices={"avisos": "constant"})
    assert fixed["steps"][0]["args"]["remind"] == [30, 7] and not fixed["questions"]


def test_the_id_of_one_record_is_never_repeated_blindly():
    tools = [{"name": "deadline_update", "call": "mcp__k__deadline_update", "description": "", "read_only": False, "input_schema": {"type": "object", "required": ["deadline"], "properties": {
        "deadline": {"type": "string"}, "state": {"type": "string"}}}}, TOOLS[0]]
    press = step(2, "click", "Hecho", "button", commit=True, requests=[{"method": "POST", "url": "http://127.0.0.1:1/api/ui/call", "status": 200,
                 "sent": {"name": "deadline_update", "arguments": {"deadline": "t_adbpng40py71", "state": "done"}}}])
    press["target"].update({"row": ["ITV de la moto", "lun 1 mar 2027"]})
    demo = {**invoice(), "steps": [step(1, "open", url="http://127.0.0.1:1/"), press]}
    screen = understand.build(demo, tools={APP: tools})["steps"]
    assert [s["tool"] for s in screen] == ["demo_act", "demo_act"] and screen[1]["args"]["target"]["row"] == [{"$input": "cual"}]
    look = {"2": {"tool": "invoices_list", "in": "/items", "field": "/title", "value": "ITV de la moto", "at": "/id"}}
    plan = understand.build(demo, tools={APP: tools}, lookups=look)
    assert plan["steps"][1]["args"] == {"state": "done", "deadline": {"$result": "buscar", "in": "/items", "at": "/id", "where": {"field": "/title", "op": "eq", "value": {"$input": "cual"}}}}


def test_a_second_demonstration_settles_what_changes():
    first, second = invoice(), invoice(supplier="Aguas del Sur", amount="33,10")
    plan = understand.build(first, tools={}, others=[second])
    assert kinds(plan) == {"Proveedor": "param", "Concepto": "constant", "Importe": "param", "Vence": "constant", "Domiciliada": "constant"}


def test_a_figure_copied_from_another_page_is_read_there():
    mail = [step(1, "open", page="correo", url="http://127.0.0.1:21192/ultima", text="Tu factura\nTotal a pagar  45,20 €\nFecha límite  2026-12-31")]
    demo = invoice(extra=mail)
    for n, s in enumerate(demo["steps"], 1):
        s["n"] = n
    plan = understand.build(demo, tools={APP: TOOLS})
    assert kinds(plan)["Importe"] == "read" and kinds(plan)["Vence"] == "read"
    opened, read, add = plan["steps"]
    assert opened["args"]["url"].endswith("/ultima") and read["args"]["action"] == "read" and read["effect"] == "read"
    assert add["args"]["amount"] == {"$result": read["id"], "at": "/text", "after": "Total a pagar", "kind": "number", "as": "number"}
    assert add["args"]["due"]["after"] == "Fecha límite"
    from src.procedures.program import Env, resolve
    env = Env({"proveedor": "x", "concepto": "y"}, {read["id"]: {"text": "Total a pagar  51,00 €\nFecha límite  2027-01-31"}})
    assert resolve(add["args"], env) == {"supplier": "x", "concept": "y", "amount": 51, "due": "2027-01-31", "direct_debit": True}


def test_a_row_is_found_by_what_the_person_would_say():
    press = step(2, "click", "Borrar", "button", commit=True, proof=["Factura borrada"], dialog={"text": "¿Borrar la factura 2?", "accept": True},
                 requests=[{"method": "DELETE", "url": "http://127.0.0.1:21191/api/invoices/2", "status": 200}])
    press["target"].update({"row": ["2", "Papelería Sol", "Folios"], "of": 2, "nth": 1})
    demo = {**invoice(), "title": "Borrar una factura", "steps": [step(1, "open", url="http://127.0.0.1:21191/"), press]}
    plan = understand.build(demo, tools={})
    assert plan["params"][0]["example"] == "Papelería Sol" and plan["phrases"] == ["Borra una factura: {cual}", "Borrar una factura: {cual}"]
    target = plan["steps"][1]["args"]["target"]
    assert target["row"] == [{"$input": "cual"}] and target["anchored"] and "nth" not in target and plan["steps"][1]["args"]["dialog"]["accept"]
    rows = {"items": [{"id": 1, "supplier": "Eléctrica Norte"}, {"id": 2, "supplier": "Papelería Sol"}]}
    look = understand.id_lookup("2", ["2", "Papelería Sol", "Folios"], [("invoices_list", rows)])
    plan = understand.build(demo, tools={APP: TOOLS}, lookups={"2": look})
    find, delete = plan["steps"]
    assert (find["tool"], delete["tool"]) == ("mcp__gestoria__invoices_list", "mcp__gestoria__invoice_delete")
    from src.procedures.program import Env, resolve
    assert resolve(delete["args"], Env({"cual": "eléctrica norte"}, {find["id"]: rows})) == {"id": 1}


def test_a_password_is_the_person_s_and_its_steps_are_optional():
    demo = invoice()
    demo["steps"][:0] = [step(1, "type", "Usuario", value="ana", target={"in": []}), {**step(2, "type", "Contraseña"), "secret": True}, step(3, "click", "Entrar", "button", seen={"title": "Facturas"})]
    for s in demo["steps"][:3]:
        s["window"]["path"] = "/login"
    for n, s in enumerate(demo["steps"], 1):
        s["n"] = n
    plan = understand.build(demo, tools={})
    login = plan["steps"][:3]
    assert all(s["args"]["optional"] for s in login) and login[1]["args"]["secret"] and "value" not in login[1]["args"]
    assert "Tr3s" not in json.dumps(plan) and "Contraseña" not in [p["description"] for p in plan["params"]]
    assert login[0]["args"]["value"] == "ana" and "usuario" not in [p["name"] for p in plan["params"]]       # who signs in is not a datum of the case


def test_when_nothing_changes_it_is_asked_once():
    demo = invoice(said=["esto es siempre igual"])
    demo["steps"] = [step(1, "open", url="http://127.0.0.1:21191/"), step(2, "click", "Guardar", "button", commit=True)]
    plan = understand.build(demo, tools={})
    assert [q["id"] for q in plan["questions"]] == ["same"]
    assert not understand.build(demo, tools={}, answers={"same": "No, siempre es igual"})["questions"]


def test_what_was_a_mistake_is_left_out():
    demo = invoice()
    demo["steps"].insert(1, step(20, "click", "Ayuda", "button", said=["me he equivocado"]))
    plan = understand.build(demo, tools={})
    assert {"n": 20, "why": "Dijiste que no contaba"} in plan["dropped"] and "Ayuda" not in json.dumps(plan["steps"], ensure_ascii=False)


def test_the_model_only_names_and_settles():
    plan = understand.build(invoice(), tools={})
    raw = json.dumps({"name": "Apuntar factura", "intent": "Deja una factura apuntada", "phrases": ["apunta la factura de {proveedor}", "usa {inventado}"],
                      "values": [{"n": 4, "changes": False, "why": ""}, {"n": 7, "changes": False, "why": ""}]})
    said = naming.checked(raw, plan, {3, 4, 5, 6})
    assert said["phrases"] == ["apunta la factura de {proveedor}"] and said["values"] == {"4": "constant"}


def test_another_case_is_not_the_demonstrated_one():
    demo = invoice()
    case = understand.another_case(understand.build(demo, tools={})["params"], demo)
    assert case["proveedor"] in ("Aguas del Sur", "Papelería Sol") and case["concepto"] == "Luz noviembre" and case["importe"] != 45.2 and case["vence"] == "2027-01-28"


@pytest.fixture
def family(tmp_path, monkeypatch):
    """Baird and the app answered by hand: what each tool was asked stays in ``asked``."""
    monkeypatch.setattr(persistence, "_path_override", str(tmp_path / "teach.db"))
    monkeypatch.setattr(persistence, "_store", None)
    from src.procedures import store
    monkeypatch.setattr(store, "DATA_DIR", str(tmp_path), raising=False)
    if hasattr(store, "use_path"):
        store.use_path(str(tmp_path / "procedures.db"))
    asked = []

    async def call(tool, args):
        name = tool.get("name") or tool["call"].rsplit("__", 1)[-1]
        asked.append((name, dict(args)))
        return (invoice() if name == "demo_get" else {"ok": True}), []

    async def tools_of(service):
        return TOOLS if service == APP else []
    monkeypatch.setattr(lessons, "call", call)
    monkeypatch.setattr(lessons, "tools_of", tools_of)

    async def nobody(*_args, **_more):
        return {}
    monkeypatch.setattr(naming, "suggest", nobody)
    yield asked
    if hasattr(store, "use_path"):
        store.use_path(None)


def test_a_lesson_goes_from_the_demonstration_to_a_procedure_with_a_name(family):
    async def go():
        lesson = await lessons.learn("luis")
        assert lesson["state"] == "ready" and lesson["pairs"][0]["tool"] == "mcp__gestoria__invoice_add" and len(lesson["pairs"][0]["did"]) == 8
        tried = await lessons.rehearse("luis", lesson["id"])
        assert tried["state"] == "tried" and tried["pairs"][0]["tried"]["state"] == "would"
        assert tried["pairs"][0]["tried"]["args"]["supplier"] == "Papelería Sol"
        with pytest.raises(lessons.LessonError):
            await lessons.answer("luis", lesson["id"], choices={"Concepto": "maybe"})
        fixed = await lessons.answer("luis", lesson["id"], choices={"Concepto": "constant"})
        assert fixed["pairs"][0]["args"]["concept"] == "Luz diciembre" and "concepto" not in [p["name"] for p in fixed["procedure"]["params"]]
        kept = await lessons.keep("luis", lesson["id"], name="Apunta la factura")
        assert kept["state"] == "kept" and kept["procedure"]["status"] == "active" and kept["procedure"]["name"] == "Apunta la factura"
        assert procedures.get("luis", "Apunta la factura")["source_ref"] == "demo-20261221-230000-abcd"
        assert lessons.brief(kept)["params"] == ["proveedor", "importe", "vence"]
        procedures.create("luis", name="Otra cosa", steps=[{"tool": "invoices_list", "args": {}}], status="active")
        with pytest.raises(lessons.LessonError, match="that name"):
            await lessons.keep("luis", lesson["id"], name="otra cosa")
        from src.procedures import match
        offered = match.find("luis", "haz lo de las facturas con esta otra")
        assert [m.proc["name"] for m in offered] == ["Apunta la factura"] and not offered[0].sure
        assert match.find("luis", "¿cuántas facturas hay?") == []
        by_words = match.find("luis", "apunta una factura con proveedor Aguas del Sur, importe 33,10, vence 2027-01-15")
        assert by_words[0].sure and by_words[0].inputs == {"proveedor": "Aguas del Sur", "importe": 33.1, "vence": "2027-01-15"}
    asyncio.run(go())


def test_a_task_in_the_windows_of_the_computer_names_its_window_in_every_step():
    window = {"title": "Factura 12 - Gestor", "app": "gestor"}
    rows = [step(1, "type", "Concepto", value="Luz"), step(2, "type", "Importe", value="45,20"), step(3, "select", "Proveedor", "combobox", value="Aguas del Sur"),
            step(4, "type", "Clave de firma", secret=True), step(5, "check", "Domiciliada", "checkbox"),
            step(6, "click", "Guardar", "button", commit=True, proof=["Guardada: Luz, 45,20"])]
    plan = understand.build({"id": "demo-20261222-000000-abcd", "title": "Apuntar una factura", "language": "es", "surface": "pc", "said": [], "windows": [window],
                             "steps": [{**s, "window": window} for s in rows]}, tools={})
    args = [s["args"] for s in plan["steps"]]
    assert all(a["surface"] == "pc" and a["window"] == window for a in args) and [a["action"] for a in args] == ["type", "type", "select", "type", "check", "click"]
    assert args[3]["secret"] is True and "value" not in args[3] and not any(a.get("optional") for a in args)     # it signs, it is not a way in
    assert args[-1]["commit"] and {p["name"] for p in plan["params"]} == {"concepto", "importe", "proveedor"}
    assert understand.outline(step(7, "key", keys="ctrl+enter"), understand.Values({}, (), {}, {})) == {"es": "Pulsa Ctrl+Intro", "en": "Presses Ctrl+Enter"}


def test_a_run_that_needs_the_person_says_so_in_the_chat(family):
    from src.procedures import runner, turn

    async def go(raw):
        made = procedures.create("luis", name=f"Tarea {len(raw)}", steps=[{"tool": "mcp__baird__demo_act", "args": {"action": "read"}, "effect": "write"}], status="active")
        run = runner.new_run(made, {})

        async def call(_step, _args, _call_id):
            return raw
        return [json.loads(c[6:]) async for c in turn._program(made, run, call, [])], run
    card = {"kind": "tool_approval", "approval_id": "a1", "question": "Allow this task to continue?"}
    seen, _run = asyncio.run(go({"output": "", "exit_code": None, "approval_required": True, "ask_user": card}))
    assert [e["type"] for e in seen] == ["tool_start", "tool_output", "ask_user"] and seen[-1]["data"]["approval_id"] == "a1"
    assert [turn._choice(o) for o in ("Sigue", {"label": "Salta"})] == ["Sigue", "Salta"]


def test_a_page_that_was_only_opened_teaches_nothing(family, monkeypatch):
    async def call(_tool, _args):
        return {**invoice(), "steps": invoice()["steps"][:1]}, []
    monkeypatch.setattr(lessons, "call", call)
    with pytest.raises(lessons.LessonError, match="no steps"):
        asyncio.run(lessons.learn("luis"))


def test_the_reads_a_page_makes_through_its_tools_do_not_hide_the_one_that_saves():
    def call(name, **arguments):
        return {"method": "POST", "url": "http://127.0.0.1:21191/api/ui/call", "status": 200, "sent": {"name": name, "arguments": arguments}, "answer": {"ok": True}}
    demo = invoice()
    demo["steps"][1].update(commit=True, requests=[call("invoices_list")])      # opening the form reads
    demo["steps"][7]["requests"] = [call("invoices_list"), call("invoice_add", supplier="Eléctrica Norte", concept="Luz diciembre", amount=45.2, due="2026-12-31", direct_debit=True, notes=""),
                                    call("invoices_list")]
    plan = understand.build(demo, tools={APP: TOOLS})
    assert [s["tool"] for s in plan["steps"]] == ["mcp__gestoria__invoice_add"] and set(plan["steps"][0]["args"]) == {"supplier", "concept", "amount", "due", "direct_debit"}
    on_screen = understand.build(demo, tools={APP: [t for t in TOOLS if t["name"] == "invoices_list"]})
    assert [bool(s["args"].get("commit")) for s in on_screen["steps"]] == [False] * 7 + [True]


def test_a_row_chosen_in_the_list_is_the_datum_of_the_button_beside_it():
    row = {"role": "row", "name": "Papelería Sol Folios 18,50 €", "in": [], "row": ["Papelería Sol", "Folios", "18,50 €"]}
    demo = invoice()
    demo.update(title="Borrar una factura", steps=[
        demo["steps"][0], {**step(2, "click", "x", "row"), "target": row}, {**step(3, "click", "Borrar", "button", commit=True, requests=[
            {"method": "POST", "url": "http://127.0.0.1:21191/api/ui/call", "status": 200, "sent": {"name": "invoice_delete", "arguments": {"id": "f_9c2e11ab77"}}}]),
                                                                              "target": {"role": "button", "name": "Borrar", "in": ["Papelería Sol", "Detalle"]}}])
    assert understand.chosen_row(demo["steps"], demo["steps"][2])["n"] == 2
    screen = understand.build(demo, tools={})["steps"]
    assert screen[1]["args"]["target"] == {"role": "row", "in": [], "row": [{"$input": "cual"}], "anchored": True}
    assert screen[2]["args"]["target"]["in"] == [{"$input": "cual"}, "Detalle"]
    assert [v["label"] for v in understand.build(demo, tools={})["values"]] == ["Cuál"]
    found = {"tool": "invoices_list", "in": "/invoices", "field": "/supplier", "value": "Papelería Sol", "at": "/id"}
    plan = understand.build(demo, tools={APP: TOOLS}, lookups={"3": found})
    assert [s["tool"].rsplit("__", 1)[-1] for s in plan["steps"]] == ["invoices_list", "invoice_delete"] and plan["params"][0]["example"] == "Papelería Sol"
    assert plan["steps"][1]["args"]["id"]["where"]["value"] == {"$input": "cual"}


@pytest.mark.parametrize("ident", ["t_admanehjdknd", "t_adm29y6fkrw2", "018f3c2a-77aa-7bbb-8ccc-1234567890ab"])
def test_the_record_of_that_day_is_never_kept_in_a_call(ident):
    tool = {"name": "deadline_update", "call": "mcp__k__deadline_update", "description": "Change a deadline.", "read_only": False, "input_schema": {
        "type": "object", "required": ["deadline"], "properties": {"deadline": {"type": "string"}, "state": {"type": "string", "enum": ["open", "done"]}, "kind": {"type": "string"},
                                                                   "case": {"type": "string"}}}}
    call = {"method": "POST", "url": "http://127.0.0.1:21191/api/ui/call", "status": 200, "sent": {"name": "deadline_update", "arguments": {"deadline": ident, "state": "done", "kind": "renewal"}}}
    best = understand.match_tool(call, (), [tool])[0]
    assert best["id_param"] == "deadline" and set(best["args"]) == {"state", "kind"} and not best["missing"]
    demo = {**invoice(), "steps": [invoice()["steps"][0], step(2, "click", "Marcar hecho", "button", commit=True, requests=[call])]}
    assert ident not in json.dumps(understand.build(demo, tools={APP: [tool]})["steps"])        # without a list to look it up in, the steps are done on screen
    call["sent"]["arguments"]["case"] = "c_7h3k2m9x1q"
    assert understand.match_tool(call, (), [tool])[0]["missing"] == ["case"]
    written = {"method": "POST", "url": call["url"], "status": 200, "sent": {"name": "deadline_update", "arguments": {"deadline": "Caldera"}}}
    assert understand.match_tool(written, [{"label": "Plazo", "value": "Caldera"}], [tool])[0]["id_param"] is None


def test_a_figure_is_copied_as_the_person_wrote_it_when_the_page_writes_it_in_another_way():
    from src.procedures.program import Env, resolve
    demo = invoice(extra=[step(1, "open", page="correo", url="http://127.0.0.1:21192/ultima", text="Importe: 45.20 € (IVA incluido)\nVence el 31/12/2026")])
    for n, s in enumerate(demo["steps"], 1):
        s["n"] = n
    plan = understand.build(demo, tools={})
    read = next(s for s in plan["steps"] if s["args"]["action"] == "read")
    assert read["rehearse"]["tool"].endswith("demo_try") and read["effect"] == "read"       # looking at a page asks nobody for permission
    env = Env({"proveedor": "x", "concepto": "y"}, {read["id"]: {"text": "Importe: 51.00 € (IVA incluido)\nVence el 31/01/2027"}})
    wrote = {s["args"]["target"]["name"]: resolve(s["args"], env)["value"] for s in plan["steps"] if s["args"]["action"] == "type" and s["args"]["target"]["name"] in ("Importe", "Vence")}
    assert wrote == {"Importe": "51,00", "Vence": "2027-01-31"}


def test_a_kept_task_goes_on_a_schedule_only_if_it_can_run_then(family):
    from src.procedures.ops import for_schedule
    from src.tools.system import do_manage_tasks
    made = procedures.create("luis", name="Apunta el plazo", params=[{"name": "plazo", "type": "text", "required": True}, {"name": "fecha", "type": "date", "required": True}],
                             steps=[{"tool": "mcp__kafka__deadline_add", "args": {"title": {"$input": "plazo"}, "date": {"$input": "fecha"}}, "effect": "write"}], status="active")
    inputs = {"plazo": "Caldera", "fecha": {"$date": 30}}
    assert json.loads(for_schedule("luis", {"procedure": "apunta el plazo", "inputs": inputs})) == {"procedure": made["id"], "inputs": inputs}
    for wrong, said in (({"procedure": "otra", "inputs": inputs}, "otra"), ({"procedure": made["id"], "inputs": {"plazo": "Caldera"}}, "Missing: fecha"),
                        ({"procedure": made["id"], "inputs": {**inputs, "importe": 3}}, "importe"), ("{mal", "inputs")):
        with pytest.raises(procedures.ProcedureError, match=said):
            for_schedule("luis", wrong)
    asked = {"action": "create", "action_name": "run_procedure", "schedule": "monthly", "scheduled_day": 1, "params": {"procedure": "Apunta el plazo", "inputs": {"plazo": "Caldera"}}}
    assert asyncio.run(do_manage_tasks(json.dumps(asked), owner="luis")) == {"error": "Missing: fecha", "exit_code": 1}


def test_what_a_window_did_not_let_read_is_asked():
    window = {"title": "Terminal", "app": "gestor"}
    demo = {"id": "demo-20261222-000000-abce", "title": "Apuntar un pedido", "language": "es", "surface": "pc", "said": [], "windows": [window],
            "steps": [{**step(1, "type", "Pedido", unread=True), "window": window}, {**step(2, "click", "Guardar", "button", commit=True), "window": window}]}
    asked = understand.build(demo, tools={})["questions"]
    assert asked == [{"id": "typed:1", "options": [], "question": "No se puede leer lo que escribiste en «Pedido». ¿Qué era?"}]
    plan = understand.build(demo, tools={}, answers={"typed:1": "A-204"})
    assert plan["questions"] == [] and plan["params"][0]["example"] == "A-204" and plan["steps"][0]["args"]["value"] == {"$input": "pedido"}
