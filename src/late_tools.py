"""Tools that reach a chat after its first turn, used without changing its tool list.

The tool list sits ahead of the conversation, so one more tool makes the
model's server read all of it again: 25 seconds in a chat of 100,000 tokens.
With `agent_late_tools` on, a tool that arrives later is described at the end
of the request (or in the answer of `lookup_tools`) and the model runs it
through `use_tool`, which is in the list from the start.

`use_tool` exists only between Faustus and the model. A call to it becomes the
call it stands for as soon as it arrives (`unwrap_stream`), so permissions,
approvals, the log and the screen only know the real tool; and it goes back
into the history as it was written (`wrap`).
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Collection, Dict, Iterable, List, Optional, Sequence

NAME = "use_tool"

SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": NAME,
        "description": (
            "Run a tool that is not in this list but was described to you: in the runtime instructions beside the "
            "request, or by `lookup_tools`. Give its exact name and the arguments its own definition asks for; it "
            "does the same as calling it directly. Tools of this list are called directly, not through this one."),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact name of the tool to run"},
                "arguments": {"type": "object", "additionalProperties": True,
                              "description": "Its arguments, as its definition says"},
            },
            "required": ["name", "arguments"],
        },
    },
}

LOOKUP_HINT = ("Run the one you need with `use_tool`, giving its exact name and its arguments. "
               "It is ready now, there is nothing to load.")


#: Characters of definitions that come with a request for the tools closest to
#: it. The ones that do not fit are named in the catalogue, with one line.
NEAR_ROOM = 8_000


def that_fit(names: Iterable[str], room: int = NEAR_ROOM) -> List[str]:
    """The first of ``names`` whose definitions fit together."""
    from src.tool_serve import schema_for
    out = []
    for name in names:
        schema = schema_for(name)
        size = len(json.dumps(schema["function"], ensure_ascii=False)) if schema else room + 1
        if size <= room:
            out.append(name)
            room -= size
    return out


def name_of(schema: Any) -> str:
    fn = schema.get("function") if isinstance(schema, dict) else None
    return str((fn or {}).get("name") or "")


def describe(schemas: Iterable[Dict[str, Any]]) -> str:
    """The definitions of the late tools, for the end of the request."""
    lines = [json.dumps(s["function"], ensure_ascii=False, separators=(",", ":")) for s in schemas]
    if not lines:
        return ""
    return ("## More tools for this request\nThey do as much as the ones in your tool list; run them with "
            "`use_tool` (name, arguments). Definitions, one per line:\n" + "\n".join(lines))


def real_call(name: str, arguments: Any) -> Optional[tuple]:
    """(tool, arguments as JSON) a `use_tool` call stands for; None if it names none."""
    if name != NAME:
        return None
    try:
        given = json.loads(arguments) if isinstance(arguments, str) else dict(arguments or {})
    except (TypeError, ValueError):
        return None
    if not isinstance(given, dict):
        return None
    tool = str(given.pop("name", "") or given.pop("tool", "") or "").strip().strip("`")
    if not tool or tool == NAME:
        return None
    inner = given.pop("arguments", None)
    if inner is None:
        inner = given.pop("args", None)
    if isinstance(inner, str):
        try:
            inner = json.loads(inner) if inner.strip() else {}
        except ValueError:
            return tool, inner
    if inner is None or (inner == {} and given):
        inner = given  # the arguments written beside the name
    return tool, json.dumps(inner, ensure_ascii=False)


async def unwrap_stream(stream: AsyncIterator[str]) -> AsyncIterator[str]:
    """The same stream with every `use_tool` call turned into the call it stands for."""
    async for chunk in stream:
        if NAME in chunk and '"tool_calls"' in chunk and chunk.startswith("data: {"):
            try:
                event = json.loads(chunk[6:])
            except ValueError:
                event = None
            if isinstance(event, dict) and event.get("type") == "tool_calls":
                for call in event.get("calls") or ():
                    real = real_call(call.get("name", ""), call.get("arguments"))
                    if real:
                        call["name"], call["arguments"] = real
                chunk = f"data: {json.dumps(event)}\n\n"
        yield chunk


def wrap(messages: Sequence[Dict], listed: Collection[str]) -> List[Dict]:
    """Calls to tools the list does not have, as the model writes them."""
    if NAME not in listed:
        return list(messages)
    from src.tool_serve import READY_HINT
    out = []
    for message in messages:
        if message.get("role") == "tool" and isinstance(message.get("content"), str) and READY_HINT in message["content"]:
            message = {**message, "content": message["content"].replace(READY_HINT, LOOKUP_HINT)}
        calls = message.get("tool_calls") if message.get("role") == "assistant" else None
        if calls and any(name_of(c) and name_of(c) not in listed for c in calls):
            message = {**message, "tool_calls": [_wrapped(c) if name_of(c) not in listed else c for c in calls]}
        out.append(message)
    return out


def _wrapped(call: Dict[str, Any]) -> Dict[str, Any]:
    fn = call.get("function") or {}
    try:
        arguments = json.loads(fn.get("arguments") or "{}")
    except (TypeError, ValueError):
        arguments = fn.get("arguments")
    return {**call, "function": {**fn, "name": NAME, "arguments": json.dumps(
        {"name": fn.get("name"), "arguments": arguments}, ensure_ascii=False)}}
