"""The Studio picker and stdio client share the App Dock HTTP catalogue."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    import uvicorn
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from routes import app_dock_routes as routes
    from src import app_dock

    rows = [{"id": name.lower(), "name": name + "'s Hoard", "state": state, "icon": False,
             "url": "about:blank", "purpose": purpose, "bridge": False, "launchable": True}
            for name, state, purpose in [("Darwin", "running", "Discoveries"), ("Writer", "down", "Borradores"),
                                         ("Vitruvius", "unknown", "Diseño gráfico")]]
    listing = {"apps": rows, "available": True, "stale": True}
    opened = []

    async def open_app(session, app, **kwargs):
        opened.append(app)
        return {"app_id": app, "name": app, "url": "about:blank"}

    monkeypatch.setattr(routes, "require_admin", lambda _: None)
    monkeypatch.setattr(app_dock, "list_apps", lambda: listing)
    monkeypatch.setattr(app_dock, "open_app", open_app)
    app = FastAPI()
    app.include_router(routes.setup_app_dock_routes())
    app.mount("/", StaticFiles(directory=tmp_path, html=True))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                time.sleep(.025)
            assert server.started
            yield url, listing, opened
        finally:
            server.should_exit = True
            thread.join(5)


def test_stdio_catalog(catalog):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    url, listing, opened = catalog

    async def query():
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp_servers/app_dock_server.py")],
                                       env={"FAUSTUS_INTERNAL_API_URL": url, "PYTHONUTF8": "1"})
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                schemas = (await session.list_tools()).tools
                schema = next(t for t in schemas if t.name == "app_view")
                assert "catalog" in schema.inputSchema["properties"]["scope"]["enum"]
                result = await session.call_tool("app_view", {"session": "example", "scope": "catalog",
                                                              "query": "diseno vitruvius", "running_only": False})
                assert not result.isError, result
                data = json.loads(result.content[0].text)
                assert data["apps"] == [listing["apps"][2]] and data["stale"]
                result = await session.call_tool("app_view", {"session": "example", "scope": "catalog", "running_only": True})
                assert json.loads(result.content[0].text)["apps"] == [listing["apps"][0]]
    asyncio.run(query())
    assert not opened


def test_react_picker(catalog, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    if not shutil.which("node") or not (ROOT / "node_modules/esbuild").is_dir():
        pytest.skip("Install Studio dependencies for browser tests")
    url, listing, opened = catalog
    source = """
      import {createRoot} from 'react-dom/client';
      import './studio/src/styles/tokens.css';
      import './studio/src/styles/base.css';
      import './studio/src/styles/components.css';
      import AppDock from './studio/src/screens/studio/AppDock';
      createRoot(document.querySelector('main')).render(<AppDock sessionId="test" onMessage={() => {}} />);
    """
    build = """require('esbuild').buildSync({stdin: {contents: process.argv[1], loader:'tsx', resolveDir:process.cwd()},
      jsx:'automatic', bundle:true, outfile:process.argv[2], define:{'process.env.NODE_ENV':'"production"'}})"""
    subprocess.run(["node", "-e", build, source, str(tmp_path / "panel.js")], cwd=ROOT, check=True, timeout=60)
    (tmp_path / "index.html").write_text("""
        <html data-theme="dark"><meta charset="utf-8"><link rel="stylesheet" href="/panel.css">
        <main class="fs-app" style="display:flex;width:100%;height:100vh"></main><script src="/panel.js"></script>
    """, encoding="utf-8")
    with pw.sync_playwright() as p:
        with p.chromium.launch(channel="chrome", headless=True) as browser:
            page = browser.new_page(viewport={"width": 375, "height": 720})
            page.set_default_timeout(7000)
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script("localStorage.setItem('faustus_studio_lang','es')")
            page.goto(url)
            page.get_by_text("Se muestra la última lista", exact=False).wait_for()
            page.get_by_test_id("app-dock-app-vitruvius").get_by_text("Desconocido").wait_for()
            page.get_by_role("button", name="Fijar Writer's Hoard").click()
            page.reload()
            assert "Writer" in page.locator(".fs-appdock__name").first.inner_text()
            page.get_by_role("button", name="Fijadas").click()
            assert page.locator(".fs-appdock__row").count() == 1
            box = page.get_by_test_id("app-dock-filter")
            box.fill("---")
            box.press("Enter")
            box.clear()
            page.get_by_role("button", name="En marcha", exact=True).click()
            assert page.locator(".fs-appdock__name").all_text_contents() == ["Darwin's Hoard"]
            page.get_by_role("button", name="Todas", exact=True).click()
            assert page.locator(".fs-appdock__picker").evaluate("e => e.scrollWidth <= e.clientWidth")
            if os.environ.get("APP_DOCK_SHOT"):
                page.locator(".fs-appdock__picker").screenshot(path=os.environ["APP_DOCK_SHOT"])
            box.fill("diseno vitruvius")
            listing["stale"] = False
            page.get_by_role("button", name="Actualizar aplicaciones").click()
            page.get_by_text("Se muestra la última lista", exact=False).wait_for(state="hidden")
            assert box.input_value() == "diseno vitruvius" and not opened
            box.press("Enter")
            page.get_by_test_id("app-dock-frame").wait_for()
            assert opened == ["vitruvius"] and not errors
