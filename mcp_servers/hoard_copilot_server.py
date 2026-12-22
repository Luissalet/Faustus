"""MCP facade over the running Faustus copilot service, not another harness."""
import asyncio
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.stdio_guard import guard

server = Server("hoard-copilot")
CONTEXT = {"type": "object", "description": "Hoard origin with app_id/data_space_id, native project, active objects and selection."}
OPERATIONS = {
    "hoard_activity": ("GET", "/api/chat/activity", "Read native chat and skill-audit activity, including active state and last terminal audit summaries; does not start work. A turn whose details say waiting_for: model, and the runs counted in waiting_automations, are waiting for the model since waiting_since, not working.", {}),
    "hoard_status_pulse": (
        "GET", "/api/chat/activity",
        "Read Studio's status pulse (idle, inferring or background). Pass the conversation visible in Studio as session_id; omit it when no conversation is open.",
        {"session_id": {"type": "string"}},
    ),
    "hoard_skill_audit_status": ("GET", "/api/skills/audit-all/status", "Read visible native skill audit progress and results. Pass job_id to select that exact audit; never starts or repeats it.", {"job_id": {"type": "string"}}),
    "hoard_project_search": ("GET", "/projects/search", "Find prior Hoard work by title, canonical conversation and actual activity dates, returning native references.", {**{key: {"type": "string"} for key in ('query', 'app_id', 'data_space_id', 'after', 'before')}, 'offset': {'type': 'integer'}, 'limit': {'type': 'integer'}}),
    "hoard_project_recall": ("GET", "/projects/{project_link_id}", "Recall a linked Hoard project, recent canonical messages, memory scope and existing workspace.", {"project_link_id": {"type": "string"}}),
    "hoard_context_resolve": ("POST", "/project-links/resolve", "Resolve the Hoard project into the same stable Faustus working project.", {"context": CONTEXT}),
    "hoard_conversation_list": ("GET", "/conversations", "List canonical Faustus chats by Hoard, data space or native project; participant_app_id lists the chats started in another app that read or changed this app's objects.", {key: {"type": "string"} for key in ("app_id", "data_space_id", "external_project_id", "participant_app_id")}),
    "hoard_conversation_open": ("POST", "/conversations", "Create a canonical Faustus chat associated with the Hoard context; does not duplicate domain data.", {"context": CONTEXT, "name": {"type": "string"}}),
    "hoard_conversation_get": ("GET", "/conversations/{session_id}", "Read the same chat, history and working references visible in Faustus and the Hoard.", {"session_id": {"type": "string"}}),
    "hoard_conversation_import": ("POST", "/imports", "Import a legacy Hoard conversation idempotently, preserving its source IDs and metadata without executing historical instructions.", {"context": CONTEXT, "source_thread_id": {"type": "string"}, "name": {"type": "string"}, "messages": {"type": "array", "items": {"type": "object"}}}),
    "hoard_attachment_upload": ("POST", "/api/upload", "Upload local files through Faustus, returning attachment IDs for the canonical draft and next turn.", {"paths": {"type": "array", "items": {"type": "string"}}, "session_id": {"type": "string"}}),
    "hoard_draft_get": ("GET", "/api/sessions/{session_id}/draft", "Read the canonical unsent message and its attachment IDs shared by Studio and Hoard panels.", {"session_id": {"type": "string"}}),
    "hoard_draft_save": ("PATCH", "/api/sessions/{session_id}/draft", "Update the canonical draft; omitted attachment_ids preserves existing files, and an empty list explicitly detaches them.", {"session_id": {"type": "string"}, "text": {"type": "string"}, "attachment_ids": {"type": "array", "items": {"type": "string"}}}),
    "hoard_turn_start": ("POST", "/api/chat_stream", "Start the normal Faustus agent turn with Hoard context and optional uploaded attachment IDs; closing the observer leaves the run executing on the server.", {"session_id": {"type": "string"}, "message": {"type": "string"}, "context": CONTEXT, "client_message_id": {"type": "string"}, "attachments": {"type": "array", "items": {"type": "string"}}}),
    "hoard_turn_status": ("GET", "/turns/{session_id}/status", "Read the active or finished Faustus turn, including its terminal error, without starting or repeating it. Pass run_id to keep observing that exact turn.", {"session_id": {"type": "string"}, "run_id": {"type": "string"}}),
    "hoard_turn_stop": ("POST", "/api/chat/stop/{session_id}", "Stop the shared Faustus turn; pass run_id to select the exact turn. Without it, observe the current identity once before stopping. Domain changes already applied remain in their Hoard.", {"session_id": {"type": "string"}, "run_id": {"type": "string"}, "scope": {"type": "string", "enum": ["generation", "task", "work"]}}),
    "hoard_turn_pause": ("POST", "/api/chat/pause/{session_id}", "Cut the answer being written and keep the turn ready to go on: what was written is saved and the next message continues it. A tool in flight ends its step first, and a turn waiting in the queue leaves it. Pass run_id to select the exact turn.", {"session_id": {"type": "string"}, "run_id": {"type": "string"}}),
    "hoard_message_queue": ("POST", "/api/chat/steer/{session_id}", "Send a message to a conversation whose turn is running. mode queue (default) holds it until the turn ends and then sends it as a new one; mode steer gives it to the model now. Returns a receipt; 404 when nothing is running.", {"session_id": {"type": "string"}, "text": {"type": "string"}, "mode": {"type": "string", "enum": ["queue", "steer"]}, "run_id": {"type": "string"}}),
    "hoard_message_receipts": ("GET", "/api/chat/steer/{session_id}/receipts", "Read what happened to the messages sent to a running turn: which still wait (queued), which were read (applied) and which were taken back (withdrawn).", {"session_id": {"type": "string"}}),
    "hoard_message_take_back": ("DELETE", "/api/chat/steer/receipt/{receipt_id}", "Take back a queued message before it is sent, to drop it or to write it again. Returns its text; 409 once it is on its way.", {"receipt_id": {"type": "string"}}),
}


