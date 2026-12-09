"""Every brain and family-memory route refuses a caller without credentials.

The brain (``/api/brain/*``), the family routes (``/api/family/*``) and the
central-memory reads hold the owner's notes, entities and the family's items.
A request from the network that carries no session cookie and no token must
end in 401/403, never in data. The family observer still reads
``GET /api/family/fleet`` with the Hub's own credential, and only that route.

The probe boots the real app from app.py in a subprocess (app.py has
import-time side effects), like tests/test_localhost_bypass_acts_as_admin.py,
and walks the routes the app actually registers, so a route added later is
covered without touching this test.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PREFIXES = ("/api/brain", "/api/family", "/api/memory/central", "/api/mopple")


def _probe(tmp_path, extra_env=None):
    env = os.environ.copy()
    env.update({
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "CHROMADB_CONNECT_TIMEOUT": "0.01",
        "CHROMADB_HOST": "127.0.0.1",
        "CHROMADB_PORT": "9",
        "DATABASE_URL": f"sqlite:///{tmp_path / 'app.db'}",
        "ODYSSEUS_DATA_DIR": str(tmp_path),
        "ODYSSEUS_DISABLE_MCP": "1",
        "OPENAI_API_KEY": "",
        "PYTHONPATH": str(ROOT),
        "PYTHON_DOTENV_DISABLED": "1",
    })
    env.update(extra_env or {})
    probe = textwrap.dedent(
        """
        import asyncio
        import json
        import re

        from starlette.routing import Route

        import app as app_module

        PREFIXES = %r


        class _AuthManager:
            is_configured = True
            users = {"example-admin": {"is_admin": True}}

            @staticmethod
            def validate_token(_token):
                return False

            @staticmethod
            def get_username_for_token(_token):
                return None


        app_module.auth_manager = _AuthManager()
        app = app_module.app
        app.state.auth_manager = app_module.auth_manager


        def _concrete(path):
            return re.sub(r"\\{[^}]+\\}", "x", path)


        async def _call(method, path, headers=(), client="192.0.2.10"):
            sent = []
            done = False

            async def receive():
                nonlocal done
                if done:
                    return {"type": "http.disconnect"}
                done = True
                body = b"{}" if method in ("POST", "PUT", "PATCH") else b""
                return {"type": "http.request", "body": body, "more_body": False}

            async def send(message):
                sent.append(message)

            hdrs = [(b"content-type", b"application/json")] + [(k.encode(), v.encode()) for k, v in headers]
            scope = {
                "type": "http", "http_version": "1.1", "method": method, "scheme": "http",
                "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"uri=hoard%%3A%%2F%%2Fx%%2Fy",
                "headers": hdrs, "client": (client, 4321), "server": ("testserver", 80), "app": app,
            }
            try:
                await asyncio.wait_for(app(scope, receive, send), timeout=20)
            except Exception as exc:  # noqa: BLE001
                return "error:" + type(exc).__name__
            start = next((m for m in sent if m["type"] == "http.response.start"), None)
            return start["status"] if start else None


        def _walk(routes, prefix=""):
            # FastAPI keeps an included router as one lazy entry; its own routes are underneath.
            for route in routes:
                inner = getattr(route, "original_router", None)
                if inner is not None:
                    context = getattr(route, "include_context", None)
                    yield from _walk(inner.routes, prefix + (getattr(context, "prefix", "") or ""))
                elif isinstance(route, Route) or hasattr(route, "methods"):
                    yield prefix + getattr(route, "path", ""), getattr(route, "methods", None)


        async def main():
            seen = {}
            for path, methods in _walk(app.routes):
                if not any(path == p or path.startswith(p + "/") for p in PREFIXES):
                    continue
                for method in sorted(methods or ("GET",)):
                    if method in ("HEAD", "OPTIONS"):
                        continue
                    key = method + " " + path
                    seen[key] = await _call(method, _concrete(path))
            fleet_wrong_bearer = await _call("GET", "/api/family/fleet", [("authorization", "Bearer not-the-hub")])
            print("RESULT=" + json.dumps({"routes": seen, "fleet_wrong_bearer": fleet_wrong_bearer}, sort_keys=True))


        asyncio.run(main())
        """ % (PREFIXES,)
    )
    result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=240, check=False)
    assert result.returncode == 0, result.stderr[-4000:]
    line = next((ln for ln in result.stdout.splitlines() if ln.startswith("RESULT=")), None)
    assert line is not None, result.stdout[-4000:]
    return json.loads(line[len("RESULT="):])


def test_brain_and_family_routes_refuse_a_caller_without_credentials(tmp_path):
    got = _probe(tmp_path)
    routes = got["routes"]
    # the walk found the surfaces it is meant to guard
    assert "GET /api/brain/status" in routes, sorted(routes)
    assert "GET /api/family/memory/status" in routes, sorted(routes)
    assert "GET /api/family/open" in routes, sorted(routes)
    assert sum(1 for k in routes if k.split(" ", 1)[1].startswith("/api/brain/")) >= 30, sorted(routes)
    open_routes = {k: v for k, v in routes.items() if v not in (401, 403)}
    assert not open_routes, open_routes
    assert got["fleet_wrong_bearer"] == 401
