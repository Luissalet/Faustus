"""Lessons: a task the person showed to Baird, on its way to being a procedure that can be asked for by name.

``learn`` reads the demonstration and writes a draft procedure, ``answer`` settles what could not be known, ``rehearse`` repeats it
with another case without saving anything, ``keep`` gives it its name. The procedure itself lives in `src.procedures`, which runs it."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import uuid
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src import procedures
from src.contracts.base import now_iso
from src.owner_identity import DEFAULT_LOCAL_OWNER
from src.procedures.program import ProcedureError, fold
from src.teach_mode import persistence, understand

logger = logging.getLogger(__name__)
APP = "baird"
KIND = "lesson"
_SLIM = ("n", "at", "action", "target", "value", "keys", "secret", "unread", "commit", "url", "window", "shots", "said", "dialog", "idle", "corrected")


class LessonError(ProcedureError):
    pass


# ── The apps ─────────────────────────────────────────────────────────────

def _manager() -> Any:
    from src.tool_utils import get_mcp_manager
    return get_mcp_manager()


def _plugin_of(service: str) -> Any:
    """The installed plugin whose app answers with that service name."""
    from src import plugins
    wanted = fold(service)
    for plugin in plugins.load_plugins().values():
        names = [plugin.health_expect.get("service"), *(plugin.identify or {}).get("service", [])]
        if any(fold(n) == wanted for n in names if n):
            return plugin
    return None


def _key(name: Any) -> str:
    """One word for an app however it is written: «Kafka's Hoard», ``kafka-hoard`` and ``kafka`` are the same."""
    from src.plugins import fold as plain
    kept = [w for w in plain(name).split() if w not in ("hoard", "hoards")]
    head = " ".join(kept)
    return head[:-1] if len(kept) == 1 and head.endswith("s") and len(head) > 4 else head


def _server_of(names: Iterable[str]) -> str:
    """The connected server of an app, by any of its names."""
    wanted = {_key(n) for n in names if n} - {""}
    for server, conn in list(getattr(_manager(), "_connections", {}).items()):
        if conn.get("status") == "connected" and wanted & {_key(conn.get("name")), _key(conn.get("hub_app")), _key(server)}:
            return server
    return ""


def _hub_tools(app: str) -> List[Dict[str, Any]]:
    from src import family_memory
    status, body = family_memory.hub_call("GET", f"/api/apps/{app}/tools", None, 12)
    rows = body.get("tools") if status == 200 and isinstance(body, dict) else None
    return [t for t in rows or () if isinstance(t, dict) and t.get("name")]


def _read_only(tool: Mapping[str, Any]) -> bool:
    notes = tool.get("annotations")
    return bool(notes.get("readOnlyHint") if isinstance(notes, Mapping) else getattr(notes, "readOnlyHint", False))


async def tools_of(service: str) -> List[Dict[str, Any]]:
    """The tools of the app behind a page, with how each one is called from a procedure."""
    plugin = await asyncio.to_thread(_plugin_of, service)
    server = _server_of([plugin.id, plugin.name] if plugin else [service])
    if server:
        rows = [{**t, "call": f"mcp__{server}__{t['name']}"} for t in getattr(_manager(), "_tools", {}).get(server, [])]
    else:
        app = plugin.id if plugin else _key(service)
        rows = [{**t, "app": app} for t in await asyncio.to_thread(_hub_tools, app)]
    return [{"name": t["name"], "description": str(t.get("description") or ""), "input_schema": t.get("input_schema") or t.get("inputSchema") or {},
             "read_only": _read_only(t), **{k: t[k] for k in ("call", "app") if t.get(k)}} for t in rows]


async def call(tool: Mapping[str, Any], args: Mapping[str, Any]) -> Tuple[Any, List[Dict[str, Any]]]:
    """One tool of an app, outside any procedure: its answer and its pictures."""
    if tool.get("call"):
        from src.procedures.trace import payload_of
        raw = await _manager().call_tool(tool["call"], dict(args))
        if not isinstance(raw, Mapping) or raw.get("exit_code"):
            raise LessonError(str((raw or {}).get("error") or (raw or {}).get("stderr") or "The app did not answer")[:400], "teach.app")
        return payload_of(raw), list(raw.get("images") or ())
    from src import assignments
    said, answer, why = await asyncio.to_thread(assignments._call, tool["app"], tool["name"], dict(args), 120)
    if said != "ok":
        raise LessonError(why or "The app refused it", "teach.app")
    return answer, [answer["_image"]] if isinstance(answer, Mapping) and isinstance(answer.get("_image"), Mapping) else []