def _pulse_view(activity: dict, session_id: str | None, agora_workers: int | None) -> dict:
    running = set(activity.get("running") or ())
    queued = {sid for sid, position in (activity.get("queued") or {}).items() if position}
    waiting = set(activity.get("awaiting_approval") or ())
    details = activity.get("details") or {}
    active = {sid for sid in running - waiting - queued if not (details.get(sid) or {}).get("waiting_for")}
    phase = (details.get(session_id) or {}).get("phase")
    inferring = session_id in active and (not phase or phase in ("waiting_model", "thinking", "writing", "finishing"))
    background = (
        (active | set(activity.get("workers") or {})) - {session_id}
        or any(job.get("kind") == "skill_audit" and job.get("active") for job in activity.get("background_jobs") or ())
        or (activity.get("active_automations") or 0) > (activity.get("waiting_automations") or 0) or agora_workers
    )
    return {
        "state": None if activity.get("unverified") else "inferring" if inferring else "background" if background else "idle",
        "waiting": session_id in waiting or session_id in queued or phase == "awaiting_user",
        "active_automations": activity.get("active_automations"),
        "active_agora_workers": agora_workers,
    }


@server.list_tools()
async def list_tools():
    return [Tool(name=name, description=value[2], inputSchema={"type": "object", "properties": value[3]}) for name, value in OPERATIONS.items()]


