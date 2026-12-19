"""Document discovery uses the same matches in the library and in Ctrl+K."""
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def library(monkeypatch):
    from core import database as db
    from routes.document import document_routes
    from routes import unified_search_routes

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.Base.metadata.create_all(engine, tables=[db.Session.__table__, db.Document.__table__])
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(document_routes, "SessionLocal", factory)
    monkeypatch.setattr(db, "SessionLocal", factory)
    monkeypatch.setattr(document_routes, "get_current_user", lambda request: "ada")
    monkeypatch.setattr(unified_search_routes, "effective_user", lambda request: "ada")
    app = FastAPI()
    app.include_router(document_routes.setup_document_routes(None))
    app.include_router(unified_search_routes.setup_unified_search_routes())
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with factory() as conn:
        for key, text in [
            ("b", "base     general. Registro del muelle azul"),
            ("a", "base_especial al 10% en C:/guia"),
            ("hidden", "base_especial al 10%"),
            ("archived", "base_especial al 10%"),
        ]:
            conn.add(db.Document(
                id=key, title="Manual compartido", owner="bea" if key == "hidden" else "ada",
                current_content="Manual compartido. " + "Introducción\n" * 100 + text, is_active=True,
                archived=key == "archived", updated_at=stamp, created_at=stamp, version_count=3 if key == "b" else 1,
            ))
        for kind in ("pdf_source", "pdf_form_source"):
            conn.add(db.Document(
                id=kind, title="Plano", owner="ada", is_active=True, archived=True,
                current_content=f'<!-- {kind} upload_id="asset.pdf" -->\n\n# Plano limpio',
            ))
        conn.commit()
    with TestClient(app) as client:
        yield client
    engine.dispose()


@pytest.mark.parametrize("needle", ["manual base_especial", "10%", "_", "C:/guia"])
def test_search_preview_explains_the_match_in_both_surfaces(library, needle):
    page = library.get("/api/documents/library", params={"search": needle}).json()
    results = library.get("/api/search/all", params={"q": needle, "types": "documents"}).json()
    assert [doc["id"] for doc in page["documents"]] == ["a"]
    assert results["errors"] == {}
    assert [doc["id"] for doc in results["results"]] == ["a"]
    for text in [page["documents"][0]["preview"], results["results"][0]["snippet"]]:
        assert text.startswith("…") and "base_especial al 10%" in text
        assert "C:/guia" in text[:240]


@pytest.mark.parametrize("order", ["alpha", "recent", "oldest"])
def test_equal_keys_have_stable_pages_and_preserve_unfiltered_previews(library, order):
    docs = []
    for offset in range(2):
        data = library.get("/api/documents/library", params={"sort": order, "offset": offset, "limit": 1}).json()
        assert data["total"] == 2
        docs.extend(data["documents"])
    assert [d["id"] for d in docs] == ["a", "b"]
    assert all(d["preview"] == ("Manual compartido. " + "Introducción\n" * 100)[:500] for d in docs)


@pytest.mark.parametrize("order", ["edits", "most-versions"])
def test_sort_by_version_count_accepts_studio_and_legacy_names(library, order):
    data = library.get("/api/documents/library", params={"sort": order}).json()
    assert [doc["version_count"] for doc in data["documents"]] == [3, 1]


def test_excerpt_limits_unicode_and_pdf_metadata():
    from src.document_search import document_preview

    prefix = '<!-- pdf_source upload_id="abc.pdf" -->\n'
    assert document_preview(prefix + "solo texto", "título") == "solo texto"
    assert document_preview(None, "empty") == ""
    late = "inicio\n" * 100 + "Mirador del Faro_de_montaña al 10% con nieve"
    assert document_preview(late, "10%").startswith("…Mirador del Faro_de_montaña al 10%")
    assert document_preview("a\nb\nc\naguja", "aguja") == "…aguja"
    content = "İ" * 1300 + "\n🤖 Faro AZUL\n" + "Texto" * 200
    for limit in (240, 500):
        preview = document_preview(content, "faro azul", limit=limit)
        assert len(preview) <= limit and preview.startswith("…") and preview.endswith("…")
        assert "🤖 Faro AZUL" in preview[:60]
        assert "Faro AZUL" in document_preview(content, "Manualcompartido azul", limit=limit)


@pytest.mark.parametrize("needle", ["manual azul", "azul manual"])
def test_match_in_title_does_not_hide_the_body_hit(library, needle):
    docs = library.get("/api/documents/library", params={"search": needle}).json()["documents"]
    hits = library.get("/api/search/all", params={"q": needle, "types": "documents"}).json()["results"]
    assert "azul" in docs[0]["preview"][:60]
    assert "azul" in hits[0]["snippet"][:60]


def test_hidden_pdf_upload_pointer_is_not_a_search_result(library):
    for needle in ["upload_id", "asset.pdf", "pdf_source", "form_source"]:
        data = library.get("/api/documents/library", params={"search": needle, "archived": True}).json()
        assert data["total"] == 0
    data = library.get("/api/documents/library", params={"search": "limpio", "archived": True}).json()
    assert data["total"] == 2
    assert all("upload_id" not in doc["preview"] for doc in data["documents"])
