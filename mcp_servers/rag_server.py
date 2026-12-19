"""
rag_server.py

MCP server exposing RAG document management (list, sources, search, add_directory, refresh_directory, remove_directory).
"""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# stdout belongs to the JSON-RPC stream: one print() from the app code this
# server imports would corrupt it and kill the session. The guard
# (src/stdio_guard.py) sends stdout writes to stderr while the session runs.
try:
    from src.stdio_guard import guard as stdout_guard
except Exception:  # pragma: no cover - the server must start regardless
    from contextlib import nullcontext as stdout_guard

server = Server("rag")

_rag_manager = None
_personal_docs_manager = None
_initialized = False


def _list_path(path):
    """Keep each local name on one line and inside a Markdown code span."""
    value = str(path).replace("\r", "\\r").replace("\n", "\\n")
    fence = "`" * (1 + max(map(len, re.findall(r"`+", value)), default=0))
    if value.startswith(("`", " ")) or value.endswith(("`", " ")):
        value = f" {value} "
    return f"{fence}{value}{fence}"


def _ensure_init():
    """Lazy-init RAG managers on first use."""
    global _rag_manager, _personal_docs_manager, _initialized
    if _initialized:
        return
    _initialized = True

    try:
        from src.rag_singleton import get_rag_manager
        _rag_manager = get_rag_manager()
    except Exception:
        pass

    try:
        from src.constants import PERSONAL_DIR
        from src.personal_docs import PersonalDocsManager
        _personal_docs_manager = PersonalDocsManager(PERSONAL_DIR, _rag_manager)
    except Exception:
        pass


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="manage_rag",
            description="Search indexed passages with citations, read neighboring passages, browse sources by filename or folder, list files, or add, refresh and remove indexed directories.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "sources", "search", "neighbors", "add_directory", "refresh_directory", "remove_directory"],
                        "description": "The action to perform",
                    },
                    "query": {"type": "string", "description": "Passage search or optional filename and folder filter for sources and list"},
                    "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "First source index"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20,
                              "description": "Page size for sources"},
                    "k": {"type": "integer", "minimum": 1, "maximum": 50, "default": 5},
                    "document_source": {"type": "string", "minLength": 1,
                                        "description": "Exact source from sources or metadata.source from search. Applies before ranking."},
                    "passage_id": {"type": "string", "minLength": 1,
                                   "description": "For neighbors, use the result id with its exact document_source."},
                    "expected_chunk_id": {"type": "integer", "minimum": 0,
                                          "description": "For neighbors, pass the original metadata.chunk_id to detect moved passages."},
                    "expected_locator": {"type": "string",
                                         "description": "For neighbors, pass the original metadata.locator or an empty string if absent."},
                    "include_context": {"type": "boolean", "default": False,
                                        "description": "Return the assembled context, its character count and the inclusion details of each passage."},
                    "directory": {"type": "string", "description": "Directory path for add, refresh or remove. Refresh reconciles edits and missing files for the configured owner."},
                },
                "required": ["action"],
            },
        )
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name != "manage_rag":
        return [TextContent(type="text", text=f"Unknown tool: {name}")]

    action = arguments.get("action", "")
    if action == "neighbors":
        owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
        if not owner:
            return [TextContent(type="text", text="Set ODYSSEUS_MCP_RAG_OWNER to read adjacent passages.")]
        source, key = arguments.get("document_source"), arguments.get("passage_id")
        if not all(isinstance(s, str) and s.strip() for s in (source, key)):
            return [TextContent(type="text", text="Neighbors requires document_source and passage_id.")]
        from src.rag_singleton import get_rag_manager
        try:
            rag = await asyncio.to_thread(get_rag_manager)
            result = await asyncio.to_thread(rag.passage_neighbors, owner=owner,
                                             document_source=source, passage_id=key,
                                             expected_chunk_id=arguments.get("expected_chunk_id"),
                                             expected_locator=arguments.get("expected_locator"))
        except Exception:
            return [TextContent(type="text", text="Document index unavailable.")]
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    if action == "sources":
        owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
        if not owner:
            return [TextContent(type="text", text="Set ODYSSEUS_MCP_RAG_OWNER to list document sources.")]
        from src.rag_singleton import get_rag_manager
        try:
            rag = await asyncio.to_thread(get_rag_manager)
            result = await asyncio.to_thread(
                rag.list_sources, owner=owner, query=arguments.get("query", ""),
                offset=arguments.get("offset", 0), limit=arguments.get("limit", 20),
            )
        except ValueError:
            return [TextContent(type="text", text="Invalid source filter or page.")]
        except Exception:
            return [TextContent(type="text", text="Document index unavailable.")]
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    if action == "search":
        owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
        if not owner:
            return [TextContent(type="text", text="Set ODYSSEUS_MCP_RAG_OWNER for passage search.")]
        query, k = arguments.get("query"), arguments.get("k", 5)
        if not isinstance(query, str) or not query.strip() or type(k) is not int or not 1 <= k <= 50:
            return [TextContent(type="text", text="Search requires a query and k between 1 and 50.")]
        scope = {}
        if "document_source" in arguments:
            source = arguments["document_source"]
            if not isinstance(source, str) or not source.strip():
                return [TextContent(type="text", text="document_source must be a non-empty source.")]
            scope["document_source"] = source
        from src.rag_singleton import get_rag_manager
        rag = await asyncio.to_thread(get_rag_manager)
        if not rag:
            return [TextContent(type="text", text="RAG manager not available.")]
        rows = await asyncio.to_thread(rag.search, query, k=k, owner=owner, **scope)
        result = {"results": rows}
        if arguments.get("include_context") is True:
            from src.chat_processor import ChatProcessor
            from src.rag_context import document_passages, pack_context

            passages = document_passages(rows, ChatProcessor.RAG_SIMILARITY_THRESHOLD)
            block = pack_context(passages)
            result.update(context=block, context_chars=len(block))
            result["results"] = [
                {**row, "used": passage["used"], "context_chars": passage["context_chars"],
                 "context_status": passage["context_status"]}
                for row, passage in zip(rows, passages)
            ]
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    _ensure_init()
    if action == "list":
        if not _personal_docs_manager:
            return [TextContent(type="text", text="Personal docs manager not available. RAG may not be configured.")]
        try:
            owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
            query = arguments.get("query", "")
            if not isinstance(query, str) or len(query) > 512:
                return [TextContent(type="text", text="Invalid inventory filter.")]
            files, dirs = await asyncio.to_thread(_personal_docs_manager.list_inventory, owner, query=query)

            lines = []
            if dirs:
                lines.append(f"**Indexed directories ({len(dirs)}):**")
                for d in dirs:
                    lines.append(f"  - {_list_path(d)}")
            if files:
                lines.append(f"\n**Indexed files ({len(files)}):**")
                for f in files[:50]:
                    fname = f.get("name", str(f)) if isinstance(f, dict) else str(f)
                    lines.append(f"  - {_list_path(fname)}")
                if len(files) > 50:
                    lines.append(f"  ... and {len(files) - 50} more")
            if not lines:
                message = "No matching files or folders." if query.strip() else "No files or directories indexed in RAG."
                return [TextContent(type="text", text=message)]
            return [TextContent(type="text", text="\n".join(lines))]
        except Exception as e:
            return [TextContent(type="text", text=f"Error: {e}")]

    elif action == "refresh_directory":
        owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
        directory = arguments.get("directory")
        if not owner:
            return [TextContent(type="text", text="Set ODYSSEUS_MCP_RAG_OWNER to refresh a folder.")]
        if not isinstance(directory, str) or not directory.strip():
            return [TextContent(type="text", text="Error: refresh_directory needs a directory path")]
        if not _rag_manager or not _personal_docs_manager:
            return [TextContent(type="text", text="Error: RAG manager not available")]
        try:
            result = await asyncio.to_thread(
                _personal_docs_manager.refresh_directory, os.path.expanduser(directory.strip()),
                owner=owner, rag_manager=_rag_manager,
            )
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        except Exception as exc:
            return [TextContent(type="text", text=f"Error: Failed to refresh directory: {exc}")]

    elif action == "add_directory":
        _dir = arguments.get("directory")
        directory = _dir.strip() if isinstance(_dir, str) else ""
        if not directory:
            return [TextContent(type="text", text="Error: add_directory needs a directory path")]
        # Store an absolute path so indexed `source` metadata is absolute and
        # remove_directory (which abspath-normalizes) can match it later (#1660).
        directory = os.path.abspath(os.path.expanduser(directory))
        if not os.path.isdir(directory):
            return [TextContent(type="text", text=f"Error: Directory not found: {directory}")]
        if not _rag_manager:
            return [TextContent(type="text", text="Error: RAG manager not available")]
        try:
            owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
            options = {"owner": owner} if owner else {}
            result = await asyncio.to_thread(_rag_manager.index_personal_documents, directory, **options)
            if not result.get("success", True):
                return [TextContent(type="text", text=f"Error: {result.get('message', 'Indexing failed')}")]
            indexed = result.get("indexed_count", 0) if isinstance(result, dict) else 0
            # Record the directory so `list` and `remove_directory` can see it.
            # Indexing was just done above, so pass index=False to avoid a second
            # (ownerless) pass. Without this the directory was indexed but never
            # tracked in indexed_directories, so it was invisible/unremovable.
            if _personal_docs_manager and hasattr(_personal_docs_manager, "add_directory"):
                await asyncio.to_thread(_personal_docs_manager.add_directory, directory, index=False, owner=owner)
            failed = result.get("failed_count", 0)
            return [TextContent(type="text", text=f"Directory '{directory}' added to RAG index ({indexed} chunks indexed, {failed} failed)")]
        except Exception as e:
            return [TextContent(type="text", text=f"Error: Failed to index directory: {e}")]

    elif action == "remove_directory":
        _dir = arguments.get("directory")
        directory = _dir.strip() if isinstance(_dir, str) else ""
        if not directory:
            return [TextContent(type="text", text="Error: remove_directory needs a directory path")]
        # Expand ~ to match add_directory, which indexes the expanded path.
        # Without this, removing "~/docs" never matches the stored absolute path.
        directory = os.path.abspath(os.path.expanduser(directory))
        if not _personal_docs_manager or not _rag_manager:
            return [TextContent(type="text", text="Error: Document index unavailable")]
        owner = os.getenv("ODYSSEUS_MCP_RAG_OWNER", "").strip()
        try:
            result = await asyncio.to_thread(_rag_manager.remove_directory, directory, owner=owner)
            if not result.get("success"):
                return [TextContent(type="text", text="Error: Could not verify removal. Retry when the index is available.")]
            if not result["shared"]:
                await asyncio.to_thread(_personal_docs_manager.remove_directory, directory, index=False)
            return [TextContent(type="text", text=f"Removed {result['removed_count']} passages from your index: {directory}")]
        except Exception as e:
            return [TextContent(type="text", text=f"Error: Failed to remove directory: {e}")]

    else:
        return [TextContent(type="text", text=f"Error: Unknown action '{action}'. Use: list, sources, search, neighbors, add_directory, refresh_directory, remove_directory")]


async def run():
    # The guard goes up INSIDE stdio_server(): that context manager wraps the
    # real sys.stdout.buffer when it is entered, so the protocol keeps the
    # handle and everything else is diverted to stderr.
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
