"""One connection of events for every window of a browser, in the real Studio: several chats open, all of them alive."""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request

import pytest

from tests.e2e.conftest import _post_json

#: Every stream a window opens, and whatever its chat is told.
WATCH = """(() => { const Real = window.EventSource; window.__es = [];
  window.EventSource = class extends Real { constructor(...a) { super(...a); window.__es.push(this); } }; })()"""
HIDE = """h => { Object.defineProperty(document, 'hidden', {configurable: true, get: () => h});
  document.dispatchEvent(new Event('visibilitychange')); }"""


class Windows:
    def __init__(self, browser, app):
        self.app, self.pages = app, []
        self.context = browser.new_context(viewport={"width": 1300, "height": 850}, locale="en-US")
        self.context.set_default_timeout(15000)
        self.context.add_init_script(WATCH)

    def open(self, chat):
        page = self.context.new_page()
        page.goto(f"{self.app.base}/?s={chat}", wait_until="domcontentloaded")
        page.wait_for_function("c => { const s = window.__faustusLive?.(); return s && s.last >= 0 && s.live; }", arg=chat)
        page.chat = chat
        self.pages.append(page)
        return page

    def streams(self):
        return [u for p in self.pages for u in p.evaluate("__es.filter(s => s.readyState !== 2).map(s => new URL(s.url).pathname)") if u.endswith("/events")]

    def leader(self):
        found = [p for p in self.pages if p.evaluate("__faustusLive().leading")]
        assert len(found) == 1, len(found)
        return found[0]

    def host(self, chat):
        """Whether the server believes that a window shows this chat."""
        return self.get("/api/app-dock/state?session=" + urllib.parse.quote(chat))["host"]

    def get(self, path):
        with urllib.request.urlopen(self.app.base + path, timeout=10) as r:
            return json.loads(r.read())

    def board(self, chat, title):
        return _post_json(self.app.base + "/api/pizarra", {"title": title, "session": chat})


def until(what, seconds=10.0, why=""):
    end = time.monotonic() + seconds
    while not (got := what()):
        assert time.monotonic() < end, why or "it never came"
        time.sleep(0.05)
    return got


@pytest.fixture
def windows(browser, app_server):
    made = Windows(browser, app_server)
    yield made
    made.context.close()


#: The whiteboard that is open beside the chat, by its title.
BOARD = "document.querySelector('.fs-pz-title')?.value ?? ''"


def shows(page, title):
    page.wait_for_function(f"t => {BOARD} === t", arg=title)


def test_six_chats_open_and_all_of_them_answer_and_hear_what_is_theirs(windows, app_server):
    chats = [app_server.new_session(f"live {n}") for n in range(6)]
    for chat in chats:
        windows.open(chat)
    assert windows.streams() == ["/api/live/events"]
    for page in windows.pages:                                       # with two streams each, from the third on nobody answered
        assert page.evaluate("fetch('/api/health?x=' + Math.random()).then(r => r.status)") == 200
    until(lambda: all(windows.host(c) for c in chats), why="the server does not know that each chat is on screen")
    for n, page in enumerate(windows.pages):
        windows.board(chats[n], f"Board of {n}")
    for n, page in enumerate(windows.pages):
        shows(page, f"Board of {n}")                                 # its own, and not what is for another chat


def test_the_one_that_listens_closes_and_the_next_goes_on_from_there(windows, app_server):
    chats = [app_server.new_session(f"relay {n}") for n in range(3)]
    for chat in chats:
        windows.open(chat)
    first = windows.leader()
    rest = [p for p in windows.pages if p is not first]
    windows.pages.remove(first)
    windows.board(rest[0].chat, "Just before")
    first.close()
    windows.board(rest[1].chat, "Just after")                        # nobody listens at this moment
    shows(rest[0], "Just before")
    shows(rest[1], "Just after")
    assert windows.streams() == ["/api/live/events"]
    until(lambda: not windows.host(first.chat), 25, "the chat that was closed still counts as open")
    assert all(windows.host(p.chat) for p in rest)


def test_hidden_it_lets_go_and_on_coming_back_it_is_told_what_went_by(windows, app_server):
    page, other = (windows.open(app_server.new_session(name)) for name in ("seen", "unseen"))
    leader = windows.leader()
    leader.evaluate(HIDE, True)                                      # one is still looked at: it takes it, and the hidden one goes on hearing
    away = other if leader is page else page
    until(lambda: away.evaluate("__faustusLive().leading"), 12)
    windows.board(leader.chat, "While hidden")
    shows(leader, "While hidden")
    assert windows.streams() == ["/api/live/events"]
    away.evaluate(HIDE, True)                                        # nobody looks: no connection at all
    until(lambda: not windows.streams(), 15)
    until(lambda: not windows.host(away.chat), 25)
    windows.board(away.chat, "While away")
    windows.board(leader.chat, "While away too")
    time.sleep(1)
    assert away.evaluate(BOARD) == ""
    away.evaluate(HIDE, False)
    shows(away, "While away")
    leader.evaluate(HIDE, False)
    shows(leader, "While away too")
    assert windows.streams() == ["/api/live/events"]


def test_what_cannot_be_told_any_more_is_read_again(windows, app_server):
    """Faustus started again while nobody looked: a sheet and a board show how they are now, not how they were."""
    page, board = (windows.open(app_server.new_session(name)) for name in ("sheet", "board"))
    sheet = _post_json(app_server.base + "/api/hoja", {"title": "Figures", "session": page.chat})["id"]
    drawn = windows.board(board.chat, "Plan")["id"]
    shows(board, "Plan")

    def change(word):
        _post_json(f"{app_server.base}/api/hoja/{sheet}/edit", {"ops": [{"op": "set", "at": "A1", "values": [[word]]}]})
        _post_json(f"{app_server.base}/api/pizarra/{drawn}/ops", {"ops": [{"op": "add", "type": "sticky", "text": word}], "session": board.chat})

    def reads(word):
        for one in (page, board):
            one.wait_for_function("w => document.body.innerText.split(/\\s+/).includes(w)", arg=word)
    change("before")
    reads("before")
    for one in (page, board):
        one.evaluate(HIDE, True)
    until(lambda: not windows.streams(), 15)
    change("after")
    windows.context.route("**/api/live/events*", lambda route: route.continue_(url=route.request.url.replace("since=", "since=another-boot")))
    for one in (page, board):
        one.evaluate(HIDE, False)
    reads("after")


def test_an_app_beside_a_hidden_chat_can_still_be_used_by_the_agent(windows, app_server):
    """The agent acts through the page: letting go of it would leave the agent without hands."""
    chat = app_server.new_session("docked")
    page = windows.open(chat)
    page.evaluate("c => localStorage.setItem('faustus.appdock.' + c, JSON.stringify({appId: 'demo', name: 'Demo', url: 'http://127.0.0.1:9/'}))", chat)
    page.reload(wait_until="domcontentloaded")
    page.wait_for_function("() => window.__faustusLive?.().live")
    page.evaluate(HIDE, True)
    time.sleep(9)
    assert windows.streams() == ["/api/live/events"] and windows.host(chat)
