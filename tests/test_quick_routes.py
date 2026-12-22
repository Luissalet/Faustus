"""Routes are prepared when they are needed, and answer exactly as FastAPI's own."""
from fastapi import APIRouter, Body, Depends, FastAPI
from fastapi.testclient import TestClient

from core import quick_routes


def _routers():
    who = lambda: "real"  # noqa: E731
    first, second = APIRouter(prefix="/a", tags=["one"]), APIRouter(dependencies=[Depends(lambda: None)])

    @first.get("/items/{item_id}")
    def item(item_id: int, q: str = "x", name: str = Depends(who)): return {"id": item_id, "q": q, "name": name}

    @first.post("/items")
    async def add(size: int = Body(..., embed=True)): return {"size": size}

    nested = APIRouter(prefix="/notes")

    @nested.get("")
    def notes(name: str = Depends(who)): return {"notes": name}

    @nested.put("/{note}")
    def note(note: str): return {"note": note}

    first.include_router(nested)

    @second.get("/a/items/last")
    def last(): return "never reached"

    @second.get("/b")
    def b() -> dict: return {"b": 1}

    return who, first, second


def _app(direct):
    app = FastAPI()
    if direct:
        quick_routes.include_directly(app)
    who, first, second = _routers()
    app.include_router(first)
    app.include_router(second)
    app.include_router(APIRouter(), prefix="/none", tags=["options go through FastAPI"])
    return app, who


def test_same_answers_and_same_schema():
    quick_routes.install()
    calls = [("get", "/a/items/7?q=y", None), ("get", "/a/items/seven", None), ("post", "/a/items", {"size": 3}), ("post", "/a/items", {}),
             ("get", "/a/items/last", None), ("get", "/b", None), ("post", "/b", {}), ("get", "/zzz", None), ("get", "/a/items/7/", None),
             ("get", "/a/notes", None), ("put", "/a/notes/x", None), ("get", "/notes", None)]
    seen = []
    for direct in (True, False):
        app, who = _app(direct)
        client = TestClient(app)
        answers = [getattr(client, verb)(path, **({"json": body} if verb == "post" else {})) for verb, path, body in calls]
        app.dependency_overrides[who] = lambda: "double"
        seen.append(([(r.status_code, r.json()) for r in answers], client.get("/a/items/1").json(), app.openapi()))
    assert seen[0] == seen[1]
    assert seen[0][1]["name"] == "double" and seen[0][0][0] == (200, {"id": 7, "q": "y", "name": "real"})
    assert seen[0][0][-3:] == [(200, {"notes": "real"}), (200, {"note": "x"}), (404, {"detail": "Not Found"})]


def test_only_the_route_asked_for_is_prepared():
    quick_routes.install()
    app = FastAPI()
    quick_routes.include_directly(app)
    plain, second = APIRouter(prefix="/a"), _routers()[2]
    plain.add_api_route("/items/{item_id}", lambda item_id: item_id)
    plain.add_api_route("/items", lambda: [], methods=["POST"])
    app.include_router(plain)
    app.include_router(second)
    waiting = lambda: sorted(r.path for r in app.router.routes if "_later" in r.__dict__)  # noqa: E731
    assert waiting() == ["/a/items", "/a/items/last", "/a/items/{item_id}", "/b"]
    assert TestClient(app).get("/b").json() == {"b": 1}
    assert waiting() == ["/a/items", "/a/items/last", "/a/items/{item_id}"]
