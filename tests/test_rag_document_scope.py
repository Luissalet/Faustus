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
    data = json.loads(result[0].text)
    assert data["context"] == "Relevant documents:\n\n[manual.pdf p4]\nlamp"
    assert data["context_chars"] == len(data["context"])
    hit, = data["results"]
    assert hit["id"] == "target" and hit["used"] and hit["context_chars"] == 4
    args["document_source"] = " "
    assert "non-empty" in asyncio.run(rag_server.call_tool("manage_rag", args))[0].text
    assert collection.filters == [WHERE]


def indexed_manager(*collections):
    from tests.helpers.embedding_lanes import FakeEmbedder
    rag = VectorRAG.__new__(VectorRAG)
    rag._healthy = True
    rag._lanes = [EmbeddingLane(c.name, FakeEmbedder(2, "test", "local"), c, c.name,
                                "test", "", 2, "demo") for c in collections]
    return rag


def test_identical_text_can_be_cited_and_deleted_by_source(monkeypatch):
    from tests.helpers.embedding_lanes import FakeCollection
    collection = FakeCollection("index")
    rag = indexed_manager(collection)
    monkeypatch.setattr(rag, "_collections_for_delete", rag._active_collections)
    first = {"source": SOURCE, "owner": "ada"}
    second = {**first, "source": "archive B/manual.pdf"}
    assert rag.add_document("lamp", first)
    assert rag.add_document("lamp", second)
    assert rag.add_document("lamp", first)
    assert collection.count() == 2
    assert rag.delete_by_source(SOURCE) == 1
    assert collection.get()["metadatas"] == [second]


def test_batch_keeps_one_row_per_source_and_owner_across_retries():
    from tests.helpers.embedding_lanes import FakeCollection
    collection = FakeCollection("index")
    rag = indexed_manager(collection)
    docs = [("lamp", {"owner": owner, "source": source})
            for owner in ("ada", "bea") for source in (SOURCE, "B/manual.pdf")]
    result = rag.add_documents_batch(docs + docs)
    assert result["added_count"] == 4 and result["failed_count"] == 0
    assert rag.add_documents_batch(docs[::-1])["added_count"] == 0
    assert collection.count() == 4
    other = FakeCollection("second")
    indexed_manager(other).add_documents_batch(docs[::-1])
    assert set(other.rows) == set(collection.rows)


def test_legacy_citation_stays_stable_including_a_new_embedding_lane():
    from tests.helpers.embedding_lanes import FakeCollection
    from src.rag_vector import _generate_doc_id
    old, new = FakeCollection("existing"), FakeCollection("new")
    rag = indexed_manager(old, new)
    prior = _generate_doc_id("lamp", "ada")
    metadata = {"source": SOURCE, "owner": "ada", "locator": "p7"}
    old.add(ids=[prior], embeddings=[[1., 1.]], documents=["lamp"], metadatas=[metadata])
    alternate = {**metadata, "source": "B/manual.pdf"}
    assert rag.add_document("lamp", alternate)
    assert rag.add_document("lamp", metadata)
    assert old.count() == new.count() == 2
    assert set(old.rows) == set(new.rows)
    assert new.rows[prior]["metadata"] == metadata
    assert rag.add_documents_batch([("lamp", alternate), ("lamp", metadata)])["added_count"] == 0


def test_sourceless_id_remains_stable_beside_a_sourced_copy():
    from tests.helpers.embedding_lanes import FakeCollection
    from src.rag_vector import _generate_doc_id
    collection = FakeCollection("index")
    rag = indexed_manager(collection)
    assert rag.add_document("lamp", {"owner": "ada"})
    assert _generate_doc_id("lamp", "ada") in collection.rows
    assert rag.add_document("lamp", {"owner": "ada", "source": SOURCE})
    assert collection.count() == 2


def test_a_failed_source_lookup_is_not_a_successful_write(monkeypatch):
    from tests.helpers.embedding_lanes import FakeCollection
    collection = FakeCollection("index")
    rag = indexed_manager(collection)

    def offline(**kwargs):
        raise OSError("offline")

    monkeypatch.setattr(collection, "get", offline)
    assert not rag.add_document("lamp", {"source": SOURCE})
    assert collection.count() == 0


def test_temporary_read_failure_cannot_create_a_second_id(monkeypatch):
    from tests.helpers.embedding_lanes import FakeCollection
    from src.rag_vector import _generate_doc_id
    old, new = FakeCollection("existing"), FakeCollection("new")
    rag = indexed_manager(old, new)
    prior = _generate_doc_id("lamp", "ada")
    metadata = {"source": SOURCE, "owner": "ada"}
    old.add(ids=[prior], embeddings=[[1., 1.]], documents=["lamp"], metadatas=[metadata])
    with monkeypatch.context() as patch:
        def offline(**kwargs):
            raise OSError("offline")
        patch.setattr(old, "get", offline)
        assert not rag.add_document("lamp", metadata)
        assert new.count() == 0
    assert rag.add_document("lamp", metadata)
    assert set(old.rows) == set(new.rows) == {prior}


def test_rename_preserves_citation_and_reused_name_accepts_independent_batch(monkeypatch):
    from tests.helpers.embedding_lanes import FakeCollection

    class RenamableCollection(FakeCollection):
        def get(self, where=None, **kwargs):
            if where and "rag_identity" in where:
                wanted = where["rag_identity"]["$in"]
                ids = [key for key, row in self.rows.items() if row["metadata"].get("rag_identity") in wanted]
                return super().get(ids=ids, **kwargs)
            return super().get(where=where, **kwargs)

        def update(self, ids, metadatas):
            for key, metadata in zip(ids, metadatas):
                self.rows[key]["metadata"] = metadata

    collection = RenamableCollection("index")
    rag = indexed_manager(collection)
    monkeypatch.setattr(rag, "_collections_for_delete", rag._active_collections)
    meta = {"source": SOURCE, "owner": "ada"}
    assert rag.add_document("lamp", meta)
    prior, = collection.rows
    assert rag.rename_owner("ada", "bea")["success"]
    assert rag.add_document("lamp", {**meta, "owner": "bea"})
    assert list(collection.rows) == [prior]
    batch = [("lamp", meta), ("different", meta)]
    assert rag.add_documents_batch(batch)["added_count"] == 2
    assert rag.add_documents_batch(batch)["added_count"] == 0
    assert collection.count() == 3
    assert collection.rows[prior]["metadata"]["owner"] == "bea"
    assert "rag_identity" not in meta
