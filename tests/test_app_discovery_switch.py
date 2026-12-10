"""Offline checks for the application discovery process switch."""
import asyncio
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from routes import connector_routes
from scripts import measure_canvas_turn
from src import connector_discovery as discovery, connector_migration, hoard_copilot_turn


PORT = 45671
URL = f"http://127.0.0.1:{PORT}"
PRESET = SimpleNamespace(id="synthetic", app_url_default=URL)
CONTEXT = {"origin": {"app_id": "synthetic"}}


@pytest.fixture
def observed(monkeypatch):
    calls = Counter()
    probe = discovery.probe

    def listeners():
        calls["listening_ports"] += 1
        return [discovery.ListeningPort(port=PORT)]

    async def spy_probe(*args, **kwargs):
        calls["probe"] += 1
        return await probe(*args, **kwargs)

    class Client:
        def __init__(self, **kwargs):
            calls["httpx_client"] += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return None

        async def get(self, url, **kwargs):
            assert url.startswith(URL + "/")
            calls["httpx_get"] += 1
            return httpx.Response(200, json={"service": "synthetic"})

        async def post(self, url, **kwargs):
            if url.endswith("/connect?automatic=true"):
                calls["connect"] += 1
                return httpx.Response(200, json={"connected": True})
            assert url.endswith("/adopt")
            calls["adopt"] += 1
            return httpx.Response(200, json={"id": "synthetic"})

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(discovery, "listening_ports", listeners)
    monkeypatch.setattr(discovery, "probe", spy_probe)
    monkeypatch.setattr(discovery, "health_paths", lambda: ["/api/health"])
    monkeypatch.setattr(discovery, "_known_tokens", lambda: [])
    monkeypatch.setattr(discovery, "match_preset", lambda health, title: "synthetic" if health else None)
    monkeypatch.setattr(discovery, "_shared_probes", {})
    monkeypatch.setattr(discovery, "_listing_cache", {})
    monkeypatch.setattr(hoard_copilot_turn, "_CONNECT_TRIED", {})
    return calls, probe


def test_disabled_discovery_never_reaches_the_listeners_or_http_client(monkeypatch, observed):
    calls, real_probe = observed
    monkeypatch.setenv("FAUSTUS_APP_DISCOVERY", "0")

    async def check():
        nearby = await discovery.discover()
        found = await discovery.find_app(PRESET)
        migration = await connector_migration._default_finder_factory()(PRESET)
        known = await connector_migration._identifies(PRESET, URL)
        explicit = await real_probe(URL)
        assert not calls, dict(calls)
        assert nearby == [] and found is None and migration is None and not known
        assert explicit == {"health": None, "title": "", "latency_ms": None}

    asyncio.run(check())


@pytest.mark.parametrize("has_saved_connector", [True, False])
def test_panel_does_not_reconnect_adopt_or_scan_when_disabled(monkeypatch, observed, has_saved_connector):
    calls, _ = observed
    monkeypatch.setenv("FAUSTUS_APP_DISCOVERY", "0")

    async def find(preset_id):
        return await discovery.find_app(PRESET)

    result = asyncio.run(hoard_copilot_turn.connect_origin_app(
        SimpleNamespace(), CONTEXT, find=find,
        connectors_of=lambda _: [{"id": "synthetic"}] if has_saved_connector else [],
        presets=[{"id": "synthetic"}],
    ))
    assert not calls, dict(calls)
    assert result == ""


def test_explicit_adoption_is_rejected_before_enumerating_ports(monkeypatch, observed):
    calls, _ = observed
    monkeypatch.setenv("FAUSTUS_APP_DISCOVERY", "0")
    monkeypatch.setattr(connector_routes, "require_admin", lambda request: None)
    router = connector_routes.setup_connector_routes(SimpleNamespace())
    endpoint = next(route.endpoint for route in router.routes if route.path == "/api/app-connectors/adopt")

    class Request:
        async def json(self):
            return {"port": PORT}

    with pytest.raises(HTTPException) as error:
        asyncio.run(endpoint(Request()))
    assert not calls, dict(calls)
    assert error.value.status_code == 403


@pytest.mark.parametrize("has_saved_connector", [True, False])
def test_default_discovery_still_connects_or_adopts(monkeypatch, observed, has_saved_connector):
    calls, _ = observed
    monkeypatch.delenv("FAUSTUS_APP_DISCOVERY", raising=False)

    async def find(preset_id):
        return await discovery.find_app(PRESET)

    result = asyncio.run(hoard_copilot_turn.connect_origin_app(
        SimpleNamespace(), CONTEXT, find=find,
        connectors_of=lambda _: [{"id": "synthetic"}] if has_saved_connector else [],
        presets=[{"id": "synthetic"}],
    ))
    if has_saved_connector:
        assert result == "connected"
        assert calls == {"httpx_client": 1, "connect": 1}
    else:
        assert result == "adopted"
        assert calls == {"listening_ports": 1, "probe": 1, "httpx_client": 2, "httpx_get": 2, "adopt": 1}


def test_measurement_agent_refuses_boot_without_explicit_isolation(monkeypatch):
    monkeypatch.delenv("FAUSTUS_APP_DISCOVERY", raising=False)
    reached = []
    monkeypatch.setattr(measure_canvas_turn, "restrict_children", lambda *args: reached.append("guard"))
    monkeypatch.setattr(measure_canvas_turn.runpy, "run_path", lambda *args, **kwargs: reached.append("launch"))
    monkeypatch.setenv("FAUSTUS_DIR", "synthetic")
    monkeypatch.setattr(measure_canvas_turn.sys, "argv", ["synthetic"])

    with pytest.raises(RuntimeError, match="FAUSTUS_APP_DISCOVERY=0"):
        measure_canvas_turn.boot_child("agent", ".", ".", 45672, 45673, URL)
    assert reached == []

def _forbid_cluster(monkeypatch):
    from src import sparks

    def forbidden(*args, **kwargs):
        raise AssertionError("the isolated profile reached the cluster or its settings")

    for name in ("config", "_update", "_request", "_call", "_endpoints_from_prometheus", "_disable_managed", "_set_default"):
        monkeypatch.setattr(sparks, name, forbidden)
    return sparks


def test_disabled_discovery_skips_cluster_catalog_sync(monkeypatch):
    monkeypatch.setenv("FAUSTUS_APP_DISCOVERY", "0")
    sparks = _forbid_cluster(monkeypatch)

    assert sparks.sync() == {"ok": False, "error": "discovery_disabled", "action": "none"}


def test_disabled_discovery_never_starts_the_cluster_sync_loop(monkeypatch):
    monkeypatch.setenv("FAUSTUS_APP_DISCOVERY", "0")
    sparks = _forbid_cluster(monkeypatch)

    async def no_sleep(seconds):
        raise AssertionError("the sync loop waited instead of returning")

    monkeypatch.setattr(sparks.asyncio, "sleep", no_sleep)
    assert asyncio.run(asyncio.wait_for(sparks.sync_loop(), 1)) is None


def test_default_discovery_keeps_cluster_sync(monkeypatch):
    from src import sparks

    monkeypatch.delenv("FAUSTUS_APP_DISCOVERY", raising=False)
    seen = []

    def config():
        seen.append("config")
        return {"enabled": False, "endpoints": {}}

    monkeypatch.setattr(sparks, "config", config)
    monkeypatch.setattr(sparks, "_disable_managed", lambda ids: seen.append("disable"))
    monkeypatch.setattr(sparks, "effective_default", lambda: {})

    assert sparks.sync()["error"] == "disabled"
    assert seen == ["config", "disable"]
