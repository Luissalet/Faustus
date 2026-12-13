"""The delivery walkthrough is reachable: the HTTP route is mounted, the built-in MCP server is
registered and the turn summary shows its button (it existed only as unused files before)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_route_is_mounted_in_the_app():
    from fastapi.testclient import TestClient
    from app import app
    client = TestClient(app)
    # Mounted: any answer but «no such route» (auth or a missing Prospero connection are fine here).
    for method, path in (("post", "/api/task-walkthrough"), ("get", "/api/task-walkthrough/job1/video")):
        response = getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
        assert not (response.status_code == 404 and "resource.not_found" in response.text), (path, response.text[:200])


def test_builtin_mcp_server_is_registered():
    from src import builtin_mcp
    script, _label = builtin_mcp._BUILTIN_SERVERS["task_walkthrough"]
    assert (ROOT / script).is_file()


def test_turn_summary_renders_the_button():
    source = (ROOT / "studio" / "src" / "screens" / "studio" / "Transcript.tsx").read_text(encoding="utf-8")
    assert "import { WalkthroughButton }" in source and "<WalkthroughButton answer=" in source
