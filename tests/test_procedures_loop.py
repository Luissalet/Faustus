"""Three turns solved by a model become a procedure; from then on the agent loop answers without one, and corrects it when a tool changes."""
import json
import re
from contextlib import asynccontextmanager

import pytest
from mcp import types
from mcp.server import Server
from mcp.shared.memory import create_connected_server_and_client_session

from src import agent_loop, constants, tool_capabilities, tool_execution, tool_utils
from src import procedures
from src.mcp_manager import McpManager
from src.procedures import store, turn

SHOP = "shop"
SEARCH, PRODUCT, ORDER = (f"mcp__{SHOP}__{t}" for t in ("catalog_search", "product_get", "order_send"))
GOODS = {"p1": ("Taza roja", 9.5, 3), "p2": ("Taza azul", 12.5, 4), "p3": ("Mantel de lino", 30, 11), "p4": ("Vela grande", 8.95, 27),
         "p5": ("Vela pequeña", 3.2, 60), "p6": ("Jarra de vidrio", 17.25, 8), "p7": ("Cuenco", 6, 15)}


class Shop:
    """A real MCP server whose product answer can change its shape."""

    def __init__(self):
        self.shape, self.calls = "old", []
        self.server = Server("shop")
        text = {"type": "string"}

        @self.server.list_tools()
        async def tools():
            read = types.ToolAnnotations(readOnlyHint=True)
            return [types.Tool(name="catalog_search", description="Search", inputSchema={"type": "object", "properties": {"query": text, "limit": {"type": "integer"}}}, annotations=read),
                    types.Tool(name="product_get", description="Product", inputSchema={"type": "object", "properties": {"id": text}}, annotations=read),
                    types.Tool(name="order_send", description="Order", inputSchema={"type": "object", "properties": {"id": text, "units": {"type": "integer"}}})]

        @self.server.call_tool()
        async def call(name, arguments):
            self.calls.append((name, dict(arguments)))
            return [types.TextContent(type="text", text=json.dumps(getattr(self, name)(**arguments), ensure_ascii=False))]

    def catalog_search(self, query, limit=10):
        first = query.split()[0].lower()
        return {"ok": True, "items": [{"id": i, "name": g[0]} for i, g in GOODS.items() if first in g[0].lower()][:limit]}

    def product_get(self, id):
        name, price, stock = GOODS[id]
        if self.shape == "old":
            return {"ok": True, "product": {"id": id, "name": name, "price": price, "stock": stock}}
        return {"ok": True, "article": {"id": id, "title": name, "pricing": {"amount": price, "currency": "EUR"}, "units": stock}}

    def order_send(self, id, units):
        return {"ok": True, "order": f"o-{id}-{units}"}


class Model:
    """Solves the request the way a model would: search, open the product, answer. It counts how often it is asked."""

    def __init__(self):
        self.asked, self.notes = 0, []

    async def __call__(self, *args, **kwargs):
        self.asked += 1
        messages = kwargs.get("messages") or (args[1] if len(args) > 1 else [])
        note = "\n".join(str(m["content"]) for m in messages if "saved procedure" in str(m["content"]).lower())
        request = next(str(m["content"]) for m in reversed(messages) if m["role"] == "user" and "cuesta" in str(m["content"]) and "UNTRUSTED" not in str(m["content"]))
        wanted = re.search(r"cuesta (.+?) en la tienda", request).group(1)
        self.last = json.dumps(messages, ensure_ascii=False, default=str)
        said = "\n".join(str(m.get("content")) for m in messages) + json.dumps(messages, ensure_ascii=False, default=str)
        call = None
        if "answered:" in note:
            self.notes.append(note)
        elif '"items"' not in said and '\\"items\\"' not in said:
            call = (SEARCH, {"query": wanted, "limit": 10})
        elif not re.search(r'\\*"(?:price|amount)\\*"', said):
            call = (PRODUCT, {"id": next(i for i, g in GOODS.items() if g[0] == wanted)})
        if call:
            yield "data: " + json.dumps({"type": "tool_calls", "calls": [{"id": f"c{self.asked}", "name": call[0], "arguments": json.dumps(call[1])}]}) + "\n\n"
        else:
            _name, price, stock = next(g for g in GOODS.values() if g[0] == wanted)
            answer = f"{wanted} cuesta {price:.2f} € y quedan {stock} unidades.".replace(".", ",", 1)
            yield "data: " + json.dumps({"delta": answer}) + "\n\n"
            yield "data: " + json.dumps({"type": "usage", "data": {"input_tokens": 9000, "output_tokens": 60}}) + "\n\n"
        yield "data: [DONE]\n\n"


