"""Document names in MCP listings stay literal when rendered as Markdown."""
import asyncio
from types import SimpleNamespace

import pytest


def test_list_keeps_paths_and_markdown_punctuation_on_one_line(monkeypatch):
    pytest.importorskip("mcp")
    from mcp_servers import rag_server

    def inventory(owner, query):
        assert query == ""
        assert owner == "ada"
        return [{"name": r"Manuales\[guía](v2) y _faro_.txt"},
                {"name": "a``b.txt"}, {"name": "`name.txt"}, {"name": "one\n- two.txt"}], [r"C:\Books"]

    monkeypatch.setenv("ODYSSEUS_MCP_RAG_OWNER", "ada")
    monkeypatch.setattr(rag_server, "_initialized", True)
    monkeypatch.setattr(rag_server, "_personal_docs_manager", SimpleNamespace(list_inventory=inventory))
    out, = asyncio.run(rag_server.call_tool("manage_rag", {"action": "list"}))
    assert [line for line in out.text.splitlines() if line.startswith("  - ")] == [
        r"  - `C:\Books`", r"  - `Manuales\[guía](v2) y _faro_.txt`",
        "  - ```a``b.txt```", "  - `` `name.txt ``", r"  - `one\n- two.txt`",
    ]
