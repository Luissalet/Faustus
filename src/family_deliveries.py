"""Store procedure examples and resume their transfer to the project file catalogue."""
from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import hashlib
import json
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
        yield db


def _pending(request_id: str) -> dict:
    return {"status": "pending", "request_id": request_id, "job_id": request_id}


def _failed(request_id: str, code: str, retryable: bool) -> dict:
    return {"status": "failed", "request_id": request_id, "code": code, "retryable": retryable}


def get(request_id: str) -> dict:
    with _store() as db:
        row = db.execute("SELECT receipt FROM deliveries WHERE id=?", (request_id,)).fetchone()
    if not row:
        return {"status": "missing", "request_id": request_id}
    return json.loads(row[0]) if row[0] else _pending(request_id)


def recent() -> list[dict]:
    with _store() as db:
        rows = db.execute("SELECT request, receipt FROM deliveries ORDER BY rowid DESC LIMIT 50").fetchall()
    result = []
    for raw, stored in rows:
        item = json.loads(raw)
        result.append({"flow_id": item["flow_id"], "origin": item["origin"], "project": item["project"],
                       "example": item["payload"], "receipt": json.loads(stored) if stored else _pending(item["request_id"])})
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
        return {"status": "missing", "request_id": request_id}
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


def tool_specs() -> list[dict]:
    return [
        {"name": "learn_from_run", "description": "Archive a procedure example with its run, expected cases, checks and output references in the project's shared files.",
         "inputSchema": ExampleRequest.model_json_schema(), "annotations": {"idempotentHint": True, "destructiveHint": False}},
        {"name": "family_delivery_get", "description": "Read the last confirmed state of a family delivery by request ID.",
         "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}}, "required": ["request_id"]},
         "annotations": {"readOnlyHint": True}},
    ]


def call(name: str, arguments: dict) -> dict:
    if name == "learn_from_run":
        return learn(ExampleRequest.model_validate(arguments))
    if name == "family_delivery_get":
        return get(arguments["request_id"])
    raise ValueError("Unknown family delivery tool")


def learn(request: ExampleRequest) -> dict:
    raw = _json(request.model_dump(exclude_none=True))
    with _store() as db:
        db.execute("INSERT OR IGNORE INTO deliveries(id, request) VALUES(?, ?)", (request.request_id, raw))
        saved = db.execute("SELECT request FROM deliveries WHERE id=?", (request.request_id,)).fetchone()
        if saved[0] != raw:
            return _failed(request.request_id, "request_mismatch", False)
    return resume(request.request_id)

