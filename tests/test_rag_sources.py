"""The source picker pages over scoped metadata, never over passage search hits."""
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


class Metadata:
    def __init__(self, rows):
        self.rows = rows
        self.reads = []

    def get(self, *, where, include, limit, offset):
        assert where == {"owner": "ada"} and include == ["metadatas"]
        self.reads.append(offset)
        page = self.rows[offset:offset + limit]
        return {"ids": [key for key, _, _ in page],
                "metadatas": [{"owner": owner, "source": source, "extra": "secret"}
                              for _, owner, source in page]}


@pytest.fixture
def rag(monkeypatch):
    manager = RAGManager.__new__(RAGManager)
    store = manager.vector_rag = VectorRAG.__new__(VectorRAG)
    store._healthy = True
    rows = [("1", "ada", r"Sur\Guía.pdf"), ("2", "ada", "Norte/Guía.pdf"),
            ("3", "bea", "private.txt"), ("4", "", "old.txt"), ("5", "ada", " ")]
    store._lanes = [
        SimpleNamespace(name="one", collection=Metadata(rows)),
        SimpleNamespace(name="two", collection=Metadata(rows + [("6", "ada", r"Sur\Guía.pdf"),
                                                                ("7", "ada", "A.txt")])),
    ]
    monkeypatch.setattr("src.rag_singleton.get_rag_manager", lambda: manager)
    return manager


def test_source_counts_across_lanes_and_stable_pages(rag):
    page = rag.list_sources(owner="ada", query="guia pdf", limit=1)
    assert page == {"sources": [{"source": "Norte/Guía.pdf", "filename": "Guía.pdf", "passages": 1}],
                    "total": 2, "offset": 0, "limit": 1}
    other = rag.list_sources(owner="ada", query="GUIA", limit=1, offset=1)
    assert other["sources"] == [{"source": r"Sur\Guía.pdf", "filename": "Guía.pdf", "passages": 2}]
    assert rag.list_sources(owner="ada", query="sur/guia")["sources"] == other["sources"]
    assert rag.list_sources(owner="ada", offset=4)["sources"] == []


def test_merge_all_metadata_pages_before_filtering(rag):
    coll = rag.vector_rag._lanes[0].collection
    coll.rows.extend((str(i), "ada", "tail.md") for i in range(10, 2010))
    assert rag.list_sources(owner="ada", query="tail")["sources"][0]["passages"] == 2000
    assert coll.reads == [0, 1000, 2000]


@pytest.mark.parametrize("opts", [{"owner": ""}, {"limit": 51}, {"offset": -1},
                                  {"query": None}, {"limit": True}, {"query": "x" * 513}])
def test_bad_filters_fail_before_access(rag, opts):
    with pytest.raises(ValueError):
        rag.list_sources(**{"owner": "ada", **opts})
    assert not rag.vector_rag._lanes[0].collection.reads


def test_api_is_scoped_private_and_distinguishes_empty_from_offline(rag):
    app = FastAPI()
    app.include_router(setup_rag_trace_routes())
    app.dependency_overrides[require_user] = lambda: "ada"
    url = "/api/rag/sources"
    with TestClient(app) as client:
        response = client.get(url, params={"owner": "bea"})
        assert response.json()["total"] == 3 and "secret" not in response.text
        assert "no-store" in response.headers["cache-control"]
        assert client.get(url + "?query=private").json()["total"] == 0
        assert client.get(url + "?limit=0").status_code == 422
        rag.vector_rag._healthy = False
        assert client.get(url).status_code == 503
        app.dependency_overrides[require_user] = lambda: ""
        assert client.get(url).status_code == 403


def test_mcp_lists_sources_only_for_configured_owner(rag, monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers.rag_server import call_tool

    def sources(**opts):
        args = {"action": "sources", "owner": "bea", **opts}
        return asyncio.run(call_tool("manage_rag", args))[0].text

    monkeypatch.delenv("ODYSSEUS_MCP_RAG_OWNER", raising=False)
    assert "ODYSSEUS_MCP_RAG_OWNER" in sources()
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")
    assert json.loads(sources(limit=1, offset=1))["sources"][0]["source"] == "Norte/Guía.pdf"
    assert "Invalid" in sources(limit=False)
    rag.vector_rag._healthy = False
    assert "unavailable" in sources()
