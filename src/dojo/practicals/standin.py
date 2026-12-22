"""A stand-in for the model that follows an errand's own steps, so a house can be tried without a model.

It answers like any chat endpoint and asks Faustus for each step of `solve` with the tools Faustus offers. A tool that is not
offered is looked up once, as a model would. What it finds out is whether the way is open: which tools reach the turn, which
have to be looked up, which calls are refused or stopped by an approval, and which results arrive cut.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.procedures.program import Env, Unresolved

from .cases import Step
from .marking import values

#: What an errand does with the routes of Faustus, as the tool a conversation has for it.
ROUTES = {"POST /api/night-shift/queue": "night_shift_queue"}


def _data(text: str) -> Any:
    """The first whole JSON value in a tool result, or the text."""
    decoder = json.JSONDecoder()
    for at, char in enumerate(text[:6000]):
        if char in "{[":
            try:
                return decoder.raw_decode(text[at:])[0]
            except ValueError:
                continue
    return text


class StandIn:
    def __init__(self, steps: Sequence[Step], env: Env, app_of: Callable[[str], str], model: str = "stand-in"):
        self.steps = [s for s in steps if s.tool]
        self.said = "\n".join(str(s.say) for s in steps if s.say)
        self.env, self.app_of = env, app_of
        self.at, self.pending, self.report = 0, "", []     # type: ignore[var-annotated]
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the name http.server asks for
                self._json({"object": "list", "data": [{"id": model, "object": "model", "max_model_len": 262144}]})

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                offered = [t["function"]["name"] for t in body.get("tools") or []]
                if not body.get("stream") or not offered:
                    return self._json({"id": "x", "object": "chat.completion", "model": model, "choices": [
                        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]})
                with outer._lock:
                    name, args, text = outer.next(body.get("messages") or [], offered)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                if name:
                    call = {"index": 0, "id": f"call_{time.time_ns() % 10 ** 12}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
                    self._event({"role": "assistant", "tool_calls": [call]})
                    self._event({}, "tool_calls")
                else:
                    self._event({"role": "assistant", "content": text})
                    self._event({}, "stop")
                self.wfile.write(b"data: [DONE]\n\n")

            def _event(self, delta: Dict[str, Any], finish: Optional[str] = None) -> None:
                self.wfile.write(("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "model": model, "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish}]}, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()

            def _json(self, value: Any) -> None:
                raw = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/chat/completions"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- the next thing to do -----------------------------------------------------------------------------------------
    def _offered(self, app: str, tool: str, names: List[str]) -> str:
        same = [n for n in names if n == tool or n.endswith("__" + tool)]
        return next((n for n in same if self.app_of(n) == app), "") or next((n for n in same if n == tool or n.startswith("mcp__family__")), "")

    def next(self, messages: Sequence[Dict[str, Any]], offered: List[str]) -> tuple:
        """(tool, arguments, "") or ("", {}, what to say)."""
        result = next((m for m in reversed(messages) if m.get("role") == "tool"), {}).get("content") or ""
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        if self.pending == "call":
            step = self.steps[self.at]
            if step.id:
                self.env.results[step.id] = _data(text)
            self.report[-1]["result"] = text[:400]
            self.at += 1
            self.pending = ""
        while self.at < len(self.steps):
            step = self.steps[self.at]
            app, _dot, tool = step.tool.partition(".")
            tool = ROUTES.get(tool, tool)
            try:
                # A model only knows what the schema says: the proposal is the one its conversation has open.
                args = {k: v for k, v in values(step.args, self.env).items() if not k.startswith("_")}
            except Unresolved as exc:
                self.report.append({"tool": tool, "app": app, "found": "", "error": f"a result it needs did not arrive whole: {exc}"})
                self.at += 1
                self.pending = ""
                continue
            name = self._offered(app, tool, offered)
            if not name and self.pending != "lookup" and "lookup_tools" in offered:
                self.pending = "lookup"
                return "lookup_tools", {"query": tool.replace("_", " "), "names": [tool]}, ""
            found = "" if not name else "looked up" if self.pending == "lookup" else "offered"
            self.report.append({"tool": tool, "app": app, "found": found, **({} if name else {"error": "the tool did not reach the turn: " + text[-700:]})})
            if not name:
                self.at += 1
                self.pending = ""
                continue
            if name.startswith("mcp__family__"):
                args = {"app": app, **args}
            if tool == "night_shift_queue" and isinstance(args.get("convert"), dict):
                args = {**args, "convert": args["convert"].get("to", "")}
            self.pending = "call"
            return name, args, ""
        return "", {}, str(values(self.said, self.env)) or "Hecho."
