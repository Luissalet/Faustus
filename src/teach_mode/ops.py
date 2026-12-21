"""``teach_task``: one tool for the whole of «mira cómo lo hago y repítelo». The chat, the MCP server and the routes use it."""
from __future__ import annotations

import json
from typing import Any, Dict, Mapping

from src.teach_mode import lessons

ACTIONS = ("watch", "note", "done", "status", "learn", "list", "get", "answer", "try", "go_on", "keep", "discard")

TEACH_TOOL_SCHEMAS = [{"type": "function", "function": {
    "name": "teach_task",
    "description": ("Learn a task by watching the person do it once, repeat it with another case and keep it under a name. Baird records the screen; Faustus works out what is fixed, what belongs "
                    "to the case and which steps an app's own tool already does. watch starts looking (give the url of the page, or nothing for this PC's windows); note keeps what the person says "
                    "meanwhile; done ends it, writes the procedure and rehearses it with other data without saving anything. learn does the same with an earlier demonstration (list shows them). "
                    "answer settles its questions and says which values change or stay; try rehearses with the inputs given; go_on answers a rehearsal that stopped to ask; keep gives it its name, "
                    "and from then on it is run by asking for it, or with procedures_run, or scheduled. Enseñar una tarea: mira esto, mira cómo lo hago, aprende a hacer esto, ya está, repítelo con otro."),
    "parameters": {"type": "object", "required": ["action"], "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "title": {"type": "string", "description": "watch: what the task is, in the person's words"},
        "url": {"type": "string", "description": "watch: the page where it is done"},
        "surface": {"type": "string", "enum": ["auto", "web", "pc"]},
        "text": {"type": "string", "description": "note: what the person says"},
        "demo_id": {"type": "string", "description": "learn: the demonstration (empty = the last one)"},
        "id": {"type": "string", "description": "The lesson (empty = the last one). With learn: add this demonstration as a second example of that lesson"},
        "answers": {"type": "object", "description": "answer: {question id: reply}"},
        "values": {"type": "object", "description": "answer: {field name: \"param\" if it changes, \"constant\" if it stays}"},
        "inputs": {"type": "object", "description": "try: {parameter: value} of another case; what is left out is made up"},
        "reply": {"type": "string", "description": "go_on: the answer to the rehearsal's question"},
        "name": {"type": "string", "description": "keep: the name to ask for it by"},
        "phrases": {"type": "array", "items": {"type": "string"}, "description": "keep: other ways of asking, with {parameter} where a value goes"},
        "language": {"type": "string", "enum": ["es", "en"]}}}}}]

async def call(args: Mapping[str, Any], *, owner: str) -> Dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    ident = str(args.get("id") or "")
    if action not in ACTIONS:
        raise lessons.LessonError(f"action is one of {', '.join(ACTIONS)}")
    if action == "watch":
        return await lessons.baird("demo_start", title=str(args.get("title") or ""), url=str(args.get("url") or ""), surface=str(args.get("surface") or "auto"),
                                   language="en" if args.get("language") == "en" else "es")
    if action == "note":
        return await lessons.baird("demo_note", text=str(args.get("text") or ""))
    if action == "status":
        return await lessons.baird("demo_status")
    if action == "done":
        ended = await lessons.baird("demo_stop")
        lesson = await lessons.learn(owner, str(ended.get("id") or ""), second_for=ident)
        return lesson if lesson["questions"] else await lessons.rehearse(owner, lesson["id"])
    if action == "learn":
        lesson = await lessons.learn(owner, str(args.get("demo_id") or ""), second_for=ident)
        return lesson if lesson["questions"] else await lessons.rehearse(owner, lesson["id"], args.get("inputs"))
    if action == "list":
        return {"lessons": [{k: r.get(k) for k in ("id", "title", "state", "created_at", "demos")} for r in lessons.every(owner)], **await _shown()}
    if action == "get":
        return lessons.view(owner, lessons.get(owner, ident))
    if action == "answer":
        return await lessons.answer(owner, ident, answers=args.get("answers"), choices=args.get("values"))
    if action == "try":
        return await lessons.rehearse(owner, ident, args.get("inputs"))
    if action == "go_on":
        return await lessons.resume(owner, ident, args.get("reply"))
    if action == "keep":
        return await lessons.keep(owner, ident, name=str(args.get("name") or ""), phrases=args.get("phrases"))
    return lessons.discard(owner, ident)


async def _shown() -> Dict[str, Any]:
    """Baird's demonstrations; the lessons are listed even when Baird is off."""
    try:
        rows = await lessons.baird("demo_list")
        return {"demos": rows.get("demos") or [], "current": rows.get("current") or {"state": "idle"}}
    except Exception as exc:  # noqa: BLE001
        return {"demos": [], "current": {"state": "off"}, "baird": str(exc)[:200]}


def render(out: Mapping[str, Any]) -> str:
    """For the model: the lesson in short, everything else as it is."""
    body = lessons.brief(out) if "pairs" in out else out
    if "pairs" in out and out["state"] in ("ready", "tried"):
        body = {**body, "next": "Show the person the rehearsal beside what they did and ask whether it is right; then keep it with a name."}
    elif "pairs" in out and out["questions"]:
        body = {**body, "next": "Ask the person all the questions at once, then call answer."}
    return json.dumps(body, ensure_ascii=False, indent=1, default=str)