@asynccontextmanager
async def world(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "DATA_DIR", str(tmp_path))
    shop, model, manager = Shop(), Model(), McpManager()
    async with create_connected_server_and_client_session(shop.server) as client:
        listed = await client.list_tools()
        manager._sessions[SHOP] = client
        manager._connections[SHOP] = {"name": "Shop", "transport": "stdio", "status": "connected"}
        manager._tools[SHOP] = [{"name": t.name, "description": t.description, "input_schema": t.inputSchema,
                                 "annotations": t.annotations.model_dump() if t.annotations else None} for t in listed.tools]
        monkeypatch.setattr(agent_loop, "get_mcp_manager", lambda: manager)
        monkeypatch.setattr(tool_utils, "_mcp_manager", manager)
        monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", model)
        monkeypatch.setattr(agent_loop, "blocked_tools_for_owner", lambda owner: set())
        monkeypatch.setattr(tool_execution, "_owner_is_admin", lambda owner: True)
        monkeypatch.setattr(tool_capabilities, "get_setting", lambda key, default=None: "full" if key == "tool_approval_mode" else default)
        monkeypatch.setattr(agent_loop, "_agent_route_tool_mode", lambda *a, **k: (True, False, True))

        async def ask(text, history=(), **more):
            events = []
            async for chunk in agent_loop.stream_agent_loop(
                    endpoint_url="http://127.0.0.1:9/v1/chat/completions", model="fixture", messages=[*history, {"role": "user", "content": text}], headers={},
                    owner="ada", session_id="s1", context_length=32768, max_rounds=6, relevant_tools={SEARCH, PRODUCT, ORDER}, forced_tools={SEARCH, PRODUCT, ORDER},
                    harness_options={"checkpoints": False, "run_tests": False, "repo_map": False}, **more):
                if chunk.startswith("data: {"):
                    events.append(json.loads(chunk[6:]))
            turn.settled()
            return "".join(e["delta"] for e in events if "delta" in e and not e.get("thinking")), events
        yield shop, model, ask


@pytest.mark.asyncio
async def test_three_turns_become_a_program_that_needs_no_model_and_is_corrected_when_a_tool_changes(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, model, ask):
        for name in ("Taza azul", "Mantel de lino", "Vela grande"):
            said, _events = await ask(f"¿Cuánto cuesta {name} en la tienda?")
            assert name in said
        [proc] = store.every("ada")
        assert [s["tool"] for s in proc["steps"]] == [SEARCH, PRODUCT] and proc["status"] == "active" and proc["tested"]["passed"] == 3
        assert proc["steps"][1]["args"]["id"]["where"] == {"field": "/name", "op": "eq", "value": {"$input": "query"}}

        model.asked, shop.calls = 0, []
        said, events = await ask("¿Cuánto cuesta Jarra de vidrio en la tienda?")
        assert model.asked == 0 and [c[0] for c in shop.calls] == ["catalog_search", "product_get"]
        assert said.startswith("Jarra de vidrio cuesta 17,25 € y quedan 8 unidades.") and proc["name"] in said
        metrics = next(e["data"] for e in events if e.get("type") == "metrics")
        assert metrics["total_tokens"] == 0 and metrics["procedure"]["id"] == proc["id"] and len(metrics["tool_events"]) == 2
        assert [e["type"] for e in events if e.get("type", "").startswith("tool_")] == ["tool_start", "tool_output"] * 2

        shop.shape, shop.calls = "new", []
        said, _events = await ask("¿Cuánto cuesta Cuenco en la tienda?")
        assert model.asked == 1 and [c[0] for c in shop.calls] == ["catalog_search", "product_get"]       # nothing is asked twice
        assert "search the web before answering" not in model.last
        assert "stopped here" in model.notes[0] and "/product/price" in model.notes[0] and '"amount": 6' in model.notes[0]
        assert "Cuenco cuesta 6,00 €" in said
        fixed = store.get("ada", proc["id"])
        assert fixed["version"] == 2 and fixed["tested"]["passed"] == fixed["tested"]["total"] == 4

        model.asked = 0
        said, _events = await ask("¿Cuánto cuesta Vela pequeña en la tienda?")
        assert model.asked == 0 and said.startswith("Vela pequeña cuesta 3,20 € y quedan 60 unidades.")
        shop.shape = "old"
        said, _events = await ask("cuánto cuesta Taza roja en la tienda, por favor")
        assert model.asked == 0 and said.startswith("Taza roja cuesta 9,50 €")
        assert [v["version"] for v in store.versions("ada", proc["id"])] == [2, 1]
        numbers = store.numbers("ada", proc["id"])
        assert numbers["runs"] == 4 and numbers["without_model"] == 3 and numbers["tokens_saved"] > 0


