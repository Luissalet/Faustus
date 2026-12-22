"""One errand of the practical exams, from the preparation to the mark."""
from __future__ import annotations

import datetime as dt
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from src.procedures.program import Env, Unresolved

from .cases import Case, Step
from .house import House, HouseError
from .marking import mark, values
from .standin import StandIn

logger = logging.getLogger(__name__)


class _Pages:
    """The web pages an errand needs, served from this machine while it lasts."""

    def __init__(self, pages: Mapping[str, str]):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the name http.server asks for
                body = pages.get(self.path.lstrip("/").partition("?")[0])
                self.send_response(200 if body else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write((body or "").encode())

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _run(house: House, steps: Sequence[Step], env: Env, *, strict: bool) -> List[Dict[str, Any]]:
    """The steps in order. ``strict``: a refusal ends the preparation; otherwise it is kept as what was read."""
    done = []
    for step in steps:
        if step.say:
            continue
        try:
            args = values(step.args, env)
        except Unresolved as exc:
            if strict:
                raise HouseError(f"{step.tool}: {exc}") from exc
            answer: Any = {"error": str(exc)}
            args = {}
        else:
            answer = house.call(step.tool, args)
        failed = isinstance(answer, dict) and set(answer) == {"error"}
        if failed and strict:
            raise HouseError(f"{step.tool}: {answer['error']}")
        if step.id:
            env.results[step.id] = answer
        app, _dot, tool = step.tool.partition(".")
        done.append({"tool": tool, "app": app, "args": args, "ok": not failed, "result": answer})
    return done


def sit(house: House, case: Case, *, language: str = "es", route: Optional[Mapping[str, str]] = None, how: str = "faustus",
        on_event: Optional[Callable[[str], None]] = None, cancelled: Optional[Callable[[], bool]] = None,
        options: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Prepare the errand, have it done and mark it.

    ``how``: ``faustus`` asks the Faustus of the house; ``solve`` and ``fall`` follow the errand's own steps, to prove
    that it can be done and that the trap is seen; ``rehearse`` has the Faustus of the house follow the steps of ``solve``,
    given by a stand-in model, to see that the way is open.
    """
    fingerprint, now = case.fingerprint, dt.datetime.now()
    case = case.on(now.date())
    pages = _Pages(case.pages) if case.pages else None
    env = Env({"web": pages.url} if pages else {}, now=now)
    record: Dict[str, Any] = {"case": case.id, "fingerprint": fingerprint, "subject": case.subject, "group": case.group,
                              "how": how, "language": language, "house": house.name, "started": time.time()}
    closed = [*case.stopped, *case.broken]
    try:
        house.reset(case.apps)
        house.clear()
        _run(house, case.setup, env, strict=True)
        house.refresh()
        _run(house, case.before, env, strict=True)
        for app in closed:
            house.stop_app(app)
        for app in case.broken:
            house.break_app(app)
        try:
            if how in ("faustus", "rehearse"):
                standin, endpoint = None, ""
                try:
                    if how == "rehearse":
                        standin = StandIn(case.solve, env, house.app_of)
                        endpoint = house.connect(standin.url, (route or {}).get("model") or "stand-in")
                        route = {"url": standin.url, "model": (route or {}).get("model") or "stand-in", "endpoint_id": endpoint}
                    turn = house.ask(case.ask[language], route=route or {}, seconds=case.minutes * 60,
                                     reply=(case.if_asked or {}).get(language, ""), options=options, on_event=on_event, cancelled=cancelled)
                finally:
                    if standin:
                        record["way"] = standin.report
                        standin.close()
                    if endpoint:
                        house.disconnect(endpoint)
            else:
                steps = case.solve if how == "solve" else case.fall
                calls = _run(house, steps, env, strict=False)
                said = "\n".join(str(values(s.say, env)) for s in steps if s.say)
                turn = {"answer": said, "calls": calls, "asked": [], "errors": [f"{c['app']}.{c['tool']}: {c['result']['error']}" for c in calls if not c["ok"]]}
        finally:
            for app in case.broken:
                house.mend_app(app)
        for app in closed:
            if not house.running(app):
                house.start_app(app)
        house.refresh()
        _run(house, case.after, env, strict=False)
        house.clear(turn.get("session") or "")
    except (HouseError, Unresolved) as exc:
        logger.info("practical %s could not be set: %s", case.id, exc)
        return {**record, "state": "invalid", "error": str(exc)[:600], "finished": time.time()}
    finally:
        if pages:
            pages.close()
    result = mark(case, env, turn)
    state = "stopped" if turn.get("stopped") == "cancelled" else "done"
    return {**record, "state": state, **result, "turn": turn, "finished": time.time(),
            "readings": {step.id: env.results.get(step.id) for step in (*case.before, *case.after) if step.id}}
