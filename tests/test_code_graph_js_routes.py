"""`business_route` across JavaScript files: imported handlers and clients, routers
mounted from another file, and buttons a script creates (js_modules, js_elements)."""
from __future__ import annotations

import os

import pytest

from src import code_graph
from src import tool_execution as te
from src.code_graph.js_elements import created_elements
from src.context_engine import store as ce_store

FILES = {
    "web/src/lib/client.ts": 'import axios from "axios";\nexport const http2 = axios.create({ baseURL: "/api" });\n',
    "web/src/lib/index.ts": 'export { http2 as backend } from "./client";\n',
    "web/src/api/quotes.ts": '''import { backend } from "@/lib";

export const quotes = {
  async create(quote: Quote): Promise<Quote> {
    const res = await backend.post("/quotes", quote);
    return res.data;
  },
};
''',
    "web/src/api/orders.ts": '''import { backend } from "@/lib";
export const save = async (order: Order): Promise<void> => {
  await backend.put(`/orders/${order.id}`, order);
};
''',
    "web/src/legacy/save.js": 'export function save() { return null; }\n',
    "web/src/toolbar.ts": '''import { quotes } from "./api/quotes";
import { save as saveOrder } from "./api/orders";

export function toolbar(root) {
  const btn = document.createElement("button");
  btn.className = "primary";
  btn.textContent = "Guardar presupuesto";
  btn.addEventListener("click", async () => {
    await quotes.create({ total: 10 });
  });
  root.append(btn);
  root.append(h("button", { onClick: saveOrder }, "Guardar pedido"));
}
''',
    "server/app.js": '''const express = require("express");
const api = require("./routes");
const app = express();
app.use(express.json());
app.use("/api", auth, api);
''',
    "server/routes/index.js": '''const { Router } = require("express");
const quotes = require("./quotes");
const router = Router();
router.use("/quotes", quotes);
router.use("/orders", require("./orders"));
module.exports = router;
''',
    "server/routes/quotes.js": '''const express = require("express");
const controller = require("../controllers/quotes");
const router = express.Router();
router.post("/", controller.create);
module.exports = router;
''',
    "server/routes/orders.js": '''const express = require("express");
const store = require("../store");
const router = express.Router();
router.put("/:id", async (req, res) => {
  res.json(await store.saveOrder(req.params.id, req.body));
});
module.exports = router;
''',
    "server/controllers/quotes.js": '''const store = require("../store");
exports.create = async (req, res) => {
  res.json(await store.insertQuote(req.body));
};
''',
    "server/store.js": '''const db = require("better-sqlite3")("shop.db");
function insertQuote(quote) {
  return db.prepare("INSERT INTO quotes (total) VALUES (?)").run(quote.total);
}
function saveOrder(id, order) {
  return db.prepare("UPDATE orders SET total = ? WHERE id = ?").run(order.total, id);
}
module.exports = { insertQuote, saveOrder };
''',
}


@pytest.fixture()
def repo(tmp_path):
    ce_store.use_path(str(tmp_path / "ce.db"))
    root = tmp_path / "repo"
    for rel, text in FILES.items():
        path = root.joinpath(*rel.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    tokens = te._active_workspace.set(str(root)), te._active_workspace_roots.set((str(root),))
    try:
        yield str(root)
    finally:
        te._active_workspace.reset(tokens[0])
        te._active_workspace_roots.reset(tokens[1])
        ce_store.use_path(None)


def _labels(res):
    return [f"{h['kind']}:{h['label'].split('  ->')[0]}" for h in res["hops"]]


def test_a_button_made_by_a_script_reaches_the_insert_through_six_files(repo):
    res = code_graph.business_route(repo, "Guardar presupuesto", "saved")
    labels = _labels(res)
    assert labels[0] == 'ui_event:button "Guardar presupuesto"', res["output"]
    assert "http_call:POST /api/quotes" in labels and "route:POST /api/quotes" in labels, res["output"]
    assert "db_write:INSERT INTO quotes" in labels and res["reached_end"] is True, res["output"]
    call = next(h for h in res["hops"] if h["kind"] == "http_call")
    assert call["evidence"] == "web/src/api/quotes.ts:5"
    route = next(h for h in res["hops"] if h["kind"] == "route")
    assert route["evidence"] == "server/routes/quotes.js:4" and "server/routes/index.js:4" in route["note"]
    assert all(h["certainty"] == "resolved" for h in res["hops"])


def test_an_imported_name_goes_to_its_module_even_when_another_file_defines_the_same_name(repo):
    res = code_graph.business_route(repo, "Guardar pedido", "saved")
    labels = _labels(res)
    handler = next(h for h in res["hops"] if h["kind"] == "handler")
    assert handler["defined_at"] == "web/src/api/orders.ts:2", res["output"]
    assert any(label.startswith("route:PUT /api/orders/") for label in labels), res["output"]
    assert "db_write:UPDATE orders" in labels


def test_a_route_is_known_by_the_path_a_client_calls(repo):
    assert _labels(code_graph.business_route(repo, "POST /api/quotes"))[0] == "route:POST /api/quotes"
    missing = code_graph.business_route(repo, "POST /quotes")
    assert not missing["hops"] and missing["gaps"][0]["kind"] == "start"


@pytest.mark.parametrize("source, text, name", [
    ('$("<button>Enviar</button>").on("click", send);', "Enviar", "send"),
    ('const b = $("<button>"); b.text("Enviar"); b.on("click", send);', None, None),
    ('el("button", { text: "Enviar", onclick: send })', "Enviar", "send"),
    ('React.createElement("button", { onClick: send }, "Enviar")', "Enviar", "send"),
    ('const a = document.createElement("a"); a.setAttribute("aria-label", "Enviar"); a.onclick = send;', "Enviar", "send"),
    ('const b = document.createElement("button"); b.textContent = label; b.onclick = send;', None, None),
])
def test_elements_created_in_code(source, text, name):
    found = list(created_elements(source))
    if text is None:
        assert all(not e["text"] or e["text"] == "Enviar" for e in found)
        return
    assert found[0]["text"] == text and found[0]["handler"]["name"] == name


def test_a_selector_is_not_an_element():
    assert not list(created_elements('root.querySelector("button", { text: "Enviar" }); it("button", () => "Enviar");'))
