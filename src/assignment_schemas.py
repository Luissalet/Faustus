"""The `assignment` tool as the agent and the memory MCP server offer it (src/assignments.py does the work)."""
from __future__ import annotations

from typing import Any, Dict

CHECK_OPS = ("eq", "ne", "contains", "gte", "lte", "exists", "type", "between", "min_items", "matches")
READ_ACTIONS = ("list", "get", "examples")
WRITE_ACTIONS = ("begin", "run", "record", "amend", "keep", "reuse")

_STEP = {"type": "object", "required": ["expected"], "properties": {
    "id": {"type": "string"}, "expected": {"type": "string", "description": "The result this step must leave."},
    "app": {"type": "string"}, "tool": {"type": "string"}, "arguments": {"type": "object"},
    "instruction": {"type": "string", "description": "For a step you do with your own tools."},
    "needs": {"type": "array", "items": {"type": "string"}},
    "checks": {"type": "array", "items": {"type": "object", "description": f"{{key, field: JSON pointer into the answer, op: {'|'.join(CHECK_OPS)}, expected}}"}}}}
PARAMETERS: Dict[str, Any] = {"type": "object", "required": ["action"], "properties": {
    "action": {"type": "string", "enum": [*READ_ACTIONS, *WRITE_ACTIONS]},
    "assignment_id": {"type": "string"},
    "goal": {"type": "string", "description": "begin, reuse, examples: the result wanted"},
    "result_kind": {"type": "string", "description": "Kind of result, e.g. report, dataset"},
    "inputs": {"type": "object", "description": "{name: value}; use {\"$input\": name} and {\"$result\": step id} in arguments"},
    "steps": {"type": "array", "items": _STEP, "description": "begin: in order"},
    "project": {"type": "object", "description": "{uri, revision} of the shared project"},
    "example": {"type": "string", "description": "reuse: address of the example (default: best match for the goal)"},
    "step_id": {"type": "string", "description": "run, record, amend"},
    "result": {"type": "object", "description": "record: the reference {uri, revision} or the data the step produced"},
    "changes": {"type": "object", "description": "amend: new values of that step"},
    "confirm": {"type": "boolean", "description": "run: send again a step whose arrival could not be settled"},
    "state": {"type": "string", "description": "list: unfinished, done, failed..."},
    "full": {"type": "boolean", "description": "get: arguments and answers of every step"}}}
DESCRIPTION = ("Keep a multi-step request as a resumable sequence: each step has an expected result, checks and an action (a family app's tool, or an "
               "instruction you carry out). begin saves it; run does the next app step or hands you yours; record keeps your result; get says where it "
               "stands after a cut; keep files a finished one as an example; examples and reuse start a similar request from an earlier run, adapting its inputs.")

ASSIGNMENT_TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "assignment", "description": DESCRIPTION, "parameters": PARAMETERS}},
]
