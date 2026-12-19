"""Filter inventory before display limits, after applying owner exclusions."""
import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.middleware import require_admin
from routes import personal_routes
from src.auth_helpers import require_user
from src.personal_docs import PersonalDocsManager


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "Guías de costa"
    folder.mkdir()
    for i in range(55):
        (folder / f"a-{i:02}.txt").write_text("ordinary")
    for name in ("zzz-faro.md", "zz-private-faro.md"):
        (folder / name).write_text("a note")
    docs = PersonalDocsManager(str(tmp_path))
    docs.add_directory(str(folder), index=False)
    docs.exclude_file(str(folder / "zz-private-faro.md"), owner="ada")
    return docs


def test_inventory_query_matches_all_words_and_normalizes_slashes(library):
    files, dirs = library.list_inventory("ada")
    assert len(files) == 56 and files[-1]["path"].endswith("zzz-faro.md")
    assert library.list_inventory("ada", "  FARO guias ") == ([files[-1]], [])
    assert library.list_inventory("ada", r"costa\zzz-") == ([files[-1]], [])
    assert library.list_inventory("ada", "costa/zzz-") == ([files[-1]], [])
    assert library.list_inventory("ada", "guias DE") == (files, dirs)
    assert library.list_inventory("ada", "costa private") == ([], [])
    assert len(library.list_inventory("bea", "faro")[0]) == 2


def test_inventory_http_keeps_default_response_and_uses_session(library):
    app = FastAPI()
    app.include_router(personal_routes.setup_personal_routes(library, None, True))
    app.dependency_overrides[require_user] = lambda: "ada"
    app.dependency_overrides[require_admin] = lambda: None
    with TestClient(app) as client:
        url = "/api/personal"
        normal = client.get(url).json()
        assert set(normal) == {"files", "directories"}
        query = "faro guías"
        data = client.get(url, params={"query": query, "owner": "bea"}).json()
        assert data == {"files": [normal["files"][-1]], "directories": [], "query": query}
        assert client.get(url, params={"query": "q" * 513}).status_code == 422


def test_mcp_filters_before_fifty_file_limit(library, monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers import rag_server
    monkeypatch.setattr(rag_server, "_initialized", True)
    monkeypatch.setattr(rag_server, "_personal_docs_manager", library)
    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")

    def call(**args):
        result = asyncio.run(rag_server.call_tool("manage_rag", {"action": "list", **args}))
        return result[0].text

    assert "zzz-faro.md" not in call()
    text = call(query="faro guias", owner="bea")
    assert "zzz-faro.md" in text and "private" not in text and "a-00" not in text
    assert "No matching" in call(query="absent")
    assert "Invalid" in call(query="x" * 513)