def baird_tool(name: str) -> Dict[str, str]:
    from src import plugins
    plugin = plugins.get(APP)
    server = _server_of([APP, plugin.name if plugin else "Baird's Hoard"])
    return {"call": f"mcp__{server}__{name}"} if server else {"app": APP, "name": name}


async def baird(name: str, **args: Any) -> Any:
    answer, _pictures = await call(baird_tool(name), args)
    if not isinstance(answer, Mapping):
        raise LessonError("Baird did not answer", "teach.app")
    return answer


async def picture(ident: str, name: str) -> Tuple[bytes, str]:
    if not re.fullmatch(r"[\w.-]{1,80}", ident) or not re.fullmatch(r"\d{3}[abc]\.jpg", name):
        raise LessonError("There is no such picture", "teach.not_found")
    _answer, pictures = await call(baird_tool("demo_shot"), {"id": ident, "name": name})
    if not pictures:
        raise LessonError("There is no such picture", "teach.not_found")
    data = str(pictures[0].get("data") or pictures[0].get("url") or "")
    return base64.b64decode(data.partition("base64,")[2] or data), str(pictures[0].get("mimeType") or pictures[0].get("mime") or "image/jpeg")


# ── Storage ──────────────────────────────────────────────────────────────

def _bucket(owner: str) -> str:
    """Without accounts the store keeps things under the local owner; procedures keep theirs under none."""
    return owner or DEFAULT_LOCAL_OWNER


def _save(owner: str, lesson: Dict[str, Any]) -> Dict[str, Any]:
    return persistence.store().put(KIND, lesson, owner=_bucket(owner), status=lesson["state"])


def get(owner: str, lesson_id: str = "") -> Dict[str, Any]:
    if not lesson_id:
        rows = every(owner, limit=1)
        lesson_id = rows[0]["id"] if rows else ""
    row = persistence.store().get(KIND, lesson_id, owner=_bucket(owner)) if lesson_id else None
    if row is None:
        raise LessonError("There is no such lesson", "teach.not_found")
    return row


def every(owner: str, limit: int = 50) -> List[Dict[str, Any]]:
    rows = [r for r in persistence.store().list(KIND, owner=_bucket(owner), limit=200) if r.get("state") != "discarded"]
    return sorted(rows, key=lambda r: str(r.get("created_at") or ""), reverse=True)[:limit]


# ── Learning ─────────────────────────────────────────────────────────────

