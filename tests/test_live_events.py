"""src/live_events.py: what is told to each chat, numbered and kept for the window that comes back, over one connection."""
from __future__ import annotations

import asyncio
import json

import pytest

from src import app_dock, live_events, surfaces


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for where in (live_events, app_dock, surfaces):
        where.reset_for_tests()
    monkeypatch.setattr(live_events, "GRACE_S", 0.05)
    yield
    for where in (live_events, app_dock, surfaces):
        where.reset_for_tests()


def _routes(monkeypatch, beat=0.05):
    import routes.live_events_routes as lr
    monkeypatch.setattr(lr, "require_admin", lambda request: None)
    monkeypatch.setattr(lr, "HEARTBEAT_S", beat)
    return {r.path: r.endpoint for r in lr.setup_live_events_routes().routes}


class Req:
    gone = False

    async def is_disconnected(self):
        return self.gone


async def _hear(endpoint, chats, since="", *, during=None, turns=3):
    """The events of a connection: ``[(name, data)]``, until so many beats have gone by."""
    req, out, beats = Req(), [], 0
    resp = await endpoint(req, chats=chats, since=since)
    async for chunk in resp.body_iterator:
        for block in chunk.strip().split("\n\n"):
            lines = dict(line.split(": ", 1) for line in block.split("\n"))
            out.append((lines.get("event", "message"), json.loads(lines["data"])))
        if out[-1][0] == "live.beat":
            beats += 1
            if beats == 1 and during:
                await during()
            req.gone = beats >= turns
    return out


def told(events):
    return [(d["chat"], d["from"], d["event"]) for name, d in events if name == "message"]


def test_one_connection_hears_the_dock_and_the_surfaces_of_all_its_chats(monkeypatch):
    route = _routes(monkeypatch)["/api/live/events"]

    async def work():
        assert app_dock.has_host("a") and surfaces.has_host("b") and not app_dock.has_host("c")
        surfaces.emit("b", "open", {"kind": "hoja", "id": "h1"})
        app_dock.dock("a", "darwin", "Darwin", "http://x")
        surfaces.emit("c", "open", {"kind": "hoja", "id": "not ours"})
        surfaces.emit("a", "cursor", {"id": "h1", "state": "idle"})

    async def go():
        heard = await _hear(route, "a,b,a, ", during=work)
        assert app_dock.has_host("a")                                          # the next window takes its place in the meantime
        await asyncio.sleep(0.12)
        return heard
    heard = asyncio.run(go())
    assert heard[0][0] == "live.stream" and heard[0][1] == {"boot": live_events.BOOT, "from": 0, "gap": False}
    assert [(n, d["chat"], d["docked"]["app_id"]) for n, d in heard[1:3]] == [("live.hello", "a", None), ("live.hello", "b", None)]
    assert told(heard) == [("b", "surface", "open"), ("a", "dock", "open"), ("a", "surface", "cursor")]
    assert not app_dock.has_host("a") and not surfaces.has_host("b")


def test_who_comes_back_is_told_what_went_by_once_and_in_order(monkeypatch):
    routes = _routes(monkeypatch)
    surfaces.emit("a", "open", {"id": 1})
    at = f"{live_events.BOOT}.{live_events.newest()}"
    surfaces.emit("a", "patch", {"id": 1, "rev": 2})
    surfaces.emit("a", "cursor", {"x": 1})                                     # only for who was looking
    surfaces.emit("z", "open", {"id": 9})
    app_dock.dock("a", "darwin", "Darwin", "http://x")
    heard = asyncio.run(_hear(routes["/api/live/events"], "a", at, turns=1))
    assert told(heard) == [("a", "surface", "patch"), ("a", "dock", "open")] and heard[0][1]["gap"] is False
    assert heard[-1] == ("live.beat", {"last": live_events.newest()})
    body = json.loads(asyncio.run(routes["/api/live/events/since"](Req(), chats="a", since=at)).body)
    assert [e["event"] for e in body["events"]] == ["patch", "open"] and body["last"] == live_events.newest() and body["gap"] is False


def test_what_is_not_kept_or_is_of_another_boot_has_to_be_read_again(monkeypatch):
    routes = _routes(monkeypatch)
    monkeypatch.setattr(live_events, "KEEP", 3)
    for n in range(5):
        surfaces.emit("a", "meta", {"n": n})
    surfaces.emit("b", "meta", {})
    for since, chats, gap in ((f"{live_events.BOOT}.1", "a", True), (f"{live_events.BOOT}.1", "b", False), ("other.2", "b", True), (f"{live_events.BOOT}.900", "b", True), ("", "a", False)):
        body = json.loads(asyncio.run(routes["/api/live/events/since"](Req(), chats=chats, since=since)).body)
        assert body["gap"] is gap, (since, chats)
        assert bool(body["events"]) is (chats == "b" and not gap)
    assert live_events.record("dock", "a", "odd", {"loop": object()}) == live_events.newest()


def test_a_call_half_way_is_not_lost_when_another_window_takes_the_turn(monkeypatch):
    """The window that listened closes: the call goes on waiting, and the next one finds it, once."""
    route = _routes(monkeypatch)["/api/live/events"]
    monkeypatch.setattr(live_events, "GRACE_S", 1.0)

    async def go():
        app_dock.dock("a", "darwin", "Darwin", "http://x")
        first = live_events.Listener(["a"])
        app_dock.report("a", ready=True)
        at = f"{live_events.BOOT}.{live_events.newest()}"
        first.leave()
        call = asyncio.create_task(app_dock.call("a", "click", {}))
        await asyncio.sleep(0.05)
        heard = await _hear(route, "a", at, turns=1)
        calls = [d["data"] for n, d in heard if n == "message" and d["event"] == "call"]
        assert len(calls) == 1 and not call.done()
        assert app_dock.resolve("a", calls[0]["id"], True, "done")
        assert (await call) == {"ok": True, "result": "done"}
        again = await _hear(route, "a", at, turns=1)
        assert not [1 for n, d in again if n == "message" and d["event"] == "call"]        # it has been answered already
    asyncio.run(go())


def test_with_nobody_left_a_call_ends_at_once_and_does_not_wait_for_its_time(monkeypatch):
    async def go():
        app_dock.dock("a", "darwin", "Darwin", "http://x")
        only = live_events.Listener(["a"])
        app_dock.report("a", ready=True)
        call = asyncio.create_task(app_dock.call("a", "click", {}))
        await asyncio.sleep(0.02)
        only.leave()
        return await asyncio.wait_for(call, 2)
    assert asyncio.run(go())["error"]["code"] == "no_host"


def test_the_route_wants_chats_and_is_not_cut_for_taking_long(monkeypatch):
    route = _routes(monkeypatch)["/api/live/events"]
    assert asyncio.run(route(Req(), chats=" , ")).status_code == 400
    from pathlib import Path
    app = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
    assert '"/api/live/events",' in app and "setup_live_events_routes()" in app
    studio = Path(__file__).resolve().parents[1] / "studio" / "src"
    for rel in ("adapters/appDock.ts", "adapters/surfaces.ts"):
        assert "new EventSource(" not in (studio / rel).read_text(encoding="utf-8"), rel
