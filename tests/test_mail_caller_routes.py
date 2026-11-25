from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import email_routes
from src.hoard_link.mail_helper import HUB_UNAVAILABLE


@pytest.fixture
def settings_api(monkeypatch, tmp_path):
    monkeypatch.setenv("FAUSTUS_DIR", str(tmp_path))
    monkeypatch.setattr(email_routes, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    monkeypatch.setattr(email_routes, "registered_mail_apps", lambda _data_dir: {"kafka": "Kafka", "new": "New app"})
    app = FastAPI()
    app.state.auth_manager = SimpleNamespace(is_admin=lambda name: name == "admin", is_configured=True)

    @app.middleware("http")
    async def fictional_session(request, call_next):
        request.state.current_user = request.headers.get("X-Test-User")
        request.state.api_token = "X-Test-Token" in request.headers
        return await call_next(request)

    app.include_router(email_routes.setup_email_routes())
    with TestClient(app) as client:
        yield client


def test_registered_callers_are_seeded_and_can_be_switched_back(settings_api):
    path = "/api/email/callers"
    headers = {"X-Test-User": "admin"}
    initial = settings_api.get(path, headers=headers).json()["apps"]
    assert initial == [{"id": "kafka", "name": "Kafka", "enabled": True},
                       {"id": "new", "name": "New app", "enabled": False}]
    for allow in (True, False):
        reply = settings_api.put(path, headers=headers, json={"app": "new", "enabled": allow})
        assert reply.status_code == 200
        assert reply.json()["apps"][1]["enabled"] is allow
        assert settings_api.get(path, headers=headers).json() == reply.json()


def test_non_admin_and_bearer_sessions_cannot_write(settings_api):
    path = "/api/email/callers"
    patch = {"app": "new", "enabled": True}
    assert settings_api.put(path, headers={"X-Test-User": "other"}, json=patch).status_code == 403
    assert settings_api.put(path, headers={"X-Test-User": "admin", "X-Test-Token": "yes"}, json=patch).status_code == 403
    assert settings_api.put(path, headers={"X-Test-User": "internal-tool"}, json=patch).status_code == 403
    assert settings_api.get(path, headers={"X-Test-User": "admin"}).json()["apps"][1]["enabled"] is False


def test_invalid_changes_and_hub_unavailability_are_reported(settings_api, monkeypatch):
    path = "/api/email/callers"
    headers = {"X-Test-User": "admin"}
    assert settings_api.put(path, headers=headers, json={"app": "missing", "enabled": True}).status_code == 404
    assert settings_api.put(path, headers=headers, json={"app": "new", "enabled": "false"}).status_code == 422

    def down(_data_dir):
        raise OSError(HUB_UNAVAILABLE)

    monkeypatch.setattr(email_routes, "registered_mail_apps", down)
    reply = settings_api.get(path, headers=headers)
    assert reply.status_code == 503
    assert reply.json()["detail"] == HUB_UNAVAILABLE