async def _lookup(demo: Mapping[str, Any], tools: Mapping[str, Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
    """For the presses on a row whose request carries an id: where the app's own lists say that id."""
    out: Dict[str, Any] = {}
    steps, _dropped = understand.useful(demo)
    for step in steps:
        source = understand.chosen_row(steps, step) or {}
        cells, offered = (source.get("target") or {}).get("row") or [], tools.get(step["window"].get("service")) or ()
        if not step.get("commit") or not cells or not offered:
            continue
        writer = next((r for w in step.get("requests") or () if w["method"] != "GET" for r in understand.match_tool(w, (), offered) if r["id_param"] and r["id"]), None)
        if writer is None:
            continue
        ident, nouns = str(writer["id"]), {understand.stem(w) for w in understand.words(writer["tool"])}
        found = []
        lists = [t for t in offered if t["read_only"] and not (t["input_schema"].get("required") or ()) and
                 set(understand.words(t["name"])) & {"list", "all", "search", "overview", "find"}]
        lists.sort(key=lambda t: -len(nouns & {understand.stem(w) for w in understand.words(t["name"])}))
        for tool in lists[:4]:
            try:
                answer, _pics = await call({**tool}, {})
            except Exception:  # noqa: BLE001 - another list may do
                continue
            found.append((tool["name"], answer))
        hit = understand.id_lookup(ident, cells, found)
        if hit is None:     # the press took it off the list: any other row says where names and ids are
            hit = next((h for name, answer in found for h in [_shape_of(name, answer, cells)] if h), None)
        if hit:
            out[str(step["n"])] = hit
    return out


def _shape_of(tool: str, answer: Any, cells: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The list whose rows have an id and a name, when the row itself is no longer there."""
    names = ("title", "name", "titulo", "nombre", "label", "subject", "concept", "concepto")
    stack: List[Tuple[str, Any]] = [("", answer)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, list) and value and isinstance(value[0], Mapping) and "id" in value[0]:
            field = next((n for n in names if isinstance(value[0].get(n), str)), None)
            cell = next((c for c in cells if not re.search(r"\d", c)), None)
            if field and cell:
                return {"tool": tool, "in": path, "field": f"/{field}", "value": cell, "at": "/id", "others": understand.other_rows(value, field, cell)}
        elif isinstance(value, Mapping):
            stack += [(f"{path}/{k}", v) for k, v in value.items()]
    return None


async def _read(demos: Sequence[Mapping[str, Any]], *, answers: Mapping[str, Any], choices: Mapping[str, Any], session: str) -> Dict[str, Any]:
    demo = demos[0]
    services = sorted({s["window"]["service"] for s in demo.get("steps") or () if s.get("window", {}).get("service")})
    tools = {s: rows for s in services if (rows := await tools_of(s))}
    act = baird_tool("demo_act")
    lookups = await _lookup(demo, tools)
    plan = understand.build(demo, tools=tools, others=demos[1:], answers=answers, choices=choices, lookups=lookups,
                            act={"tool": act["call"]} if act.get("call") else {"app": act["app"], "tool": act["name"]}, session=session)
    plan["another"] = {p["name"]: hit["others"][0] for hit in lookups.values() if hit.get("others") for p in plan["params"] if understand.fold(p["example"]) == understand.fold(hit["value"])}
    return plan


async def learn(owner: str, demo_id: str = "", *, second_for: str = "", model: bool = True) -> Dict[str, Any]:
    """A new lesson from a demonstration, or a second demonstration for a lesson that already exists."""
    demo = await baird("demo_get", id=demo_id)
    if all(step["action"] == "open" for step in demo.get("steps") or ()):      # nothing was done in the page
        raise LessonError("That demonstration has no steps", "teach.empty")
    if demo.get("state") == "recording":
        raise LessonError("The demonstration is still going on: finish it first", "teach.busy")
    if second_for:
        lesson = get(owner, second_for)
        if demo["id"] not in lesson["demos"]:
            lesson["demos"].append(demo["id"])
    else:
        lesson = next((r for r in every(owner) if r["demos"][0] == demo["id"]), None) or {
            "id": f"lesson_{uuid.uuid4().hex[:12]}", "demos": [demo["id"]], "answers": {}, "choices": {}, "named": {}, "created_at": now_iso(),
            "session": "tarea-" + re.sub(r"[^\w-]+", "-", demo["id"].removeprefix("demo-"))[:40], "procedure_id": "", "run": None, "inputs": {}, "state": "new"}
    return await _plan(owner, lesson, model=model and not lesson.get("named"))


async def _plan(owner: str, lesson: Dict[str, Any], *, model: bool = False) -> Dict[str, Any]:
    demos = [await baird("demo_get", id=i) for i in lesson["demos"]]
    plan = await _read(demos, answers=lesson["answers"], choices=lesson["choices"], session=lesson["session"])
    if model:
        from src.teach_mode import naming
        lesson["named"] = await naming.suggest(owner, demos[0], plan)
        for number, verdict in (lesson["named"].get("values") or {}).items():
            lesson["choices"].setdefault(number, verdict)
        if lesson["named"].get("values"):
            plan = await _read(demos, answers=lesson["answers"], choices=lesson["choices"], session=lesson["session"])
    named = lesson.get("named") or {}
    if named.get("name"):
        plan["name"] = named["name"]
    if named.get("intent"):
        plan["intent"] = named["intent"]
    names = {p["name"] for p in plan["params"]}
    plan["phrases"] = [p for p in named.get("phrases") or () if set(re.findall(r"\{(\w+)\}", p)) <= names] + plan["phrases"]
    if lesson.get("name"):
        plan["name"] = lesson["name"]
    lesson.update(title=plan["name"], language=demos[0].get("language") or "es", surface=demos[0].get("surface"),
                  steps=[{k: s[k] for k in _SLIM if k in s} for s in demos[0]["steps"]], said=demos[0].get("said") or [],
                  windows=demos[0].get("windows") or [], questions=plan["questions"], values=plan["values"], dropped=plan["dropped"], replaced=plan["replaced"],
                  origin=plan["from"], suggested={**understand.another_case(plan["params"], demos[0]), **plan["another"]}, run=None)
    doc = {k: plan[k] for k in ("name", "intent", "phrases", "params", "steps", "answer")}
    if lesson["procedure_id"]:
        procedures.edit(owner, lesson["procedure_id"], doc, note="read again from the demonstration")
    else:
        lesson["procedure_id"] = _create(owner, doc, lesson)["id"]
    lesson["state"] = "question" if plan["questions"] else "ready"
    return view(owner, _save(owner, lesson))


def _create(owner: str, doc: Dict[str, Any], lesson: Mapping[str, Any]) -> Dict[str, Any]:
    name, k = doc["name"], 2
    while True:
        try:
            procedures.get(owner, doc["name"])
        except ProcedureError:
            break
        doc["name"], k = f"{name} {k}", k + 1
    return procedures.create(owner, **doc, origin="demonstration", source_ref=lesson["demos"][0], status="draft")


async def answer(owner: str, lesson_id: str = "", *, answers: Optional[Mapping[str, Any]] = None, choices: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """What the person answers to the questions, and which values change (``param``) or stay (``constant``), by step number or field name."""
    lesson = get(owner, lesson_id)
    known = {q["id"]: q for q in lesson.get("questions") or ()}
    for key, value in (answers or {}).items():
        if key == "same":
            option = next((o for o in known.get("same", {}).get("options", [])[1:] if fold(o) == fold(value)), None)
            if option:
                lesson["choices"][fold(option)] = "param"
        lesson["answers"][key] = value
    for key, value in (choices or {}).items():
        if value not in ("param", "constant"):
            raise LessonError("Each value either changes (param) or stays (constant)")
        lesson["choices"][str(key) if str(key).lstrip("-").isdigit() else fold(key)] = value
    return await _plan(owner, lesson)


async def rehearse(owner: str, lesson_id: str = "", inputs: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Repeat the task with another case. Pages are filled in and nothing is saved; tools say what they would do."""
    lesson = get(owner, lesson_id)
    given = {**(lesson.get("suggested") or {}), **{k: v for k, v in (inputs or {}).items() if v not in (None, "")}}
    lesson["inputs"] = given
    run = await procedures.run(owner, lesson["procedure_id"], given, mode="rehearse")
    lesson["run"] = _slim_run(run)
    lesson["state"] = "tried" if run["state"] == "rehearsed" else "asking" if run["state"] == "paused" else "failed"
    return view(owner, _save(owner, lesson))


async def resume(owner: str, lesson_id: str = "", reply: Any = None) -> Dict[str, Any]:
    """Go on with a rehearsal that stopped to ask."""
    lesson = get(owner, lesson_id)
    if not lesson.get("run") or lesson["run"]["state"] != "paused":
        raise LessonError("This lesson is not waiting for an answer")
    # A step stopped by the gate wants a yes or a no, not words.
    allow = {"allow": {"allow": True, "task": "task"}.get(str(reply), False)} if lesson["run"].get("asks") == "permission" else {}
    run = await procedures.resume(owner, lesson["run"]["run_id"], answer=reply, **allow)
    lesson["run"] = _slim_run(run)
    lesson["state"] = "tried" if run["state"] == "rehearsed" else "asking" if run["state"] == "paused" else "failed"
    return view(owner, _save(owner, lesson))


def _slim_run(run: Mapping[str, Any]) -> Dict[str, Any]:
    keep = ("run_id", "state", "mode", "inputs", "answer", "question", "options", "waiting_step", "failed", "seconds")
    steps = []
    for row in run.get("steps") or ():
        result = row.get("result") if isinstance(row.get("result"), Mapping) else {}
        state = {"would": "would", "skipped": "skipped"}.get(result.get("status"), row["state"]) if row["state"] == "done" else row["state"]
        shown = {k: result[k] for k in ("status", "note", "shots", "session", "page", "seen", "found", "refused", "proposal", "question") if k in result}
        steps.append({"id": row["id"], "label": row.get("label"), "tool": row.get("tool"), "state": state, "args": row.get("args") or {},
                      "note": row.get("note") or "", "result": shown})
    slim = {**{k: run[k] for k in keep if run.get(k) not in (None, "")}, "steps": steps}
    if run.get("approval_id"):
        slim.update(asks="permission", options=[{"label": "Allow once", "value": "allow"}, {"label": "Allow for this task", "value": "task"}, {"label": "Deny", "value": "deny"}])
    return slim


async def keep(owner: str, lesson_id: str = "", *, name: str = "", phrases: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Give the procedure its name and let it be asked for."""
    lesson = get(owner, lesson_id)
    if lesson.get("questions"):
        raise LessonError("There are questions left to answer before keeping it", "teach.questions")
    current = procedures.get(owner, lesson["procedure_id"])
    if any(p["id"] != current["id"] and p["status"] != "disabled" and fold(p["name"]) == fold(name or current["name"]) for p in procedures.listing(owner)):
        raise LessonError("There is already one with that name", "teach.same_name")
    changes: Dict[str, Any] = {}
    if name.strip():
        changes["name"] = lesson["name"] = lesson["title"] = " ".join(name.split())[:120]
    if phrases is not None or name.strip():
        old = [p for p in current.get("phrases") or ()]
        called = " ".join(name.split())
        changes["phrases"] = list(dict.fromkeys([*(phrases or ()), *([called, understand.ordered(called, lesson.get("language") or "es")] if called else []), *old]))
    if changes:
        procedures.edit(owner, lesson["procedure_id"], changes, note="named by the person")
    procedures.set_status(owner, lesson["procedure_id"], "active")
    lesson["state"] = "kept"
    try:
        await baird("demo_release", session=lesson["session"])
    except Exception:  # noqa: BLE001 - its page closes by itself later
        pass
    return view(owner, _save(owner, lesson))


def discard(owner: str, lesson_id: str) -> Dict[str, Any]:
    lesson = get(owner, lesson_id)
    if lesson["procedure_id"] and lesson["state"] != "kept":
        try:
            procedures.set_status(owner, lesson["procedure_id"], "disabled")
        except ProcedureError:
            pass
    lesson["state"] = "discarded"
    _save(owner, lesson)
    return {"id": lesson_id, "state": "discarded"}


# ── What is shown ────────────────────────────────────────────────────────

def view(owner: str, lesson: Mapping[str, Any]) -> Dict[str, Any]:
    """The lesson with what the person did beside what the procedure does (and did in the rehearsal)."""
    try:
        proc = procedures.get(owner, lesson["procedure_id"])
    except ProcedureError:
        proc = {"steps": [], "params": [], "phrases": [], "status": "missing"}
    tried = {s["id"]: s for s in (lesson.get("run") or {}).get("steps") or ()}
    demo = {s["n"]: s for s in lesson["steps"]}
    pairs = []
    for step in proc["steps"]:
        numbers = (lesson.get("origin") or {}).get(step["id"], [])
        pairs.append({"id": step["id"], "label": step["label"], "tool": f"{step['app']}/{step['tool']}" if step.get("app") else step["tool"], "args": step["args"],
                      "effect": step["effect"], "did": [demo[n] for n in numbers if n in demo], "tried": tried.get(step["id"])})
    return {k: lesson[k] for k in ("id", "title", "state", "language", "surface", "demos", "said", "windows", "questions", "values", "dropped", "replaced", "suggested", "inputs",
                                   "created_at", "session") if k in lesson} | {
        "run": {k: v for k, v in (lesson.get("run") or {}).items() if k != "steps"} or None, "pairs": pairs,
        "procedure": {k: proc.get(k) for k in ("id", "name", "intent", "phrases", "params", "status", "version")}}


def brief(lesson: Mapping[str, Any]) -> Dict[str, Any]:
    """The same for a model: no pictures, no traces."""
    out = {k: lesson[k] for k in ("id", "title", "state", "questions", "suggested", "dropped") if lesson.get(k)}
    out["changes"] = [f"{v['label']} ({v['value']}): {v['why']}" for v in lesson["values"] if v["kind"] == "param"]
    out["fixed"] = [f"{v['label']} ({v['value']}): {v['why']}" for v in lesson["values"] if v["kind"] in ("constant", "today", "read")]
    out["steps"] = [f"{p['label'].get(lesson.get('language') or 'es')} [{p['tried']['state'] if p.get('tried') else p['tool'].rsplit('__', 1)[-1]}]" for p in lesson["pairs"]]
    out["tools_instead_of_clicks"] = [r["tool"] for r in lesson.get("replaced") or ()]
    out["procedure"] = {k: lesson["procedure"][k] for k in ("id", "name", "phrases", "status")}
    out["params"] = [p["name"] for p in lesson["procedure"]["params"] or ()]
    run = lesson.get("run")
    if run:
        out["rehearsal"] = {**{k: run[k] for k in ("state", "inputs", "question", "options", "failed") if k in run},
                            "would": [{"step": p["id"], "args": p["tried"]["args"]} for p in lesson["pairs"] if p.get("tried") and p["tried"]["state"] in ("would",)]}
    return out
