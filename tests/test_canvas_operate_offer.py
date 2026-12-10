"""A canvas turn offers the canvas operations up front, and a write refused for a stale session is replayed once."""

from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

from src import hoard_copilot_turn as turn
from src.mcp_manager import _session_rejected


def test_canvas_turn_offers_operations_and_selection_in_the_first_round():
    assert {"app_project_canvas_operate", "app_project_selection"} <= turn._CANVAS_TOOLS
    assert "app_project_canvas_operate" in turn._CANVAS_EDITS
    assert "app_project_selection" not in turn._CANVAS_EDITS


def test_session_terminated_means_the_request_never_ran():
    refused = McpError(ErrorData(code=32600, message="Session terminated"))
    assert _session_rejected(refused)
    assert _session_rejected(ExceptionGroup("one", [refused]))
    assert not _session_rejected(McpError(ErrorData(code=-32603, message="Internal error")))
    assert not _session_rejected(ConnectionError("lost"))