@pytest.mark.asyncio
async def test_a_doubtful_request_goes_to_the_model_with_the_procedure_on_offer(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (_shop, model, ask):
        for name in ("Taza azul", "Mantel de lino", "Vela grande"):
            await ask(f"¿Cuánto cuesta {name} en la tienda?")
        model.asked, seen = 0, []
        listen = model.__class__.__call__

        async def spy(*args, **kwargs):
            seen.append(json.dumps(kwargs.get("messages") or args[1], ensure_ascii=False))
            async for chunk in listen(model, *args, **kwargs):
                yield chunk
        monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", spy)
        await ask("¿Cuánto cuesta Taza azul en la tienda y luego dime si hay más tazas?")
        assert model.asked > 0 and "call procedures_run" in seen[0] and store.every("ada")[0]["id"] in seen[0]


@pytest.mark.asyncio
async def test_what_was_solved_for_the_thing_open_in_an_app_is_not_learned_for_any_other(monkeypatch, tmp_path):
    from services.hoard_copilot import context_message
    async with world(monkeypatch, tmp_path) as (_shop, model, ask):
        for name in ("Taza azul", "Mantel de lino", "Vela grande", "Taza roja"):
            opened = context_message({"origin": {"app_id": "shop"}, "view": {"selection": {"name": "Taza azul"}}})
            await ask(f"¿Cuánto cuesta {name} en la tienda?", history=[opened, {"role": "user", "content": "hola"}, {"role": "assistant", "content": "¿Miramos la Taza roja?"}])
        assert len(store.every("ada")) == 1 and model.asked == 9          # the item is in the request: it is learned whatever is open


@pytest.mark.asyncio
async def test_a_paused_run_goes_on_with_the_answer(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, model, ask):
        procedures.create("ada", name="Pedir una taza", phrases=["pide {n} tazas"], params=[{"name": "n", "type": "number", "example": 2}], status="active",
                          steps=[{"id": "ask", "tool": SEARCH, "args": {"query": "Taza"}, "effect": "read"},
                                 {"id": "order", "tool": ORDER, "args": {"id": {"$result": "ask", "at": "/items/0/id"}, "units": {"$input": "n"}}}],
                          answer="Pedido {{order:/order}}.")
        shop.catalog_search = lambda query, limit=10, answer="": {"items": [{"id": "p1"}]} if answer else {"status": "needs_user", "question": "¿Rojas o azules?"}
        said, events = await ask("pide 3 tazas")
        assert said == "¿Rojas o azules?" and model.asked == 0 and events[-1]["data"]["procedure"]["state"] == "paused"
        said, _events = await ask("rojas")
        assert said.startswith("Pedido o-p1-3.") and shop.calls[-1] == ("order_send", {"id": "p1", "units": 3})


@pytest.mark.asyncio
async def test_a_step_that_was_approved_still_asks_and_goes_on_when_it_is_granted(monkeypatch, tmp_path):
    from src.tool_approval_scopes import SINGLE_ACTION_APPROVAL_DECISION
    from src.tool_approvals import tool_approval_store
    async with world(monkeypatch, tmp_path) as (shop, model, ask):
        procedures.create("ada", name="Pedir", phrases=["pide {n} de {what}"], status="active",
                          params=[{"name": "n", "type": "number", "example": 2}, {"name": "what", "example": "Vela grande"}],
                          steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"},
                                 {"id": "order", "tool": ORDER, "confirm": True, "args": {"id": {"$result": "find", "at": "/items/0/id"}, "units": {"$input": "n"}}}],
                          answer="Pedido {{order:/order}}.")
        _said, events = await ask("pide 3 de Vela grande")
        card = next(e["ask_user"] for e in events if e.get("ask_user"))
        assert card["kind"] == "tool_approval" and [c[0] for c in shop.calls] == ["catalog_search"] and model.asked == 0
        granted = tool_approval_store.consume(card["approval_id"], decision=SINGLE_ACTION_APPROVAL_DECISION, owner="ada", session_id="s1", allow_continuation=False)
        said, _events = await ask("Sí, adelante", exact_approval=granted)
        assert said.startswith("Pedido o-p4-3.") and shop.calls[1:] == [("order_send", {"id": "p4", "units": 3})] and model.asked == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_a_permission_is_given_or_refused_from_the_screen(monkeypatch, tmp_path, allow):
    async with world(monkeypatch, tmp_path) as (shop, _model, _ask):
        made = procedures.create("ada", name="Pedir", status="active", params=[{"name": "what", "example": "Vela grande"}],
                                 steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"},
                                        {"id": "order", "tool": ORDER, "confirm": True, "args": {"id": {"$result": "find", "at": "/items/0/id"}, "units": 1}}],
                                 answer="Pedido {{order:/order}}.")
        run = await procedures.run("ada", made["id"], {"what": "Vela"})
        assert run["state"] == "paused" and run["approval_id"]
        said = await procedures.resume("ada", run["run_id"], answer="sí")
        assert said["state"] == "paused" and [c[0] for c in shop.calls] == ["catalog_search"]          # words are not a permission
        ended = await procedures.resume("ada", run["run_id"], allow=allow)
        assert ended["state"] == ("done" if allow else "cancelled")
        assert shop.calls[1:] == ([("order_send", {"id": "p4", "units": 1})] if allow else [])


