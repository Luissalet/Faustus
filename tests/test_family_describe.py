"""The label of a hoard:// link: ``GET /api/family/open/describe?uri=`` (src/family_memory.py ``describe``).

Studio shows «app · title» instead of the bare URI. The title comes from the memory's ``where`` and the app's name from
the Hub's app list; the answer is short-deadlined, cached per URI, and never opens anything. All data here is invented.
"""
from __future__ import annotations

import time

import pytest

from src import family_memory as fm

URI = "hoard://kafka/document/41"


class Where:
    def __init__(self):
        self.calls = []
        self.envelope = {"ok": True, "kind": None, "error": None,
                         "data": {"ok": True, "uri": URI, "title": "Invented  boiler\ninvoice", "app": "kafka"}}
        self.delay = 0.0

    def __call__(self, uri, timeout_s):
        self.calls.append((uri, timeout_s))
        if self.delay:
            time.sleep(self.delay)
        return self.envelope


class Hub:
    def __init__(self):
        self.calls = []

    def __call__(self, method, path, body=None, timeout=3.0):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/api/apps"):
            return 200, {"apps": [{"id": "kafka", "name": "Kafka's Hoard"}]}
        return 404, {"ok": False}


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    fm._reset_for_tests()
    fm.forget_descriptions()
    where, hub = Where(), Hub()
    monkeypatch.setattr(fm, "where_call", where)
    monkeypatch.setattr(fm, "hub_call", hub)
    yield where, hub
    fm.forget_descriptions()
    fm._reset_for_tests()


def test_a_known_item_gets_its_title_and_app_name_and_is_cached(fakes):
    where, _ = fakes
    status, body = fm.describe(URI)
    assert status == 200
    assert body["ok"] and body["known"] is True and body["reason"] is None
    assert body["title"] == "Invented boiler invoice"
    assert body["app"] == "kafka" and body["app_name"] == "Kafka's Hoard"
    assert body["kind"] == "document" and body["id"] == "41"
    status, again = fm.describe(URI + "#page=2")
    assert again["cached"] is True and again["title"] == body["title"]
    assert len(where.calls) == 1 and where.calls[0][0] == URI


def test_the_title_may_be_nested_one_result_down(fakes):
    where, _ = fakes
    where.envelope = {"ok": True, "data": {"result": {"ok": True, "title": "Invented minutes"}}}
    assert fm.describe(URI)[1]["title"] == "Invented minutes"


@pytest.mark.parametrize("envelope, reason", [
    ({"ok": True, "data": {"ok": False, "error": "missing"}}, "not_found"),
    ({"ok": False, "kind": "tool_error", "error": "No visible item", "data": None}, "not_found"),
    ({"ok": False, "kind": "hub_down", "error": "hub unreachable", "data": None}, "memory_unavailable"),
    ({"ok": False, "kind": "timeout", "error": "timeout", "data": None}, "timeout"),
])
def test_an_unknown_item_keeps_the_app_and_says_why(fakes, envelope, reason):
    where, _ = fakes
    where.envelope = envelope
    status, body = fm.describe(URI)
    assert status == 200 and body["ok"] is True
    assert body["title"] is None and body["known"] is False and body["reason"] == reason
    assert body["app_name"] == "Kafka's Hoard"


def test_a_slow_memory_is_cut_at_the_deadline(fakes, monkeypatch):
    where, _ = fakes
    monkeypatch.setattr(fm, "DESCRIBE_DEADLINE_S", 0.2)
    where.delay = 1.0
    started = time.monotonic()
    status, body = fm.describe(URI)
    assert time.monotonic() - started < 0.8
    assert status == 200 and body["reason"] == "timeout" and body["title"] is None


def test_a_failure_is_cached_briefly_not_for_the_full_time(fakes, monkeypatch):
    where, _ = fakes
    where.envelope = {"ok": False, "kind": "hub_down", "error": "x", "data": None}
    fm.describe(URI)
    with fm._describe_lock:  # noqa: SLF001
        expires = fm._describe_cache[URI][0]  # noqa: SLF001
    assert expires - time.monotonic() <= fm.DESCRIBE_FAIL_CACHE_S + 0.1


@pytest.mark.parametrize("bad", ["", "https://example.org/x", "hoard://", "hoard://Kafka/doc/1", "file:///etc/passwd",
                                 "hoard://kafka/doc"])
def test_anything_but_a_family_link_is_refused_without_asking(fakes, bad):
    where, hub = fakes
    assert fm.describe(bad) == (400, {"ok": False, "error": "bad_uri"})
    assert where.calls == [] and hub.calls == []


def test_the_route_is_for_an_administrator_and_answers_the_label(fakes, monkeypatch):
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    import routes.hoard_hub_routes as hr
    admins = {"ok": True}

    def require_admin(request):
        if not admins["ok"]:
            raise HTTPException(403, "admin only")

    monkeypatch.setattr(hr, "require_admin", require_admin)
    app = FastAPI()
    app.include_router(hr.setup_hoard_hub_routes())
    client = TestClient(app)
    r = client.get("/api/family/open/describe", params={"uri": URI})
    assert r.status_code == 200 and r.json()["title"] == "Invented boiler invoice"
    assert client.get("/api/family/open/describe", params={"uri": "javascript:alert(1)"}).status_code == 400
    admins["ok"] = False
    assert client.get("/api/family/open/describe", params={"uri": URI}).status_code == 403
