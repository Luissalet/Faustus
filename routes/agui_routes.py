"""AG-UI 1.0 for Faustus: ``POST /api/agui`` and ``GET /api/agui/capabilities``.

Any AG-UI client (CopilotKit, the AG-UI Dojo, a terminal client) can drive a
Faustus agent turn through this route. It is a façade over the ordinary chat
endpoint, not a second agent loop: one ``RunAgentInput`` becomes one turn of a
Faustus chat, and the turn's own stream is translated to AG-UI events.

- A thread is a Faustus chat. Its id is derived from the caller and the
  ``threadId``, so the same thread always reaches the same chat and Faustus
  keeps the history (the client's ``messages`` are not replayed: only the
  newest user message is sent, with the run's ``context`` in front of it).
- Text streams as ``TEXT_MESSAGE_*``, the model's reasoning as
  ``REASONING_*``, and every tool call as ``TOOL_CALL_START/ARGS/END`` with its
  ``TOOL_CALL_RESULT``.
- A tool that needs approval ends the run with an ``interrupt`` outcome whose
  id is the approval's id; the next run answers it with
  ``resume: [{interruptId, status, payload}]`` (``payload: {"approved": bool}``
  or ``true``/``false``; ``status: "cancelled"`` denies it).
- A stopped turn ends with a ``cancelled`` outcome, a failure with
  ``RUN_ERROR``. Every message, reasoning span and tool call is closed before
  the terminal event.
- Malformed input is refused with HTTP 422 before any stream opens.
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "1.0"
_THREAD_NAMESPACE = uuid.UUID("6f1c2b0e-7a51-4c1e-9d0b-a6f1d3c2e8b4")

CAPABILITIES: Dict[str, Any] = {
    "identity": {"name": "Faustus", "type": "agent"},
    "transport": {"streaming": True, "resumable": False},
    "tools": {"supported": True, "clientProvided": False, "parallelCalls": True},
    "state": {"snapshots": False, "deltas": False},
    "reasoning": {"supported": True, "streaming": True},
    "humanInTheLoop": {"interrupts": True, "approvals": True},
    "execution": {"serverSideHistory": True},
}


class InputError(ValueError):
    """A ``RunAgentInput`` that cannot start a run."""


def validate_input(body: Any) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise InputError("RunAgentInput must be a JSON object")
    for key in ("threadId", "runId"):
        if not isinstance(body.get(key), str) or not body[key].strip():
            raise InputError(f"{key} must be a non-empty string")
    if not isinstance(body.get("messages"), list):
        raise InputError("messages must be a list")
    for key in ("tools", "context", "resume"):
        if body.get(key) is not None and not isinstance(body[key], list):
            raise InputError(f"{key} must be a list")
    return body


def thread_session_id(owner: Optional[str], thread_id: str) -> str:
    """The Faustus chat a thread maps to: stable for the same caller and thread."""
    return uuid.uuid5(_THREAD_NAMESPACE, f"{owner or ''}\x00{thread_id}").hex


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text").strip()
    return ""


def latest_user_text(body: Dict[str, Any]) -> str:
    for message in reversed(body.get("messages") or []):
        if isinstance(message, dict) and message.get("role") == "user":
            return _text_of(message.get("content")).strip()
    return ""


def with_context(text: str, context: Optional[List[Any]]) -> str:
    lines = [f"- {c.get('description', '')}: {c.get('value', '')}" for c in context or []
             if isinstance(c, dict) and (c.get("description") or c.get("value"))]
    if not lines:
        return text
    return "Context from the application:\n" + "\n".join(lines) + ("\n\n" + text if text else "")


def resume_decision(resume: Optional[List[Any]]) -> Optional[Dict[str, str]]:
    """The approval the first resume entry gives: ``{"id", "decision"}`` or None."""
    for entry in resume or []:
        if not isinstance(entry, dict) or not entry.get("interruptId"):
            continue
        payload = entry.get("payload")
        approved = False
        if entry.get("status") == "resolved":
            if isinstance(payload, bool):
                approved = payload
            elif isinstance(payload, dict):
                approved = bool(payload.get("approved", payload.get("approve", False)))
            elif isinstance(payload, str):
                approved = payload.strip().lower() in ("approve", "approved", "yes", "true")
        return {"id": str(entry["interruptId"]), "decision": "approve_task" if approved else "deny"}
    return None


def _sse(event: Dict[str, Any]) -> str:
    return "data: " + json.dumps({k: v for k, v in event.items() if v is not None}, ensure_ascii=False) + "\n\n"


class Translator:
    """Faustus turn events in, AG-UI events out, with every open item tracked so the run always closes cleanly."""

    def __init__(self, thread_id: str, run_id: str, parent_run_id: Optional[str] = None):
        self.thread_id, self.run_id, self.parent_run_id = thread_id, run_id, parent_run_id
        self.text_id: Optional[str] = None
        self.reasoning_id: Optional[str] = None
        self.open_calls: List[str] = []
        self.started_calls: set = set()
        self.answered_calls: set = set()
        self.streamed_text = False
        self.interrupts: List[Dict[str, Any]] = []
        self.cancelled = False
        self.error: Optional[str] = None

    @staticmethod
    def _id(prefix: str) -> str:
        return f"{prefix}-{uuid.uuid4().hex[:16]}"

    def start(self) -> List[Dict[str, Any]]:
        return [{"type": "RUN_STARTED", "threadId": self.thread_id, "runId": self.run_id,
                 "parentRunId": self.parent_run_id, "protocolVersion": PROTOCOL_VERSION}]

    def _close_text(self) -> List[Dict[str, Any]]:
        if not self.text_id:
            return []
        out = [{"type": "TEXT_MESSAGE_END", "messageId": self.text_id}]
        self.text_id = None
        return out

    def _close_reasoning(self) -> List[Dict[str, Any]]:
        if not self.reasoning_id:
            return []
        rid, self.reasoning_id = self.reasoning_id, None
        return [{"type": "REASONING_MESSAGE_END", "messageId": rid}, {"type": "REASONING_END", "messageId": rid}]

    def _text(self, delta: str) -> List[Dict[str, Any]]:
        if not delta:
            return []
        out = self._close_reasoning()
        if not self.text_id:
            self.text_id = self._id("msg")
            out.append({"type": "TEXT_MESSAGE_START", "messageId": self.text_id, "role": "assistant"})
        out.append({"type": "TEXT_MESSAGE_CONTENT", "messageId": self.text_id, "delta": delta})
        self.streamed_text = True
        return out

    def _reasoning(self, delta: str) -> List[Dict[str, Any]]:
        if not delta:
            return []
        out = self._close_text()
        if not self.reasoning_id:
            self.reasoning_id = self._id("rsn")
            out += [{"type": "REASONING_START", "messageId": self.reasoning_id},
                    {"type": "REASONING_MESSAGE_START", "messageId": self.reasoning_id, "role": "reasoning"}]
        out.append({"type": "REASONING_MESSAGE_CONTENT", "messageId": self.reasoning_id, "delta": delta})
        return out

    def _call_start(self, call_id: str, name: str, command: Any) -> List[Dict[str, Any]]:
        out = self._close_text() + self._close_reasoning()
        if call_id in self.started_calls:
            return out
        self.started_calls.add(call_id)
        args = command if isinstance(command, str) else json.dumps(command if command is not None else {}, ensure_ascii=False)
        try:
            json.loads(args)
        except (TypeError, ValueError):
            args = json.dumps({"input": args}, ensure_ascii=False)
        out += [{"type": "TOOL_CALL_START", "toolCallId": call_id, "toolCallName": name or "tool"},
                {"type": "TOOL_CALL_ARGS", "toolCallId": call_id, "delta": args},
                {"type": "TOOL_CALL_END", "toolCallId": call_id}]
        return out

    def feed(self, ev: Dict[str, Any]) -> List[Dict[str, Any]]:
        t = ev.get("type")
        if not t and isinstance(ev.get("delta"), str):
            return self._reasoning(ev["delta"]) if ev.get("thinking") else self._text(ev["delta"])
        if t == "response_replace":
            # AG-UI cannot take back streamed text; a replacement only matters when nothing was shown.
            return [] if self.streamed_text else self._text(str(ev.get("text") or ""))
        if t == "tool_start":
            call_id = str(ev.get("call_id") or self._id("call"))
            return self._call_start(call_id, str(ev.get("tool") or "tool"), ev.get("command"))
        if t == "tool_output":
            call_id = str(ev.get("call_id") or self._id("call"))
            out = self._call_start(call_id, str(ev.get("tool") or "tool"), ev.get("command"))
            if call_id in self.answered_calls:
                return out
            self.answered_calls.add(call_id)
            content = ev.get("output")
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False) if content is not None else ""
            out.append({"type": "TOOL_CALL_RESULT", "messageId": self._id("tool"), "toolCallId": call_id,
                        "content": content, "role": "tool"})
            return out
        if t == "ask_user" and isinstance(ev.get("data"), dict):
            data = ev["data"]
            if data.get("kind") == "tool_approval" and data.get("approval_id"):
                interrupt = {"id": str(data["approval_id"]), "reason": "tool_call",
                             "message": str(data.get("message") or data.get("summary") or
                                            f"Approve {data.get('tool') or 'the tool call'}?")}
                call_id = data.get("call_id") or data.get("tool_call_id")
                if call_id and str(call_id) in self.started_calls:
                    interrupt["toolCallId"] = str(call_id)
                interrupt["responseSchema"] = {"type": "object", "properties": {"approved": {"type": "boolean"}},
                                               "required": ["approved"]}
            else:
                interrupt = {"id": str(data.get("id") or data.get("question_id") or self._id("ask")),
                             "reason": "input_required",
                             "message": str(data.get("question") or data.get("message") or "The agent needs an answer.")}
            if all(i["id"] != interrupt["id"] for i in self.interrupts):
                self.interrupts.append(interrupt)
            return []
        if t == "error" or (not t and ev.get("error")):
            self.error = str(ev.get("error") or ev.get("message") or "The turn failed")[:2000]
            return []
        if t == "cancelled":
            self.cancelled = True
            return []
        return []

    def finish(self) -> List[Dict[str, Any]]:
        out = self._close_text() + self._close_reasoning()
        if self.error and not self.interrupts:
            return out + [{"type": "RUN_ERROR", "message": self.error}]
        end: Dict[str, Any] = {"type": "RUN_FINISHED", "threadId": self.thread_id, "runId": self.run_id}
        if self.interrupts:
            end["outcome"] = {"type": "interrupt", "interrupts": self.interrupts}
        elif self.cancelled:
            end["outcome"] = {"type": "cancelled"}
        else:
            end["outcome"] = {"type": "success"}
        return out + [end]


def _sse_frames(buffer: str):
    """Complete ``data:`` payloads in an SSE buffer and the unfinished rest."""
    payloads: List[Any] = []
    while "\n\n" in buffer:
        frame, buffer = buffer.split("\n\n", 1)
        data = "\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:"))
        if not data:
            continue
        if data.strip() == "[DONE]":
            payloads.append("[DONE]")
            continue
        try:
            payloads.append(json.loads(data))
        except ValueError:
            continue
    return payloads, buffer


async def translate_stream(chunks: AsyncIterator[Any], translator: Translator) -> AsyncIterator[str]:
    for event in translator.start():
        yield _sse(event)
    pending = ""
    try:
        async for chunk in chunks:
            pending += (chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)).replace("\r\n", "\n")
            payloads, pending = _sse_frames(pending)
            for payload in payloads:
                if payload == "[DONE]" or not isinstance(payload, dict):
                    continue
                for event in translator.feed(payload):
                    yield _sse(event)
    except Exception as exc:  # noqa: BLE001 - a broken turn still ends with a terminal event
        logger.warning("[agui] turn stream failed: %s", exc)
        translator.error = translator.error or f"The turn stream failed: {exc}"
    for event in translator.finish():
        yield _sse(event)


def setup_agui_routes(session_manager, chat_endpoint: Callable, app) -> APIRouter:
    router = APIRouter(prefix="/api/agui", tags=["ag-ui"])

    def _owner(request: Request) -> Optional[str]:
        from src.auth_helpers import _auth_disabled, effective_user, require_user
        require_user(request)
        return None if _auth_disabled() else effective_user(request)

    def _chat_for(owner: Optional[str], thread_id: str, props: Dict[str, Any]):
        sid = thread_session_id(owner, thread_id)
        try:
            session = session_manager.get_session(sid)
            if session is not None:
                return session
        except Exception:  # noqa: BLE001 - not there yet
            pass
        from services.hoard_copilot import global_model
        model = str(props.get("model") or "")
        url = str(props.get("endpointUrl") or props.get("endpoint_url") or "")
        if not (model and url):
            resolved = global_model(owner) or {}
            model = model or resolved.get("model") or ""
            url = url or resolved.get("endpoint_url") or ""
        if not (model and url):
            raise HTTPException(409, "No model is configured for AG-UI threads; set the default model or pass forwardedProps.model")
        return session_manager.create_session(sid, f"AG-UI {thread_id[:40]}", url, model, owner=owner, mode="agent")

    @router.get("/capabilities")
    async def capabilities(request: Request):
        _owner(request)
        return {"protocolVersion": PROTOCOL_VERSION, **CAPABILITIES}

    @router.post("")
    async def run(request: Request):
        owner = _owner(request)
        try:
            body = validate_input(json.loads((await request.body()) or b"null"))
        except (ValueError, InputError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        props = body.get("forwardedProps") if isinstance(body.get("forwardedProps"), dict) else {}
        session = _chat_for(owner, body["threadId"], props)
        form: Dict[str, Any] = {"session": session.id, "mode": "agent", "model": session.model,
                                "client_message_id": body["runId"]}
        if props.get("workspace"):
            form["workspace"] = str(props["workspace"])
        decision = resume_decision(body.get("resume"))
        if decision:
            form.update({"message": "", "tool_approval_id": decision["id"], "tool_approval_decision": decision["decision"]})
        else:
            text = with_context(latest_user_text(body), body.get("context"))
            if not text:
                return JSONResponse({"error": "messages holds no user message to answer"}, status_code=422)
            form["message"] = text
        from src.group_orchestrator import native_request
        response = await chat_endpoint(native_request(app, owner, form))
        if getattr(response, "status_code", 200) >= 400 or not hasattr(response, "body_iterator"):
            detail = getattr(response, "body", b"")
            return JSONResponse({"error": (detail.decode("utf-8", "replace") if isinstance(detail, bytes) else str(detail))[:2000]
                                 or "The turn could not start"}, status_code=getattr(response, "status_code", 500))
        translator = Translator(body["threadId"], body["runId"], body.get("parentRunId"))
        return StreamingResponse(translate_stream(response.body_iterator, translator), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return router