@pytest.mark.asyncio
async def test_allowing_the_task_covers_what_is_left_of_that_run_and_no_other(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, _model, _ask):
        order = {"tool": ORDER, "confirm": True, "args": {"id": {"$result": "find", "at": "/items/0/id"}, "units": 1}}
        made = procedures.create("ada", name="Pedir dos veces", status="active", params=[{"name": "what", "example": "Vela grande"}],
                                 steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"}, {"id": "one", **order}, {"id": "two", **order}], answer="Hecho.")
        run = await procedures.run("ada", made["id"], {"what": "Vela"})
        once = await procedures.resume("ada", run["run_id"], allow=True)
        assert once["state"] == "paused" and len(shop.calls) == 2                                      # each step asks on its own
        assert (await procedures.resume("ada", run["run_id"], allow="task"))["state"] == "done" and len(shop.calls) == 3
        again = await procedures.run("ada", made["id"], {"what": "Vela"})
        ended = await procedures.resume("ada", again["run_id"], allow="task")
        assert ended["state"] == "done" and len(shop.calls) == 6
        assert (await procedures.run("ada", made["id"], {"what": "Vela"}))["state"] == "paused"


@pytest.mark.asyncio
async def test_a_rehearsal_reads_and_says_what_it_would_write(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, _model, _ask):
        made = procedures.create("ada", name="Pedir", params=[{"name": "what", "example": "Vela grande"}],
                                 steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"},
                                        {"id": "order", "tool": ORDER, "args": {"id": {"$result": "find", "at": "/items/0/id"}, "units": 1}},
                                        {"id": "again", "tool": SEARCH, "args": {"query": {"$result": "order", "at": "/order"}}, "effect": "read"}])
        run = await procedures.run("ada", made["id"], {"what": "Vela"}, mode="rehearse")
        assert run["state"] == "rehearsed" and [s["state"] for s in run["steps"]] == ["done", "would", "would"]
        assert run["steps"][1]["args"] == {"id": "p4", "units": 1} and [c[0] for c in shop.calls] == ["catalog_search"]


