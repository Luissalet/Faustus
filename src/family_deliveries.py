"""Store procedure examples and resume their transfer to the project file catalogue."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import hashlib
import json
import mimetypes
import re
from pathlib import Path
import sqlite3
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field

from src import constants, family_memory


class Reference(BaseModel):
    model_config = ConfigDict(extra="allow")
    uri: str
    revision: str
    locator: str | None = None


class ProcedureExample(BaseModel):
    run: Reference
    procedure: Reference
    cases: list[dict]
    checks: list[dict]
    outputs: list[Reference]


class ExampleRequest(BaseModel):
    v: Literal[1]
    request_id: str = Field(min_length=1)
    flow_id: str
    origin: Reference
    scope: dict
    project: Reference
    payload: ProcedureExample


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


@contextmanager
def _store():
    path = Path(constants.DATA_DIR) / "family-deliveries.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries
            (id TEXT PRIMARY KEY, request TEXT NOT NULL, receipt TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS actions
            (id TEXT PRIMARY KEY, parent TEXT NOT NULL, tool TEXT NOT NULL, request TEXT NOT NULL, receipt TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS actions_parent ON actions(parent)")
        yield db


def _pending(request_id: str) -> dict:
    return {"status": "pending", "request_id": request_id, "job_id": request_id}


def _failed(request_id: str, code: str, retryable: bool) -> dict:
    return {"status": "failed", "request_id": request_id, "code": code, "retryable": retryable}


def get(request_id: str) -> dict:
    with _store() as db:
        row = db.execute("""SELECT receipt FROM deliveries WHERE id=?
                            UNION ALL SELECT receipt FROM actions WHERE id=?""", (request_id, request_id)).fetchone()
    if not row:
        return {"status": "missing", "request_id": request_id}
    return json.loads(row[0]) if row[0] else _pending(request_id)


def recent(request_id: str | None = None) -> list[dict]:
    selected = "SELECT id FROM deliveries WHERE id=?" if request_id is not None else "SELECT id FROM deliveries ORDER BY rowid DESC LIMIT 50"
    args = (request_id,) if request_id is not None else ()
    with _store() as db:
        rows = db.execute(f"SELECT request, receipt FROM deliveries WHERE id IN ({selected}) ORDER BY rowid DESC", args).fetchall()
        actions = db.execute(f"SELECT parent, tool, id, receipt FROM actions WHERE parent IN ({selected}) ORDER BY rowid", args).fetchall()
    children: dict[str, list] = {}
    for parent, tool, rid, receipt in actions:
        children.setdefault(parent, []).append({"tool": tool, "receipt": json.loads(receipt) if receipt else _pending(rid)})
    result = []
    for raw, stored in rows:
        item = json.loads(raw)
        result.append({"flow_id": item["flow_id"], "origin": item["origin"], "project": item["project"],
                       "example": item["payload"], "actions": children.get(item["request_id"], []),
                       "receipt": json.loads(stored) if stored else _pending(item["request_id"])})
    return result


def _archive(item: dict) -> dict:
    rid = item["request_id"]
    project = family_memory.valid_uri(item["project"]["uri"])
    if not project or project.group(1).lower() != "atlas" or project.group(2) != "project":
        return _failed(rid, "unknown_project", False)
    project_id = unquote(project.group(3))
    # Keep the actual input and criteria as supplied; an archive is not an evaluation.
    data = (_json({**item["payload"], "origin": item["origin"], "project": item["project"],
                   "scope": item["scope"], "flow_id": item["flow_id"]}) + "\n").encode()
    upload = hashlib.sha256(_json(["faustus", item["origin"]["uri"], rid]).encode()).hexdigest()
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + 128 * 1024]
        args = {"project_id": project_id, "upload_id": upload, "name": f"procedure-{upload[:16]}.json",
                "size": len(data), "offset": offset, "data": base64.b64encode(chunk).decode("ascii")}
        status, answer = family_memory.hub_call("POST", "/api/apps/atlas/call",
            {"tool": "atlas_file_upload", "arguments": args, "timeout_s": 15}, 17)
        if status != 200 or not isinstance(answer, dict) or not answer.get("ok"):
            return _failed(rid, "archive_unavailable", True)
        result = answer.get("result")
        if not isinstance(result, dict) or result.get("ok") is False:
            return _failed(rid, "archive_unconfirmed", True)
        written = result.get("written")
        if type(written) is not int or not offset < written <= len(data):
            return _failed(rid, "archive_unconfirmed", True)
        offset = written
    file = result.get("file") or {}
    uri = file.get("uri")
    revision = file.get("revision")
    if not isinstance(uri, str) or not uri.startswith("hoard://atlas/file/") or not isinstance(revision, str) or not revision:
        return _failed(rid, "archive_unconfirmed", True)
    if revision.startswith("sha256:") and revision != "sha256:" + hashlib.sha256(data).hexdigest():
        return _failed(rid, "revision_mismatch", False)
    return {"status": "done", "request_id": rid, "result": {"uri": uri, "revision": revision},
            "outputs": item["payload"]["outputs"], "details": {"procedure": item["payload"]["procedure"],
            "run": item["payload"]["run"], "cases": len(item["payload"]["cases"]), "checks": len(item["payload"]["checks"])}}


def resume(request_id: str) -> dict:
    with _store() as db:
        row = db.execute("SELECT request, receipt FROM deliveries WHERE id=?", (request_id,)).fetchone()
    if not row:
        return _resume_action(request_id)
    previous = json.loads(row[1]) if row[1] else {}
    if previous.get("status") == "done" or previous.get("retryable") is False:
        return previous
    receipt = _archive(json.loads(row[0]))
    with _store() as db:
        # A concurrent retry may have confirmed the same remote write first.
        db.execute("""UPDATE deliveries SET receipt=? WHERE id=?
                      AND (receipt IS NULL OR json_extract(receipt, '$.status') != 'done')""",
                   (_json(receipt), request_id))
        stored = db.execute("SELECT receipt FROM deliveries WHERE id=?", (request_id,)).fetchone()
    return json.loads(stored[0])


_ACTIONS = {"evaluate_procedure_pair": ("pygmalion", "hoard://galton/run/"),
            "prepare_reading_excerpt": ("gargantua", "hoard://atlas/file/")}


class Comparison(BaseModel):
    example_id: str
    other: Reference


class ReadingExcerpt(BaseModel):
    example_id: str
    file: Reference
    first_line: int = Field(ge=1)
    last_line: int = Field(ge=1)


def _remote(app: str, tool: str, args: dict) -> dict:
    status, body = family_memory.hub_call("POST", f"/api/apps/{app}/call",
        {"tool": tool, "arguments": args, "timeout_s": 15}, 17)
    if status == 200 and isinstance(body, dict) and body.get("ok") and isinstance(body.get("result"), dict):
        return body["result"]
    return {}


def _dispatch(tool: str, packet: dict) -> dict:
    rid = packet["request_id"]
    app, prefix = _ACTIONS[tool]
    status, catalogue = family_memory.hub_call("GET", f"/api/apps/{app}/tools", None, 10)
    if status != 200 or not isinstance(catalogue, dict):
        return _failed(rid, "receiver_unavailable", True)
    schemas = {row["name"]: row.get("inputSchema") or {} for row in catalogue.get("tools") or []
               if isinstance(row, dict) and row.get("name")}
    for name, args in ((tool, packet), ("family_delivery_get", {"request_id": rid})):
        if name not in schemas:
            return _failed(rid, "tool_unavailable", True)
        schema = schemas[name]
        if set(schema.get("required", [])) - args.keys() or (
            schema.get("additionalProperties") is False and args.keys() - schema.get("properties", {}).keys()
        ):
            return _failed(rid, "schema_changed", True)
    reply = _remote(app, "family_delivery_get", {"request_id": rid})
    if reply.get("request_id") != rid:
        return _failed(rid, "receiver_unconfirmed", True)
    if reply.get("status") == "missing" or (reply.get("status") == "failed" and reply.get("retryable") is True):
        if tool == "prepare_reading_excerpt":
            file_ref = packet["payload"]["source"]["file"]
            file_id = unquote(family_memory.valid_uri(file_ref["uri"]).group(3))
            resolved = _remote("atlas", "atlas_file_resolve", {"file_id": file_id}).get("file") or {}
            if resolved.get("uri") != file_ref["uri"] or resolved.get("state", "available") != "available":
                return _failed(rid, "source_unavailable", True)
            if resolved.get("revision") != file_ref["revision"]:
                return _failed(rid, "revision_unavailable", True)
            digest = str(resolved.get("sha256") or file_ref["revision"].removeprefix("sha256:"))
            size = resolved.get("size")
            if not re.fullmatch(r"[a-fA-F0-9]{64}", digest) or type(size) is not int:
                return _failed(rid, "source_unverified", True)
            name = resolved.get("relative_path") or resolved.get("title") or ""
            packet["payload"]["source"].update(sha256=digest, size_bytes=size,
                mime=resolved.get("mime") or mimetypes.guess_type(name)[0] or "application/octet-stream")
        reply = _remote(app, tool, packet)
    if reply.get("request_id") == rid:
        if reply.get("status") == "done":
            ref = reply.get("result")
            if isinstance(ref, dict) and str(ref.get("uri", "")).startswith(prefix) and ref.get("revision"):
                return reply
        elif reply.get("status") == "pending" and reply.get("job_id"):
            return reply
        elif reply.get("status") == "failed" and reply.get("code"):
            return reply
    return _failed(rid, "receiver_unconfirmed", True)


def _resume_action(rid: str) -> dict:
    with _store() as db:
        row = db.execute("SELECT tool, request, receipt FROM actions WHERE id=?", (rid,)).fetchone()
    if not row:
        return {"status": "missing", "request_id": rid}
    previous = json.loads(row[2]) if row[2] else {}
    if previous.get("status") == "done" or previous.get("retryable") is False:
        return previous
    receipt = _dispatch(row[0], json.loads(row[1]))
    with _store() as db:
        db.execute("""UPDATE actions SET receipt=? WHERE id=?
                   AND (receipt IS NULL OR json_extract(receipt, '$.status') != 'done')""", (_json(receipt), rid))
    return get(rid)


def _example(rid: str) -> tuple[dict, dict]:
    with _store() as db:
        row = db.execute("SELECT request, receipt FROM deliveries WHERE id=?", (rid,)).fetchone()
    if not row:
        raise ValueError("Unknown procedure example")
    receipt = json.loads(row[1]) if row[1] else {}
    if receipt.get("status") != "done":
        raise ValueError("The example has not been archived")
    return json.loads(row[0]), receipt["result"]


def _send(item: dict, archive: dict, tool: str, payload: dict) -> dict:
    parent = item["request_id"]
    rid = "action-" + hashlib.sha256(_json([parent, tool, payload]).encode()).hexdigest()
    packet = {**{k: item[k] for k in ("v", "flow_id", "scope", "project")}, "origin": archive,
              "request_id": rid, "payload": payload}
    with _store() as db:
        db.execute("INSERT OR IGNORE INTO actions(id, parent, tool, request) VALUES(?, ?, ?, ?)",
                   (rid, parent, tool, _json(packet)))
    return _resume_action(rid)


def compare(request: Comparison) -> dict:
    item, archive = _example(request.example_id)
    example = item["payload"]
    other = request.other.model_dump(exclude_none=True)
    if (other["uri"], other["revision"]) == (example["procedure"]["uri"], example["procedure"]["revision"]):
        raise ValueError("Choose a different procedure or revision")
    return _send(item, archive, "evaluate_procedure_pair", {"cases": example["cases"],
                 "variants": {"left": example["procedure"], "right": other}, "success": example["checks"]})


def preview_lines(request: ReadingExcerpt) -> dict:
    item, archive = _example(request.example_id)
    ref = request.file
    uri = family_memory.valid_uri(ref.uri)
    if not uri or uri.groups()[:2] != ("atlas", "file") or not any(
        (source["uri"], source["revision"]) == (ref.uri, ref.revision)
        for source in [archive, *item["payload"]["outputs"]]
    ):
        raise ValueError("Choose an archived file or output revision from this example")
    if request.last_line < request.first_line:
        raise ValueError("The last line precedes the first line")
    file_id = unquote(uri.group(3))
    result = _remote("atlas", "atlas_file_lines", {
        "file_id": file_id, "revision": ref.revision,
        "first_line": request.first_line, "last_line": request.last_line,
    })
    state = result.get("state")
    if state in ("revision_unavailable", "unsupported"):
        return {"state": state}
    if (result.get("file_id"), result.get("revision")) != (file_id, ref.revision):
        return {"state": "unavailable"}
    if state == "out_of_range":
        return {"state": state, "total_lines": result["total_lines"]}
    if state != "ready" or result.get("first_line") != request.first_line or not isinstance(result.get("lines"), list):
        return {"state": "unavailable"}
    return result


def excerpt(request: ReadingExcerpt) -> dict:
    item, archive = _example(request.example_id)
    ref = request.file.model_dump(exclude_none=True)
    uri = family_memory.valid_uri(ref["uri"])
    if not uri or uri.groups()[:2] != ("atlas", "file"):
        raise ValueError("Choose a project file")
    if request.last_line < request.first_line:
        raise ValueError("The last line precedes the first line")
    return _send(item, archive, "prepare_reading_excerpt", {"source": {"file": ref}, "revision": ref["revision"],
                 "first_line": request.first_line, "last_line": request.last_line})


def review(example_id: str, include_procedure: bool = False) -> dict:
    with _store() as db:
        row = db.execute("SELECT request, receipt FROM deliveries WHERE id=?", (example_id,)).fetchone()
        actions = db.execute("SELECT tool, request, receipt FROM actions WHERE parent=? ORDER BY rowid", (example_id,)).fetchall()
    if not row:
        return {"status": "missing", "request_id": example_id}
    example = json.loads(row[0])
    receipt = json.loads(row[1]) if row[1] else _pending(example_id)
    steps = [{"operation": "learn_from_run", "receipt": receipt}]
    for tool, raw, stored in actions:
        action = json.loads(raw)
        steps.append({"operation": tool, "arguments": action["payload"],
                      "receipt": json.loads(stored) if stored else _pending(action["request_id"])})
    confirmed = [s["receipt"].get("result") for s in steps if s["receipt"]["status"] == "done"]
    next_step = next((s for s in steps if s["receipt"]["status"] != "done"), None)
    context = {**example, "steps": steps, "last_result": confirmed[-1] if confirmed else None, "next_step": next_step}
    if include_procedure:
        ref = example["payload"]["procedure"]
        uri = family_memory.valid_uri(ref["uri"])
        if uri and uri.groups()[:2] == ("mopple", "skill"):
            reply = _remote("mopple", "mopple_skill_read", {"slug": unquote(uri.group(3)), "app": "faustus"})
            skill = reply.get("skill")
            context["current_procedure"] = {"available": isinstance(skill, dict), "skill": skill, "requested": ref}
    return context


def tool_specs() -> list[dict]:
    return [
        {"name": "learn_from_run", "description": "Archive a procedure example with its run, expected cases, checks and output references in the project's shared files.",
         "inputSchema": ExampleRequest.model_json_schema(), "annotations": {"idempotentHint": True, "destructiveHint": False}},
        {"name": "family_delivery_get", "description": "Read the last confirmed state of a family delivery by request ID.",
         "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]},
         "annotations": {"readOnlyHint": True}},
        {"name": "family_compare_procedures", "description": "Compare another procedure revision against an archived example with identical cases and checks. Repeat to resume.",
         "inputSchema": Comparison.model_json_schema(), "annotations": {"idempotentHint": True}},
        {"name": "family_reading_excerpt", "description": "Prepare an inclusive range of original lines from a project file revision and retain the result with its example. Repeat to resume.",
         "inputSchema": ReadingExcerpt.model_json_schema(), "annotations": {"idempotentHint": True}},
        {"name": "family_preview_lines", "description": "Preview an inclusive line range of an archived example or one of its exact output revisions without sending a reading request. Returns numbered range, total lines and truncation status.",
         "inputSchema": ReadingExcerpt.model_json_schema(), "annotations": {"readOnlyHint": True}},
        {"name": "family_example_context", "description": "Reopen a saved example with the original criteria, changes, confirmed outputs and next unfinished step. Optionally read the current procedure from the central skill bank.",
         "inputSchema": {"type": "object", "properties": {"example_id": {"type": "string"}, "include_procedure": {"type": "boolean"}}, "required": ["example_id"]},
         "annotations": {"readOnlyHint": True}},
        {"name": "family_delivery_resume", "description": "Resume the outstanding receipt by its request ID and return the receiver's confirmed result.",
         "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]},
         "annotations": {"idempotentHint": True}},
    ]


def call(name: str, arguments: dict) -> dict:
    if name == "learn_from_run":
        return learn(ExampleRequest.model_validate(arguments))
    if name == "family_delivery_get":
        return get(arguments["request_id"])
    if name == "family_compare_procedures":
        return compare(Comparison.model_validate(arguments))
    if name == "family_reading_excerpt":
        return excerpt(ReadingExcerpt.model_validate(arguments))
    if name == "family_preview_lines":
        return preview_lines(ReadingExcerpt.model_validate(arguments))
    if name == "family_example_context":
        return review(arguments["example_id"], arguments.get("include_procedure", False))
    if name == "family_delivery_resume":
        return resume(arguments["request_id"])
    raise ValueError("Unknown family delivery tool")


def learn(request: ExampleRequest) -> dict:
    raw = _json(request.model_dump(exclude_none=True))
    with _store() as db:
        db.execute("INSERT OR IGNORE INTO deliveries(id, request) VALUES(?, ?)", (request.request_id, raw))
        saved = db.execute("SELECT request FROM deliveries WHERE id=?", (request.request_id,)).fetchone()
        if saved[0] != raw:
            return _failed(request.request_id, "request_mismatch", False)
    return resume(request.request_id)
