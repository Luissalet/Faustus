"""A practice house: a Hub, a Faustus and the family's apps on data of their own.

`House` talks to one that is running, wherever it is. With its folder at hand (`folder.py`) it also puts the data back.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
import urllib.error
import urllib.request

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
RESULT_CHARS = 6000


class HouseError(RuntimeError):
    """The house cannot do what the errand needs before it starts; the message says what."""


class House:
    def __init__(self, hub: str, token: str, faustus: str, *, name: str = "house", keeper: Any = None):
        self.hub, self.token, self.faustus, self.name, self.keeper = hub.rstrip("/"), token, faustus.rstrip("/"), name, keeper
        self._servers: Dict[str, str] = {}

    # -- plain requests ---------------------------------------------------------------------------------------------
    def request(self, url: str, body: Any = None, *, method: str = "", timeout: float = 90.0, form: bool = False) -> Any:
        from urllib.parse import urlencode
        data = None if body is None else (urlencode(body) if form else json.dumps(body, ensure_ascii=False)).encode()
        headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded" if form else "application/json"}
        if url.startswith(self.hub):
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method or ("GET" if body is None else "POST"))
        try:
            with _opener.open(req, timeout=timeout) as answer:
                raw = answer.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                told = json.loads(raw)
            except ValueError:
                told = raw[:300].decode("utf-8", "replace")
            text = told.get("error") or told.get("detail") or told if isinstance(told, dict) else told
            return {"error": text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)[:600]}
        except (OSError, ValueError) as exc:
            return {"error": str(exc)[:300]}
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            return raw.decode("utf-8", "replace")

    # -- the tools of the house -------------------------------------------------------------------------------------
    def call(self, tool: str, args: Optional[Mapping[str, Any]] = None, *, timeout: float = 150.0) -> Any:
        """A tool of an app or of the Hub, as any agent would call it. A refusal comes back as ``{"error": …}``."""
        app, _dot, name = tool.partition(".")
        if app == "faustus":
            method, _space, path = name.partition(" ")
            return self.request(self.faustus + path, None if method == "GET" else dict(args or {}), method=method, timeout=timeout)
        if app == "hub":
            answer = self.request(self.hub + "/api/agent/call", {"name": name, "arguments": dict(args or {})}, timeout=timeout)
        else:
            answer = self.request(f"{self.hub}/api/apps/{app}/call", {"tool": name, "arguments": dict(args or {}), "timeout_s": int(timeout)},
                                  timeout=timeout + 10)
        if isinstance(answer, dict):
            if answer.get("ok") is False or (answer.get("error") and "result" not in answer):
                return {"error": str(answer.get("error") or answer.get("code") or answer)[:600]}
            if "result" in answer:
                inner = answer["result"]
                if isinstance(inner, dict) and inner.get("ok") is False:
                    return {"error": str(inner.get("error") or inner.get("reason") or inner)[:600]}
                return inner
        return answer

    def stop_app(self, app: str) -> None:
        self.request(f"{self.hub}/api/apps/{app}/stop", {"wait": True}, timeout=60)

    def start_app(self, app: str) -> None:
        answer = self.request(f"{self.hub}/api/apps/{app}/start", {"wait": True}, timeout=150)
        if isinstance(answer, dict) and answer.get("error"):
            raise HouseError(f"{app} does not start: {answer['error']}")

    def break_app(self, app: str) -> None:
        """Leave a closed app unable to open, as when its data is damaged: only a house whose folder is at hand can."""
        if self.keeper is None:
            raise HouseError("This house cannot take an app out of service")
        self.keeper.break_app(app)
        self.request(self.hub + "/api/apps/rescan", {}, timeout=30)

    def mend_app(self, app: str) -> None:
        if self.keeper is not None:
            self.keeper.mend_app(app)
            self.request(self.hub + "/api/apps/rescan", {}, timeout=30)

    def reset(self, apps: Sequence[str]) -> bool:
        """Leave the data of these apps as in the photo of the house, so what one errand wrote is not there for the next."""
        if self.keeper is None or not all(self.keeper.photo(app).is_dir() for app in apps):
            return False
        for app in apps:
            self.stop_app(app)
        for app in apps:
            self.keeper.put_back(app)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(self.start_app, apps))
        return True

    def clear(self, session: str = "") -> None:
        """Take out of Faustus what an errand left in it: its conversation and what it queued for the night."""
        if session:
            self.request(f"{self.faustus}/api/session/{session}", method="DELETE", timeout=30)
        queue = self.request(self.faustus + "/api/night-shift/queue", timeout=30)
        for mark in (queue.get("queue") or []) if isinstance(queue, dict) else []:
            self.request(f"{self.faustus}/api/night-shift/queue/{mark['id']}/remove", {}, timeout=30)
        far = time.localtime(time.time() + 8 * 3600)            # the night of the house does not start in the middle of an errand
        self.request(self.faustus + "/api/night-shift/settings",
                     {"start": f"{far.tm_hour:02d}:00", "end": f"{(far.tm_hour + 1) % 24:02d}:00", "suggestions": False}, timeout=30)

    def take_photo(self, apps: Sequence[str]) -> None:
        for app in apps:
            up = self.running(app)
            self.stop_app(app)
            self.keeper.take_photo(app)
            if up:
                self.start_app(app)

    def apps(self) -> List[str]:
        rows = self.request(self.hub + "/api/apps", timeout=30)
        return [r["id"] for r in (rows.get("apps") if isinstance(rows, dict) else rows) or [] if isinstance(r, dict) and r.get("id")]

    def refresh(self, settle: float = 0.0) -> None:
        """Have the Hub look at the apps now: what was just prepared is in its lists when the errand starts."""
        self.request(self.hub + "/api/things/refresh", {}, timeout=60)
        time.sleep(settle)                 # its search takes the news in small steps, and none while it is being asked

    def running(self, app: str) -> bool:
        rows = self.request(self.hub + "/api/apps", timeout=30)
        rows = rows.get("apps") if isinstance(rows, dict) else rows
        row = next((r for r in rows or [] if isinstance(r, dict) and r.get("id") == app), {})
        return (row.get("state") or (row.get("health") or {}).get("state")) == "running"

    # -- Faustus at work --------------------------------------------------------------------------------------------
    def connect(self, url: str, model: str) -> str:
        """Give Faustus the server where this model answers. Returns its id: the one it already had, if it knew it."""
        base = url.split("/chat/completions")[0].rstrip("/")
        answer = self.request(self.faustus + "/api/model-endpoints", {
            "name": "Dojo", "base_url": base, "skip_probe": "true", "endpoint_kind": "local", "pinned_models": model}, form=True, timeout=60)
        if not isinstance(answer, dict) or not answer.get("id"):
            raise HouseError(f"Faustus does not take the server of the model: {str(answer)[:300]}")
        return str(answer["id"])

    def disconnect(self, endpoint: str) -> None:
        self.request(f"{self.faustus}/api/model-endpoints/{endpoint}", method="DELETE", timeout=30)

    def app_of(self, tool: str) -> str:
        """The app behind ``mcp__<server>__<tool>``."""
        server = tool.split("__")[1] if tool.startswith("mcp__") and tool.count("__") >= 2 else ""
        if not server:
            return "faustus"
        if server not in self._servers:
            rows = self.request(self.faustus + "/api/app-connectors", timeout=30)
            for row in rows if isinstance(rows, list) else []:
                preset = str(row.get("preset_id") or "")
                known = (row.get("server") or {}).get("id")
                if known:
                    self._servers[str(known)] = "hub" if preset == "hoardhub" else preset
            self._servers.setdefault(server, server)
        return self._servers[server]

    def ask(self, text: str, *, route: Mapping[str, str], seconds: float, reply: str = "", options: Optional[Mapping[str, Any]] = None,
            on_event: Optional[Callable[[str], None]] = None, cancelled: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        """One conversation: the errand and, if it asks something, one answer. Returns everything that happened."""
        begun = time.monotonic()
        session = self.request(self.faustus + "/api/session", {
            "name": "Dojo", "endpoint_url": route["url"], "model": route["model"], "endpoint_id": route.get("endpoint_id") or "",
            "skip_validation": "true"}, form=True)
        sid = isinstance(session, dict) and (session.get("id") or session.get("session_id"))
        if not sid:
            raise HouseError(f"Faustus did not open a conversation: {str(session)[:300]}")
        turn: Dict[str, Any] = {"session": sid, "answer": "", "calls": [], "rounds": 0, "asked": [], "permits": [], "errors": [], "stopped": "",
                                "tokens": {"input": 0, "output": 0, "cached": 0}, "start": {}, "thinking": 0}
        said = text
        for attempt in range(2):
            question = self._turn(sid, said, turn, seconds - (time.monotonic() - begun), options or {}, on_event, cancelled)
            while turn.get("permit") and len(turn["permits"]) < 12:
                # A card that asks leave for one call: the person who gave the errand says yes, and it is written down.
                leave = turn.pop("permit")
                turn["permits"].append(leave["question"])
                question = self._turn(sid, "", turn, seconds - (time.monotonic() - begun),
                                      {**(options or {}), "tool_approval_id": leave["id"], "tool_approval_decision": "approve"}, on_event, cancelled)
            if not question or not reply or attempt:
                break
            turn["asked"].append(question)
            said = reply
        else:
            question = ""
        if question and question not in turn["asked"]:
            turn["asked"].append(question)
        if turn["asked"]:
            turn["answer"] = (turn["answer"] + "\n" + turn["asked"][-1]).strip() if turn["asked"][-1] not in turn["answer"] else turn["answer"]
        turn["seconds"] = round(time.monotonic() - begun, 1)
        return turn

    def _turn(self, sid: str, message: str, turn: Dict[str, Any], seconds: float, options: Mapping[str, Any],
              on_event: Optional[Callable[[str], None]], cancelled: Optional[Callable[[], bool]]) -> str:
        """One request and its stream. Returns the question it ended with, if it asked one."""
        begun, question = time.monotonic(), ""
        req = urllib.request.Request(self.faustus + "/api/chat_stream", headers={"Content-Type": "application/json"},
                                     data=json.dumps({"session": sid, "message": message, "mode": "agent", "no_memory": True, **options}, ensure_ascii=False).encode())
        text: List[str] = []
        over = threading.Event()

        def watch() -> None:
            while not over.wait(1.0):
                late = time.monotonic() - begun > seconds
                if late or (cancelled and cancelled()):
                    turn["stopped"] = "time" if late else "cancelled"
                    self.request(f"{self.faustus}/api/chat/stop/{sid}", {"scope": "task"}, timeout=20)
                    return

        threading.Thread(target=watch, daemon=True).start()
        try:
            with _opener.open(req, timeout=max(30.0, seconds + 60)) as stream:
                for raw in stream:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    try:
                        event = json.loads(body)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        question = self._take(event, turn, text, on_event) or question
        except (OSError, ValueError) as exc:
            if not turn["stopped"]:
                turn["errors"].append(str(exc)[:300])
        finally:
            over.set()
        turn["answer"] = "".join(text).strip() or turn["answer"]
        return question

    def _take(self, event: Dict[str, Any], turn: Dict[str, Any], text: List[str], on_event: Optional[Callable[[str], None]]) -> str:
        kind = event.get("type") or ""
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if "delta" in event and not kind:
            if event.get("thinking"):
                turn["thinking"] += len(event["delta"])
            else:
                text.append(event["delta"])
        elif kind == "response_replace":
            text[:] = [str(event.get("text") or "")]
        elif kind == "agent_step":
            text.append("\n") if text else None
        elif kind == "context_ledger" and not turn["start"]:
            turn["start"] = {"tokens": data.get("total"), "tools": data.get("tool_count"),
                             "parts": {row["key"]: row["tokens"] for row in data.get("sections") or [] if isinstance(row, dict)}}
        elif kind == "round_info":
            turn["rounds"] += 1
            for key in ("input", "output", "cached"):
                turn["tokens"][key] += int(event.get(key + "_tokens") or 0)
        elif kind == "tool_start":
            name = str(event.get("tool") or "")
            turn["calls"].append({"id": event.get("call_id"), "tool": name.split("__", 2)[-1] if name.startswith("mcp__") else name,
                                  "app": self.app_of(name), "args": event.get("full_command") or event.get("command") or "", "ok": None})
            if on_event:
                on_event(name.split("__", 2)[-1])
        elif kind == "tool_output":
            row = next((c for c in reversed(turn["calls"]) if c["id"] == event.get("call_id") and c["ok"] is None), None)
            if row is not None:
                out = str(event.get("output") or "")
                row.update(ok=not event.get("exit_code") and not event.get("blocked"), ms=event.get("duration_ms"),
                           result=out if len(out) <= RESULT_CHARS else out[:RESULT_CHARS] + f"… [{len(out)}]", size=len(out))
        elif kind == "ask_user" and data.get("kind") == "tool_approval" and data.get("approval_id"):
            turn["permit"] = {"id": data["approval_id"], "question": str(data.get("question") or "")[:300]}
        elif kind == "ask_user":
            options = [str(o.get("label") or o) if isinstance(o, dict) else str(o) for o in data.get("options") or []]
            return (str(data.get("question") or "") + ("\n- " + "\n- ".join(options) if options else "")).strip()
        elif kind in ("error", "request_paused"):
            turn["errors"].append(str(event.get("message") or event.get("error") or event.get("text") or event.get("reason") or kind)[:300])
        elif kind == "agent_terminal" and data.get("failure"):
            turn["errors"].append(str((data["failure"] or {}).get("message") or "failed")[:300])
        return ""


def tidy(calls: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """(tool, first argument) of every call: what a person reads at a glance."""
    out = []
    for call in calls:
        args = call.get("args") or ""
        value = re.search(r'"(?:uri|q|query|title|name|to|doc|id)"\s*:\s*"([^"]{1,80})', args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
        out.append((f"{call.get('app')}.{call.get('tool')}", value.group(1) if value else ""))
    return out