@pytest.mark.asyncio
async def test_an_answer_called_wrong_sends_the_next_request_to_the_model_and_the_two_are_compared(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (_shop, model, ask):
        for name in ("Taza azul", "Mantel de lino", "Vela grande"):
            await ask(f"¿Cuánto cuesta {name} en la tienda?")
        [proc] = store.every("ada")
        wrong = store.add_version("ada", proc["id"], {**{k: proc[k] for k in procedures.FIELDS}, "answer": {"text": "{{query}} cuesta {{product_get:/product/stock}} €."}})
        said, _events = await ask("¿Cuánto cuesta Jarra de vidrio en la tienda?")
        assert said.startswith("Jarra de vidrio cuesta 8 €.") and wrong["version"] == 2
        history = [{"role": "user", "content": "¿Cuánto cuesta Jarra de vidrio en la tienda?"}, {"role": "assistant", "content": said}]
        await ask("No, eso está mal: ¿cuánto cuesta Jarra de vidrio en la tienda?", history=history)
        assert store.get("ada", proc["id"])["meta"]["notice"]["kind"] == "disputed"
        model.asked = 0
        said, _events = await ask("¿Cuánto cuesta Cuenco en la tienda?")
        assert model.asked == 3 and "6,00" in said
        fixed = store.get("ada", proc["id"])
        assert fixed["version"] == 3 and fixed["meta"]["notice"]["kind"] == "corrected"
        model.asked = 0
        said, _events = await ask("¿Cuánto cuesta Vela pequeña en la tienda?")
        assert model.asked == 0 and "3,20" in said


@pytest.mark.asyncio
async def test_a_step_that_can_rehearse_calls_its_tool_with_the_rehearsal_arguments(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, _model, _ask):
        shop.order_send = lambda id, units, dry=False: {"ok": True, "order": "would be sent" if dry else "o-1"}
        made = procedures.create("ada", name="Pedir", steps=[{"id": "order", "tool": ORDER, "args": {"id": "p4", "units": 1}, "rehearse": {"args": {"dry": True}}}], answer="{{order:/order}}")
        run = await procedures.run("ada", made["id"], mode="rehearse")
        assert run["state"] == "rehearsed" and shop.calls == [("order_send", {"id": "p4", "units": 1, "dry": True})] and run["answer"] == "would be sent"
        run = await procedures.run("ada", made["id"])
        assert run["state"] == "done" and shop.calls[-1] == ("order_send", {"id": "p4", "units": 1})


@pytest.mark.asyncio
async def test_a_scheduled_action_runs_it_and_says_how_it_went(monkeypatch, tmp_path):
    from src.builtin_actions import BUILTIN_ACTIONS
    async with world(monkeypatch, tmp_path) as (shop, _model, _ask):
        procedures.create("ada", name="Precio", params=[{"name": "what", "example": "Vela"}],
                          steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read", "checks": [{"field": "/items", "op": "min_items", "expected": 1}]}],
                          answer="{{find:/items/0/name}}")
        run = BUILTIN_ACTIONS["run_procedure"]
        assert await run("ada", prompt=json.dumps({"procedure": "Precio", "inputs": {"what": "Mantel"}})) == ("Mantel de lino", True)
        said, ok = await run("ada", prompt=json.dumps({"procedure": "Precio", "inputs": {"what": "Sofá"}}))
        assert not ok and "find" in said and shop.calls[-1][1] == {"query": "Sofá"}
        said, ok = await run("ada", prompt="Nada")
        assert not ok and "There is no procedure" in said


@pytest.mark.asyncio
async def test_an_answer_that_needs_words_asks_the_model_only_for_them(monkeypatch, tmp_path):
    async with world(monkeypatch, tmp_path) as (shop, model, ask):
        procedures.create("ada", name="Ficha", phrases=["¿Cuánto cuesta {what} en la tienda?"], params=[{"name": "what", "example": "Vela grande"}], status="active",
                          steps=[{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"},
                                 {"id": "item", "tool": PRODUCT, "args": {"id": {"$result": "find", "at": "/items/0/id"}}, "effect": "read"}], answer={"write": True})
        said, events = await ask("¿Cuánto cuesta Mantel de lino en la tienda?")
        assert model.asked == 1 and [c[0] for c in shop.calls] == ["catalog_search", "product_get"] and "30,00 €" in said
        assert len(next(e["data"] for e in events if e.get("type") == "metrics")["tool_events"]) == 2


@pytest.mark.asyncio
async def test_a_page_read_three_times_is_read_with_rules_and_the_rules_are_learned_again_when_it_changes(monkeypatch, tmp_path):
    from src.hoard_link import fam_web
    from src.search import content as web_content
    prices, look = {"a": ("Taza", "12,50"), "b": ("Vela", "8,95"), "c": ("Mantel", "30,00"), "d": ("Jarra", "17,25"), "e": ("Cuenco", "6,00"), "f": ("Olla", "41,90")}, {"new": False}

    def page(url):
        name, price = prices[url[-1]]
        other = f"<p>Antes <s>{float(price.replace(',', '.')) + 3:.2f}</s></p>".replace(".", ",")
        body = f"<div class='offer'><strong class='now'>{price} €</strong></div>" if look["new"] else f"<span class='price'>{price} €</span>"
        return f"<html><head><title>{name}</title></head><body><nav>Inicio</nav><h1>{name}</h1>{other}{body}<p>Envío en 3 días</p></body></html>"

    def fetched(url, timeout=10, max_bytes=None, keep_html=False):
        name, price = prices[url[-1]]
        return {"success": True, "url": url, "final_url": url, "title": name, "content": f"{name}\nPrecio {price} €\nEnvío en 3 días", "error": None, "raw_html": page(url)}
    monkeypatch.setattr(web_content, "fetch_webpage_content", fetched)
    monkeypatch.setattr(fam_web, "fetch_or_local", lambda url, **_kw: {"ok": True, "status": 200, "final_url": url, "text": page(url)})
    asked = []

    async def model(*args, **kwargs):
        messages = kwargs.get("messages") or args[1]
        asked.append(messages)
        url = next(re.search(r"https://\S+/\w", str(m["content"])) for m in reversed(messages) if m["role"] == "user" and "dime el precio" in str(m["content"])).group(0)
        if len(asked) % 2 and not any("saved procedure" in str(m["content"]).lower() for m in messages if m["role"] == "system"):
            yield "data: " + json.dumps({"type": "tool_calls", "calls": [{"id": f"c{len(asked)}", "name": "web_fetch", "arguments": json.dumps({"url": url})}]}) + "\n\n"
        else:
            yield "data: " + json.dumps({"delta": "{} cuesta {} €.".format(*prices[url[-1]])}) + "\n\n"
        yield "data: [DONE]\n\n"
    async with world(monkeypatch, tmp_path) as (_shop, _model, ask):
        monkeypatch.setattr(agent_loop, "stream_llm_with_fallback", model)
        for key in "abc":
            said, _events = await ask(f"dime el precio de https://tienda.example/{key}")
            assert prices[key][1] in said
        [proc] = store.every("ada")
        assert [s["tool"] for s in proc["steps"]] == ["page_fields"]
        asked.clear()
        said, _events = await ask("dime el precio de https://tienda.example/d")
        assert not asked and said.startswith("Jarra cuesta 17,25 €.")
        look["new"] = True
        said, _events = await ask("dime el precio de https://tienda.example/e")
        assert asked and "6,00" in said and store.get("ada", proc["id"])["version"] == 2
        asked.clear()
        said, _events = await ask("dime el precio de https://tienda.example/f")
        assert not asked and said.startswith("Olla cuesta 41,90 €.")


@pytest.mark.asyncio
async def test_the_mcp_server_reaches_the_running_instance(monkeypatch, tmp_path):
    import httpx
    from fastapi import FastAPI
    from mcp_servers import procedures_server
    from routes import procedures_routes
    async with world(monkeypatch, tmp_path) as (_shop, _model, _ask):
        monkeypatch.setattr(procedures_routes, "require_admin", lambda request: None)
        monkeypatch.setattr(procedures_routes, "effective_user", lambda request: "ada")
        app = FastAPI()
        app.include_router(procedures_routes.setup_procedures_routes())
        client = httpx.AsyncClient
        monkeypatch.setattr(procedures_server.httpx, "AsyncClient", lambda **_kw: client(transport=httpx.ASGITransport(app=app)))
        async with create_connected_server_and_client_session(procedures_server.server) as mcp:
            async def call(name, **arguments):
                return (await mcp.call_tool(name, arguments)).content[0].text
            made = await call("procedures_edit", new=True, changes={"name": "Buscar", "params": [{"name": "what", "example": "Vela"}], "answer": "{{find:/items/0/name}}",
                                                                    "steps": [{"id": "find", "tool": SEARCH, "args": {"query": {"$input": "what"}}, "effect": "read"}]})
            assert "Buscar" in made and "1 runs" not in await call("procedures_list")
            assert "Answer: Mantel de lino" in await call("procedures_run", id="Buscar", inputs={"what": "Mantel"})
            assert "1 runs, 1 without model" in await call("procedures_list")
            assert "v2 (in use)" in (await call("procedures_edit", id="Buscar", changes={"answer": "Es {{find:/items/0/name}}"}) and await call("procedures_versions", id="Buscar"))
            assert "v1 (in use)" in await call("procedures_versions", id="Buscar", use=1)
            assert "[disabled]" in await call("procedures_disable", id="Buscar") and "is off" in await call("procedures_run", id="Buscar", inputs={"what": "Mantel"})
            assert "There is no procedure" in await call("procedures_get", id="Otro")


@pytest.mark.asyncio
async def test_a_document_step_reaches_the_page_open_beside_the_chat(monkeypatch):
    change = {"id": "s1", "find": "viejo", "replace": "antiguo", "reason": "Repetido"}
    answers = {"suggest_document": {"action": "suggest", "doc_id": "d1", "suggestions": [change], "count": 1},
               "edit_document": {"action": "edit", "doc_id": "d1", "content": "El faro antiguo", "version": 3, "title": "Faro", "language": "markdown"}}

    async def execute(block, **_kw):
        return block.tool_type, answers[block.tool_type]
    monkeypatch.setattr(tool_execution, "execute_tool_block", execute)
    step = {"label": "", "effect": "read", "timeout_s": 5, "checks": [], "args": {"content": "x"}}
    proc = {"id": "p", "name": "p", "version": 1, "params": [], "answer": {"text": ""}, "steps": [{**step, "id": "a", "tool": "suggest_document"}, {**step, "id": "b", "tool": "edit_document"}]}
    call = turn.runner.Dispatcher("ada")
    events = [json.loads(chunk[6:]) async for chunk in turn._program(proc, turn.runner.new_run(proc, {}), call, [])]
    assert [e["type"] for e in events] == ["tool_start", "tool_output", "doc_suggestions", "tool_start", "tool_output", "doc_update"]
    assert events[2] == {"type": "doc_suggestions", "doc_id": "d1", "suggestions": [change]}
    assert events[5]["content"] == "El faro antiguo" and events[5]["version"] == 3
