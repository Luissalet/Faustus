"""Nearby reading must never cross document, owner, gap or version boundaries."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes.rag_trace_routes import setup_rag_trace_routes
from src.auth_helpers import require_user
from src.rag_manager import RAGManager
from src.rag_vector import VectorRAG


SOURCE = "Colección/Mapa.pdf"
ARGS = {"document_source": SOURCE, "passage_id": "anchor"}


class Collection:
    def __init__(self):
        self.rows = []
        self.reads = []

    def add(self, key, slot, owner="ada", source=SOURCE):
        self.rows.append((key, {"owner": owner, "source": source, "chunk_id": slot,
                                "locator": f"p{slot}"}, key + " text"))

    def get(self, *, where, include, ids=None, limit=None):
        clauses = where["$and"]
        assert clauses[:2] == [{"owner": "ada"}, {"source": SOURCE}]
        self.reads.append((ids, include))
        if ids:
            assert include == ["metadatas"]
            rows = [r for r in self.rows if r[0] in ids]
        else:
            assert limit == 4 and include == ["documents", "metadatas"]
            slots = clauses[2]["chunk_id"]["$in"]
            assert len(slots) == 3
            # Deliberately return some unrelated data to exercise the second owner/source check.
            rows = [r for r in self.rows if r[1]["chunk_id"] in slots]
        return {"ids": [r[0] for r in rows], "metadatas": [r[1] for r in rows],
                "documents": [r[2] for r in rows]}


@pytest.fixture
def store(monkeypatch):
    manager = RAGManager.__new__(RAGManager)
    rag = manager.vector_rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    collections = [Collection(), Collection()]
    for coll in collections:
        coll.add("next", 2)
        coll.add("anchor", 1)
        coll.add("prior", 0)
    rag._lanes = [SimpleNamespace(name=str(i), collection=c) for i, c in enumerate(collections)]
    monkeypatch.setattr("src.rag_singleton.get_rag_manager", lambda: manager)
    return manager, collections


def test_neighbors_use_position_not_search_rank_or_collection_order(store):
    manager, collections = store
    for coll in collections:
        coll.add("private", 2, owner="bea")
        coll.add("other", 0, source="otra/Mapa.pdf")
    data = manager.passage_neighbors(owner="ada", **ARGS)
    assert data["status"] == "ok" and data["chunk_id"] == 1
    assert data["before"]["text"] == "prior text" and data["after"]["locator"] == "p2"
    assert all(len(coll.reads) == 2 for coll in collections)
    assert not manager.passage_neighbors(owner="ada", document_source=SOURCE, passage_id="prior")["before"]
    assert not manager.passage_neighbors(owner="ada", document_source=SOURCE, passage_id="next")["after"]


@pytest.mark.parametrize("changes", [{"expected_locator": "p7"}, {"expected_locator": ""},
                                    {"expected_chunk_id": 0}])
def test_refresh_can_move_a_citation_without_changing_its_id(store, changes):
    manager, _ = store
    result = manager.passage_neighbors(owner="ada", **ARGS, **changes)
    assert result["status"] == "conflict" and result["before"] is result["after"] is None


def test_anchor_must_still_match_when_the_window_is_read(store, monkeypatch):
    manager, collections = store
    coll = collections[0]
    get = coll.get

    def moving(**args):
        data = get(**args)
        if "ids" not in args:
            data["metadatas"][1] = {**data["metadatas"][1], "locator": "p7"}
        return data

    monkeypatch.setattr(coll, "get", moving)
    assert manager.passage_neighbors(owner="ada", **ARGS, expected_locator="p1")["status"] == "conflict"


def test_missing_gap_does_not_skip_to_later_chunk(store):
    manager, collections = store
    for coll in collections:
        coll.rows = [r for r in coll.rows if r[0] != "next"]
        coll.add("later", 3)
    assert manager.passage_neighbors(owner="ada", **ARGS)["after"] is None


@pytest.mark.parametrize("kind", ["moved", "duplicate", "changed", "unordered", "deleted", "foreign"])
def test_stale_mixed_or_unordered_results_return_no_text(store, kind):
    manager, collections = store
    last = collections[-1]
    if kind == "moved":
        last.rows[1][1]["chunk_id"] = 4
    if kind == "duplicate":
        last.add("revision", 2)
    if kind == "changed":
        last.rows[0] = ("next", last.rows[0][1], "alternative")
    if kind == "unordered":
        last.rows[1][1].pop("chunk_id")
    if kind == "deleted":
        for coll in collections:
            coll.rows.clear()
    if kind == "foreign":
        for coll in collections:
            coll.rows[1][1]["owner"] = "bea"
    result = manager.passage_neighbors(owner="ada", **ARGS)
    assert result["status"] == {"deleted": "missing", "foreign": "missing",
                                "unordered": "unordered"}.get(kind, "conflict")
    assert result["before"] is result["after"] is None


def test_api_is_scoped_private_and_distinguishes_unavailable_index(store):
    manager, _ = store
    app = FastAPI()
    app.include_router(setup_rag_trace_routes())
    url = "/api/rag/neighbors"
    with TestClient(app) as client:
        app.dependency_overrides[require_user] = lambda: ""
        assert client.post(url, json=ARGS).status_code == 403
        app.dependency_overrides[require_user] = lambda: "ada"
        response = client.post(url, json={**ARGS, "owner": "bea"})
        assert response.json()["before"]["id"] == "prior"
        assert "no-store" in response.headers["cache-control"]
        assert client.post(url, json={**ARGS, "expected_chunk_id": 0}).json()["status"] == "conflict"
        assert client.post(url, json={**ARGS, "expected_locator": "p1"}).json()["status"] == "ok"
        assert client.post(url, json={**ARGS, "expected_chunk_id": False}).status_code == 422
        assert client.post(url, json={**ARGS, "passage_id": " "}).status_code == 400
        manager.vector_rag._healthy = False
        assert client.post(url, json=ARGS).status_code == 503


def test_mcp_requires_configured_owner_and_both_identifiers(store, monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers.rag_server import call_tool

    def call(**args):
        return asyncio.run(call_tool("manage_rag", {"action": "neighbors", "owner": "bea", **args}))[0].text

    monkeypatch.delenv("ODYSSEUS_MCP_RAG_OWNER", raising=False)
    assert "ODYSSEUS_MCP_RAG_OWNER" in call(**ARGS)
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")
    assert "passage_id" in call(document_source=SOURCE)
    assert json.loads(call(**ARGS))["after"]["id"] == "next"
    assert json.loads(call(**ARGS, expected_locator="p2"))["status"] == "conflict"
    assert json.loads(call(**ARGS, expected_chunk_id=0))["status"] == "conflict"