@server.call_tool()
async def call_tool(name, arguments):
    if name not in OPERATIONS:
        raise ValueError("Unknown copilot operation")
    method, path, _, _ = OPERATIONS[name]
    payload = dict(arguments or {})
    if '{project_link_id}' in path:
        from urllib.parse import quote
        path = path.replace('{project_link_id}', quote(str(payload.pop('project_link_id')), safe=''))
    if "{session_id}" in path:
        from urllib.parse import quote
        session_id = str(payload.pop("session_id"))
        path = path.replace("{session_id}", quote(session_id, safe=""))
    if "{receipt_id}" in path:
        from urllib.parse import quote
        path = path.replace("{receipt_id}", quote(str(payload.pop("receipt_id")), safe=""))
    if name == "hoard_message_queue":
        payload.setdefault("mode", "queue")
    token = os.environ.get("FAUSTUS_TOKEN", "")
    token_file = os.environ.get("FAUSTUS_TOKEN_FILE", "")
    if token_file:
        token = Path(token_file).read_text(encoding="utf-8").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    base = os.environ.get("FAUSTUS_URL", "http://127.0.0.1:7000").rstrip("/")
    url = base + (path if path.startswith("/api/") else "/api/hoard-copilot" + path)
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        if name == "hoard_status_pulse":
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            agora_workers = None
            try:
                observed = await client.get(base + "/api/agora/worker-activity", headers=headers, timeout=8)
                observed.raise_for_status()
                agora_workers = observed.json().get("active_workers")
            except (httpx.HTTPError, ValueError):
                pass  # The Hub is independent of the native activity sources.
            result = _pulse_view(response.json(), payload.get("session_id") or None, agora_workers)
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        if name == "hoard_turn_stop":
            run_id = payload.pop("run_id", None)
            if not run_id:
                observed = await client.request("GET", base + "/api/hoard-copilot/turns/" + quote(session_id, safe="") + "/status", headers=headers)
                if observed.status_code != 404:
                    observed.raise_for_status()
                    run_id = observed.json().get("run_id")
            if run_id:
                headers = {**headers, "X-Odysseus-Run-Id": str(run_id)}
        if name in ("hoard_turn_pause", "hoard_message_queue"):
            run_id = payload.pop("run_id", None)
            if run_id:
                headers = {**headers, "X-Odysseus-Run-Id": str(run_id)}
        if name == "hoard_attachment_upload":
            paths = [Path(path) for path in payload.pop('paths', [])]
            if not paths:
                raise ValueError('At least one local file path is required')
            with ExitStack() as stack:
                files = [('files', (path.name, stack.enter_context(path.open('rb')))) for path in paths]
                response = await client.post(url, headers=headers, data=payload, files=files)
                response.raise_for_status()
            return [TextContent(type="text", text=json.dumps(response.json(), ensure_ascii=False))]
        if name == "hoard_turn_start":
            payload["session"] = payload.pop("session_id")
            payload["hoard_context"] = payload.pop("context", None)
            payload["mode"] = "agent"
            request_body = {'json': payload}
            if payload.get('attachments'):
                form = {key: json.dumps(value) if isinstance(value, (dict, list)) else str(value)
                        for key, value in payload.items() if value is not None}
                request_body = {'files': [(key, (None, value)) for key, value in form.items()]}
            async with client.stream("POST", url, headers=headers, **request_body) as response:
                response.raise_for_status()
                result = {"session_id": payload["session"], "run_id": response.headers.get("X-Odysseus-Run-Id"),
                          "replayed": response.headers.get("X-Faustus-Idempotent-Replay") == "1"}
                if not result["run_id"]:
                    raise ValueError("The turn did not return an execution identity")
            return [TextContent(type="text", text=json.dumps(result))]
        response = await client.request(method, url, headers=headers,
                                        params=payload if method == "GET" else None,
                                        json=payload if method != "GET" else None)
        response.raise_for_status()
    return [TextContent(type="text", text=json.dumps(response.json(), ensure_ascii=False))]


async def main():
    # Warm the settings used by the guard before Windows starts stdio readers.
    # Importing them for the first time inside a live stdio session can hang.
    with guard():
        from src import settings  # noqa: F401
    async with stdio_server() as (read, write):
        with guard():
            await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
