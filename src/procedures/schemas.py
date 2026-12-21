"""The `procedures_*` tools and `page_fields` as the agent and the MCP server offer them (src/procedures/ops.py does the work)."""
from __future__ import annotations

from typing import Any, Dict, Mapping, Tuple

TOOLS = ("procedures_list", "procedures_get", "procedures_compile", "procedures_run", "procedures_edit", "procedures_disable", "procedures_versions",
         "page_fields")
_ID = {"type": "string", "description": "Id or name of the procedure"}
_FIELDS_DOC = ("{name: {kind: text|number|money|date|url, rules: [...]}}. A rule is one of {jsonld: type, at: pointer}, {meta: name}, "
               "{css: selector, attr?, nth?}, {near: label}, {json: pointer}; the first that finds a value wins. {each: selector, fields: {...}} gives a list.")


def _tool(name: str, description: str, properties: Mapping[str, Any], required: Tuple[str, ...] = ()) -> Dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description,
                                             "parameters": {"type": "object", "properties": dict(properties), **({"required": list(required)} if required else {})}}}


PROCEDURE_TOOL_SCHEMAS = [
    _tool("procedures_list", "Saved procedures: what has been solved the same way three times and now runs as a program without a model, with how often each ran and what it "
          "saved; and what repeats but is not a procedure yet.",
          {"query": {"type": "string", "description": "Words of the name or of the request"}, "status": {"type": "string", "enum": ["active", "draft", "disabled"]}}),
    _tool("procedures_get", "One procedure in full: parameters, steps with their checks, answer, the cases it is tested against and its last runs.",
          {"id": _ID, "version": {"type": "integer"}, "run_id": {"type": "string", "description": "Instead of id: the report of one run"}}),
    _tool("procedures_compile", "Turn repeated work into a procedure now. Without arguments it tries everything that has been solved at least three times. "
          "scan reads the stored conversations first; cases names the ones to use (see procedures_list).",
          {"cases": {"type": "array", "items": {"type": "string"}}, "name": {"type": "string"}, "scan": {"type": "boolean"},
           "days": {"type": "integer", "description": "scan: how far back (default 60)"}, "read_pages": {"type": "boolean", "description": "Load the pages of those cases again to learn how to read them"}}),
    _tool("procedures_run", "Run a saved procedure with other values. mode=rehearse reads for real and says what it would write without doing it. "
          "resume continues a run that stopped to ask, with the answer.",
          {"id": _ID, "inputs": {"type": "object", "description": "{parameter: value}"}, "mode": {"type": "string", "enum": ["run", "rehearse"]},
           "resume": {"type": "string", "description": "run_id of a paused or failed run"}, "answer": {"type": "string", "description": "resume: the reply to its question"}}),
    _tool("procedures_edit", "Change a procedure, or create one with new=true. Every change is a new version tested against its stored cases; the earlier ones stay. "
          "step changes one step: {id, args?, checks?, tool?, when?}.",
          {"id": _ID, "changes": {"type": "object", "description": "name, intent, phrases, params, steps, answer"}, "step": {"type": "object"},
           "note": {"type": "string"}, "new": {"type": "boolean"}}),
    _tool("procedures_disable", "Turn a procedure off so requests go to the model again, or on with on=true.", {"id": _ID, "on": {"type": "boolean"}}, ("id",)),
    _tool("procedures_versions", "The versions of a procedure with why each was made; use goes back to one.", {"id": _ID, "use": {"type": "integer"}}, ("id",)),
    _tool("page_fields", "Read named fields of a web page or JSON address with rules, without a model. Says which fields were not found.",
          {"url": {"type": "string"}, "fields": {"type": "object", "description": _FIELDS_DOC}, "tier": {"type": "string", "enum": ["auto", "http", "browser"]}}, ("url", "fields")),
]
