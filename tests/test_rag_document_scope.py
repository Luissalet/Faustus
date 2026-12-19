"""Exact document retrieval must narrow candidates before the top-k cut."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.embedding_lanes import EmbeddingLane
from src.rag_manager import RAGManager
from src.rag_vector import VectorRAG


SOURCE = "archive A/manual.pdf"
WHERE = {"$and": [{"owner": "ada"}, {"source": SOURCE}]}


class Collection:
    def __init__(self, fail):
        self.fail = fail
        self.filters = []

    def count(self):
        return 42

    def get(self, *, where, include):
        self.filters.append(where)
        # Even a backend ignoring its filter must not contribute another
        # user's text, a file with the same basename or an unowned copy.
        return {"ids": ["decoy", "other", "unowned", "target"],
                "metadatas": [{"owner": "ada", "source": "archive B/manual.pdf"},
                              {"owner": "bea", "source": SOURCE}, {"source": SOURCE},
                              {"owner": "ada", "source": SOURCE, "locator": "p4"}],
                "documents": ["lamp"] * 4}

    def query(self, **kwargs):
        if self.fail:
            self.filters.append(kwargs["where"])
            raise OSError("no embeddings")
        rows = self.get(where=kwargs["where"], include=kwargs["include"])
        rows["distances"] = [0.0, 0.0, 0.0, 0.3]
        return {key: [values] for key, values in rows.items()}


def manager(collection):
    encoder = SimpleNamespace(encode=lambda texts, **kwargs: [[1.0, 0.0]])
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [EmbeddingLane("test", encoder, collection, "docs", "test", "", 2, "demo")]
    wrapper = RAGManager.__new__(RAGManager)
    wrapper.vector_rag = rag
    return wrapper


@pytest.mark.parametrize("fail,strict", [(False, False), (False, True), (True, False)])
def test_scope_precedes_ranking_and_survives_fallback(monkeypatch, fail, strict):
    from src import rag_vector
    monkeypatch.setattr(rag_vector, "get_setting", lambda *args: pytest.fail("unscoped backend"))
    collection = Collection(fail)
    hits = manager(collection).search("lamp", k=1, owner="ada", document_source=SOURCE, strict=strict)
    assert collection.filters == [WHERE] * (2 if fail else 1)
    assert [r["id"] for r in hits] == ["target"]
    assert hits[0]["metadata"]["locator"] == "p4"


def test_invalid_scope_cannot_widen_search():
    with pytest.raises(ValueError):
        manager(Collection(False)).search("lamp", owner="ada", document_source=" ")


def test_scoped_mcp_search_keeps_server_owner_and_reports_budget(monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers import rag_server
    from src import rag_singleton
    collection = Collection(False)
    monkeypatch.setattr(rag_singleton, "get_rag_manager", lambda: manager(collection))
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")
    args = {"action": "search", "query": "lamp", "owner": "bea",
            "document_source": SOURCE, "include_context": True}
    result = asyncio.run(rag_server.call_tool("manage_rag", args))
    hit, = json.loads(result[0].text)["results"]
    assert hit["id"] == "target" and hit["used"] and hit["context_chars"] == 4
    args["document_source"] = " "
    assert "non-empty" in asyncio.run(rag_server.call_tool("manage_rag", args))[0].text
    assert collection.filters == [WHERE]
