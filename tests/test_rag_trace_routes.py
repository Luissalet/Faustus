"""RAG trace routes: the retrieval the chat does, the cut it applies and the answer of the default model, in one reply."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import rag_trace_routes as R


class FakeRag:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def search(self, query, k=5, owner=None):
        self.calls.append((query, k, owner))
        return self.rows[:k]


def row(n, similarity, text, filename="manual.md"):
    return {"id": f"doc_{n}", "document": text, "similarity": similarity, "vector_similarity": similarity, "keyword_score": 0.0,
            "metadata": {"filename": filename, "source": f"/docs/{filename}", "chunk_id": n}}


@pytest.fixture
def client(monkeypatch):
    rows = [row(1, 0.82, "The lamp was first lit in 1887."), row(2, 0.41, "The tower is 42 metres high."), row(3, 0.2, "Unrelated text."),
            row(4, 0.9, "Sixth by rank is never used."), row(5, 0.9, "x"), row(6, 0.9, "Beyond the chat depth.")]
    rag = FakeRag(rows)
    import src.rag_singleton as singleton
    monkeypatch.setattr(singleton, "get_rag_manager", lambda: rag)
    app = FastAPI()
    app.include_router(R.setup_rag_trace_routes())
    c = TestClient(app)
    c.rag = rag
    return c


def test_search_returns_the_passages_in_order_and_marks_what_the_chat_would_use(client):
    out = client.post("/api/rag/search", json={"query": "When was the lamp lit?", "k": 6}).json()
    assert [r["id"] for r in out["results"]] == [f"doc_{n}" for n in range(1, 7)]
    assert out["threshold"] == pytest.approx(0.35)
    assert [r["used"] for r in out["results"]] == [True, True, False, True, True, False]      # below the threshold, and beyond the chat's five
    assert out["results"][0]["filename"] == "manual.md" and out["results"][0]["text"].startswith("The lamp")
    assert client.rag.calls[0][1] == 6
    assert "context" not in out and "context_chars" not in out


def test_context_can_be_empty_without_retrieving_twice(client):
    out = client.post("/api/rag/search", json={"query": "q", "threshold": 1, "include_context": True}).json()
    assert out["results"] and out["context"] == "" and out["context_chars"] == 0
    assert len(client.rag.calls) == 1


def test_a_threshold_given_in_the_request_replaces_the_chat_one(client):
    out = client.post("/api/rag/search", json={"query": "q", "k": 3, "threshold": 0.5}).json()
    assert [r["used"] for r in out["results"]] == [True, False, False]


def test_answer_sends_the_used_passages_to_the_default_model(client, monkeypatch):
    seen = {}

    def fake_call(url, model, messages, **kwargs):
        seen.update(url=url, model=model, messages=messages, kwargs=kwargs)
        return " In 1887. "

    import src.endpoint_resolver as resolver
    import src.llm_core as llm_core
    monkeypatch.setattr(resolver, "resolve_endpoint", lambda prefix: ("http://model.invalid/v1", "test-model", {"X": "1"}))
    monkeypatch.setattr(llm_core, "llm_call", fake_call)
    out = client.post("/api/rag/answer", json={"query": "When was the lamp lit?", "k": 3}).json()
    assert out["answer"] == "In 1887." and out["model"] == "test-model" and out["context_passages"] == 2
    context = seen["messages"][1]["content"]
    assert "The lamp was first lit in 1887." in context and "The tower is 42 metres high." in context and "Unrelated text." not in context
    assert seen["messages"][-1] == {"role": "user", "content": "When was the lamp lit?"}
    assert seen["messages"][0]["role"] == "system"


def test_without_a_used_passage_the_model_gets_no_context(client, monkeypatch):
    seen = {}
    import src.endpoint_resolver as resolver
    import src.llm_core as llm_core
    monkeypatch.setattr(resolver, "resolve_endpoint", lambda prefix: ("http://model.invalid/v1", "test-model", None))
    monkeypatch.setattr(llm_core, "llm_call", lambda url, model, messages, **kw: seen.update(messages=messages) or "The documents do not contain it.")
    out = client.post("/api/rag/answer", json={"query": "q", "k": 3, "threshold": 0.99}).json()
    assert out["context_passages"] == 0 and len(seen["messages"]) == 2


def test_the_store_being_down_is_a_503_and_an_unknown_source_a_400(client, monkeypatch):
    import src.rag_singleton as singleton
    monkeypatch.setattr(singleton, "get_rag_manager", lambda: None)
    assert client.post("/api/rag/search", json={"query": "q"}).status_code == 503
    assert client.post("/api/rag/search", json={"query": "q", "source": "elsewhere"}).status_code == 400


def test_brain_source_returns_whole_notes(client, monkeypatch):
    from src.brain import notes
    monkeypatch.setattr(notes, "search", lambda owner, q, limit=20: [{"path": "Notes/a.md", "title": "A", "snippet": "…", "score": 3.2},
                                                                    {"path": "Notes/b.md", "title": "B", "snippet": "…", "score": 1.1}][:limit])
    monkeypatch.setattr(notes, "read_note", lambda owner, path: {"content": f"content of {path}"})
    out = client.post("/api/rag/search", json={"query": "q", "k": 2, "source": "brain"}).json()
    assert [r["id"] for r in out["results"]] == ["Notes/a.md", "Notes/b.md"]
    assert out["results"][0]["text"] == "content of Notes/a.md" and all(r["used"] for r in out["results"])


def test_source_is_exact_and_cannot_be_applied_to_notes(client, monkeypatch):
    seen = {}
    def search(query, **options):
        seen.update(options)
        return []

    monkeypatch.setattr(R, "effective_user", lambda request: "ada")
    monkeypatch.setattr(client.rag, "search", search)
    args = {"query": "lamp", "document_source": "A/manual.md", "owner": "bea"}
    out = client.post("/api/rag/search", json=args).json()
    assert out["document_source"] == "A/manual.md"
    assert seen == {"k": 5, "owner": "ada", "document_source": "A/manual.md"}
    for invalid in ({"source": "brain"}, {"query": " "}, {"document_source": " "}):
        assert client.post("/api/rag/search", json={**args, **invalid}).status_code == 400


def test_partial_context_matches_real_chat_snippets_and_answer(client, monkeypatch):
    from types import SimpleNamespace
    from src import endpoint_resolver, llm_core, rag_context
    from src.chat_processor import ChatProcessor

    client.rag.rows = [row(1, .9, "first"), row(2, .8, "🧭áOUTSIDE"), row(3, .9, "HIDDEN")]
    client.rag.rows[1]["metadata"]["locator"] = "p. 7"
    expected = "Relevant documents:\n\n[manual.md]\nfirst\n\n---\n\n[manual.md p. 7]\n🧭á"
    monkeypatch.setattr(rag_context, "CONTEXT_CHARS", len(expected))
    seen = {}
    monkeypatch.setattr(endpoint_resolver, "resolve_endpoint", lambda _: ("http://example.invalid", "test", {}))
    monkeypatch.setattr(llm_core, "llm_call", lambda u, m, messages, **kw: seen.update(messages=messages) or "ok")
    args = {"query": "lamp", "include_context": True}
    preview = client.post("/api/rag/search", json=args).json()
    assert not seen and len(client.rag.calls) == 1
    trace = client.post("/api/rag/answer", json=args).json()
    for data in (preview, trace):
        assert data["context"] == expected + "\n[Truncated]"
        assert data["context_chars"] == len(data["context"])
    assert trace["context_passages"] == 2
    assert [(r["context_status"], r["context_chars"], r["used"]) for r in trace["results"]] == [
        ("full", 5, True), ("partial", 2, True), ("context_limit", 0, False)]
    processor = ChatProcessor(memory_manager=None, personal_docs_manager=SimpleNamespace(rag_manager=client.rag))
    preface, sources, _ = processor.build_context_preface("lamp", SimpleNamespace(), use_memory=False, use_skills=False)
    assert [src["snippet"] for src in sources] == ["first", "🧭á"]
    for messages in (preface, seen["messages"]):
        content = "".join(msg["content"] for msg in messages)
        assert expected + "\n[Truncated]" in content
        assert "HIDDEN" not in content and "OUTSIDE" not in content


def test_note_preview_budget_and_rank_are_distinct(client, monkeypatch):
    from src.brain import notes
    monkeypatch.setattr(notes, "search", lambda *a, **kw: [{"path": str(i)} for i in range(6)])
    monkeypatch.setattr(notes, "read_note", lambda *a: {"content": "a" * 4500})
    data = client.post("/api/rag/search", json={"query": "q", "source": "brain", "k": 6,
                                                "include_context": True}).json()
    assert data["context"].endswith("\n[Truncated]") and "[3]" not in data["context"]
    rows = data["results"]
    assert all(r["note_truncated"] for r in rows)
    assert [r["context_status"] for r in rows] == ["full", "full", "partial", "context_limit", "context_limit", "rank_limit"]


def test_a_heading_alone_never_counts_as_evidence(monkeypatch):
    from src import rag_context
    rows = rag_context.document_passages([row(1, .9, "first"), row(2, .9, "next", "other")], .35)
    first = "Relevant documents:\n\n[manual.md]\nfirst"
    monkeypatch.setattr(rag_context, "CONTEXT_CHARS", len(first + "\n\n---\n\n[other]\n"))
    assert rag_context.pack_context(rows) == first + "\n[Truncated]"
    assert not rows[1]["used"] and rows[1]["context_chars"] == 0
