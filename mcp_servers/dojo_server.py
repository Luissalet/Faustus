"""Teacher tools over the same Dojo operations that Studio uses."""
import asyncio
import json
import os
from pathlib import Path
import sys
from urllib.parse import quote

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_servers.app_dock_server import _headers
from src.constants import internal_api_base
from src.dojo.models import (
    AttemptRef, Compare, Deposit, Exam, ExamRef, HistoricalAttempt, ImportCase, ImportMark,
    Launch, Proposal, ReviewMark, RoundFile, RoundImport, RoundPair, RoundRef, RoundStart, Undo,
)
from src.stdio_guard import guard

server = Server("dojo")



OPERATIONS = {
    "dojo_summary": ("Count saved exam revisions without contacting models or creating data.", "GET", "/summary", None),
    "dojo_list": ("Read exams, model availability, grades and lessons with active state and reasons.", "GET", "", None),
    "dojo_attempt": ("Read a run, its recorded tool calls and which exam images it sent to the model.", "GET", "/attempts/{attempt_id}", AttemptRef),
    "dojo_compare": ("Compare two finished attempts of one revision: checks, marks and answer diff.", "POST", "/compare", Compare),
    "dojo_exam_create": ("Save a fixed exam revision with optional private teacher guidance. An input can be an image (path, data_base64 or sha256). Returns undo.", "POST", "/exams", Exam),
    "dojo_exam_key": ("Read the teacher key and deliberately missing input for one exam revision.", "GET", "/exams/{exam_id}/key", ExamRef),
    "dojo_exam_import": ("Import a skill test or a model benchmark case. Returns undo.", "POST", "/benchmarks", ImportCase),
    "dojo_launch": ("Run an exam with a loaded model and optional lesson IDs ([] for none). Returns an attempt and undo.", "POST", "/attempts", Launch),
    "dojo_stop": ("Stop a running attempt and keep its recorded evidence.", "POST", "/attempts/{attempt_id}/stop", AttemptRef),
    "dojo_mark": ("Grade an attempt. For an exam without declared tools, null scores need not_applicable reasons. Returns undo.", "POST", "/marks", ReviewMark),
    "dojo_attempt_import": ("Record a sourced historical attempt. Returns undo.", "POST", "/history/attempts", HistoricalAttempt),
    "dojo_round_import": ("Import a sourced round of exams, marks and lessons. Returns undo.", "POST", "/history/rounds", RoundImport),
    "dojo_mark_import": ("Import an existing teacher review and source. Returns undo.", "POST", "/history/marks", ImportMark),
    "dojo_teach": ("Publish one skill, rule or memory lesson for station_id or station_ids. Returns undo.", "POST", "/lessons", Deposit),
    "dojo_grade_propose": ("Propose a station grade using existing marks. Returns undo.", "POST", "/proposals", Proposal),
    "dojo_errands": ("Errands for a practice house with their trap and checks, and the rounds done, with marks by subject.", "GET", "/rounds", None),
    "dojo_round": ("Read a round errand by errand: mark, each check, answer and calls.", "GET", "/rounds/{name}", RoundRef),
    "dojo_round_compare": ("Compare two rounds: marks by subject, what got better and what got worse.", "POST", "/rounds/compare", RoundPair),
    "dojo_round_start": ("Ask errands to the Faustus of a practice house with a local model. The same name goes on with a round that was cut.", "POST", "/rounds", RoundStart),
    "dojo_round_stop": ("Stop a round and keep what it has done.", "POST", "/rounds/{name}/stop", RoundRef),
    "dojo_round_bring": ("Keep a round made from the command line. Returns undo.", "POST", "/rounds/bring", RoundFile),
    "dojo_round_remove": ("Take a round out of the list. Returns undo.", "POST", "/rounds/{name}/remove", RoundRef),
    "dojo_undo": ("Undo a change by its token.", "POST", "/undo", Undo),
}


READ_OPERATIONS = frozenset({"dojo_summary", "dojo_list", "dojo_attempt", "dojo_compare", "dojo_exam_key", "dojo_errands", "dojo_round", "dojo_round_compare"})


@server.list_tools()
async def list_tools():
    return [
        Tool(name=name, description=description,
             inputSchema=schema.model_json_schema() if schema else {"type": "object", "additionalProperties": False},
             annotations=ToolAnnotations(readOnlyHint=True) if name in READ_OPERATIONS else None)
        for name, (description, _, _, schema) in OPERATIONS.items()
    ]


@server.call_tool()
async def call_tool(name, arguments):
    _, method, path, model = OPERATIONS[name]
    args = model.model_validate(arguments).model_dump() if model else {}
    if "{attempt_id}" in path:
        path = path.format(attempt_id=quote(args.pop("attempt_id"), safe=""))
    elif "{name}" in path:
        path = path.format(name=quote(args.pop("name"), safe=""))
    elif "{exam_id}" in path:
        path = path.format(exam_id=quote(args.pop("exam_id"), safe=""))
    base = (os.getenv("FAUSTUS_INTERNAL_API_URL") or os.getenv("FAUSTUS_URL") or internal_api_base()).rstrip("/")
    async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
        response = await client.request(method, base + "/api/dojo" + path, headers=_headers(),
                                        **({"json": args} if args else {}))
    try:
        data = response.json()
    except ValueError:
        data = {"error": f"Dojo HTTP {response.status_code}"}
    return CallToolResult(isError=not response.is_success,
                          content=[TextContent(type="text", text=json.dumps(data, ensure_ascii=False))])


async def main():
    async with stdio_server() as (read, write):
        with guard():
            await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
