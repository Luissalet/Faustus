"""agent_tools/miniapp_tools.py -- the five tools of the mini apps (src/miniapps).

    miniapp_make     a small app from what the person asks for; it is written, tried and shown in the conversation
    miniapp_change   the same app with a change, as a new version (its data stays)
    miniapp_list     the person's apps with their one live line; with `id`, one of them: what it keeps, its versions
    miniapp_data     read or write what an app keeps («apunta dos lavadoras de hoy», «¿cuántas en noviembre?»)
    miniapp_keep     put it among the person's things, take it out, go back to a version, bring it back

The code is written by a call of its own, with the guide of the kit: the model of the conversation only passes on what
the person said. The conversation shows the app because the output names its address, /apps/<id>.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional

from src import panels


def _args(content: Any) -> Dict[str, Any]:
    if isinstance(content, dict):
        return dict(content)
    try:
        value = json.loads((content or "").strip() or "{}")
    except (ValueError, AttributeError):
        return {}
    return value if isinstance(value, dict) else {}


def _error(tool: str, text: str, cls: str = "miniapp.failed") -> Dict[str, Any]:
    return {"error": f"{tool}: {text}", "error_class": cls, "exit_code": 1}


def _find(ref: Any) -> str:
    """The id of an app from its id, its name or part of it."""
    from src.miniapps import store
    ref = str(ref or "").strip()
    rows = store.list_apps()
    if not ref:
        raise panels.PanelError("say which app (`id`): " + ", ".join(f"{a['name']} [{a['id']}]" for a in rows[:12]), "miniapp.bad_args")
    ref = ref.removeprefix("/apps/").removeprefix("hoard://faustus/miniapp/")
    exact = [a for a in rows if ref == a["id"] or panels._ascii(ref).lower() == panels._ascii(a["name"]).lower()]  # noqa: SLF001
    part = [a for a in rows if panels._ascii(ref).lower() in panels._ascii(a["name"]).lower()]  # noqa: SLF001
    found = exact or part
    if len(found) == 1:
        return found[0]["id"]
    if not found:
        raise panels.PanelError(f"no app {ref!r}; there are: " + (", ".join(f"{a['name']} [{a['id']}]" for a in rows[:20]) or "none yet"), "miniapp.not_found")
    raise panels.PanelError(f"{ref!r} is more than one: " + ", ".join(f"{a['name']} [{a['id']}]" for a in found[:12]), "miniapp.bad_args")


def _name(app_id: str) -> str:
    from src.miniapps import store
    return str(store.meta(app_id).get("name") or app_id)


def _reporter(ctx: Dict[str, Any]):
    send = (ctx or {}).get("progress_cb")

    async def progress(p: Dict[str, Any]) -> None:
        if send:
            await send({"elapsed_s": p.get("seconds") or 0, "message": p["text"], "tail": p["text"]})
    return progress


def _made(out: Dict[str, Any], what: str) -> str:
    test = out.get("test") or {}
    lines = [f"{what} «{out['name']}» [{out['id']}], version {out['version']}: /apps/{out['id']}",
             "It is already on screen in this conversation, working. " + ("It is a draft until the person saves it with its button (or miniapp_keep)." if out["state"] == "draft" else "It is saved among the person's things.")]
    if test.get("tested") is False:
        lines.append(f"It could not be tried here ({test.get('why') or 'no browser'}).")
    elif test.get("ok"):
        lines.append(f"Tried by pressing everything, on a phone, empty and a year from now: no faults. On it: {', '.join((test.get('controls') or [])[:16])}.")
    else:
        lines.append("Tried; still wrong, say it plainly: " + "; ".join((test.get("problems") or [])[:4]))
    lines.append("Tell the person in one or two sentences what it does that they could not guess. Do not describe the code or paste it. For any change use miniapp_change.")
    return "\n".join(lines)


class MiniappMakeTool:
    async def execute(self, content: Any, ctx: dict) -> dict:
        from src.miniapps import maker
        a, ctx = _args(content), ctx or {}
        request = str(a.get("request") or a.get("what") or a.get("description") or "").strip()
        said = str(ctx.get("task_text") or "").strip()
        try:
            out = await maker.make(request or said, owner=ctx.get("owner") or "", session=str(ctx.get("session_id") or ""), context=_context(request, said, a.get("context")), apps=_list(a.get("apps")),
                                   model=str(ctx.get("turn_model") or ""), endpoint=str(ctx.get("turn_endpoint_url") or ""), progress=_reporter(ctx))
        except (maker.MakerError, panels.PanelError) as exc:
            return _error("miniapp_make", getattr(exc, "detail", None) or str(exc))
        return {"output": _made(out, "Made"), "exit_code": 0, "result": out}


class MiniappChangeTool:
    async def execute(self, content: Any, ctx: dict) -> dict:
        from src.miniapps import maker, store
        a, ctx = _args(content), ctx or {}
        said = str(ctx.get("task_text") or "").strip()
        try:
            app_id = await asyncio.to_thread(_find, a.get("id") or a.get("app") or await asyncio.to_thread(_of_session, ctx.get("session_id")))
            request = str(a.get("request") or a.get("change") or "").strip()
            out = await maker.change(app_id, request or said, owner=ctx.get("owner") or "", context=_context(request, said, a.get("context")), model=str(ctx.get("turn_model") or ""),
                                     endpoint=str(ctx.get("turn_endpoint_url") or ""), progress=_reporter(ctx), fixing=bool(a.get("fix")))
        except (maker.MakerError, panels.PanelError) as exc:
            return _error("miniapp_change", getattr(exc, "detail", None) or str(exc))
        await asyncio.to_thread(store.set_app, app_id, session=str(ctx.get("session_id") or "") or None)
        return {"output": _made(out, "Changed"), "exit_code": 0, "result": out}


def _list(value: Any) -> Optional[List[str]]:
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    return [str(v) for v in value if v] if isinstance(value, list) and value else None


def _context(request: str, said: str, extra: Any) -> str:
    """The person's own words go along when the model of the conversation put it in others."""
    parts = [f"The person wrote: {said[:3000]}"] if said and said.strip() != request.strip() else []
    return "\n".join(parts + ([str(extra)[:3000]] if extra else []))


def _of_session(session_id: Any) -> str:
    from src.miniapps import store
    return next((a["id"] for a in store.list_apps() if session_id and a["session"] == str(session_id)), "")


class MiniappListTool:
    async def execute(self, content: Any, ctx: dict) -> dict:
        a = _args(content)

        def one(ref: str) -> Dict[str, Any]:
            from src.miniapps import data, store
            app = store.get(_find(ref), code=bool(a.get("code")))
            app["lists"], app["versions"] = data.lists(app["id"]), store.versions(app["id"])[:12]
            app["values"] = {k: v for k, v in data.read(app["id"])["values"].items() if not k.startswith(("things:", "seed:", "fold:"))}
            return app

        def everything() -> Dict[str, Any]:
            from src.miniapps import store
            return {"apps": store.list_apps(), "examples": [{"id": e["id"], "name": e["name"], "about": e.get("about")} for e in store.examples()]}
        try:
            out = await asyncio.to_thread(one, a["id"]) if a.get("id") else await asyncio.to_thread(everything)
        except panels.PanelError as exc:
            return _error("miniapp_list", exc.detail, exc.error_class)
        if a.get("id"):
            text = [f"«{out['name']}» [{out['id']}] version {out['version']}, {out['state']}: /apps/{out['id']}", out["summary"] or out["description"], "Keeps:"]
            text += [f"- list `{x['name']}`: {x['items']} items with {', '.join(x['fields'])}" for x in out["lists"]] or ["- nothing yet"]
            text += [f"- value `{k}`: {json.dumps(v, ensure_ascii=False)[:160]}" for k, v in out["values"].items()]
            text += ["Versions:"] + [f"- {v['version']}{' (now)' if v['current'] else ''} {v['at']}: {v['note'][:120]}" for v in out["versions"]]
            if a.get("code"):
                text += ["Code:", out["code"]]
        else:
            text = [f"- {x['name']} [{x['id']}]{' (draft)' if x['state'] == 'draft' else ''}: {x['summary'] or x['description']}" for x in out["apps"]] or ["No mini apps yet."]
            if out["examples"]:
                text += ["Ready-made, to start from (miniapp_keep example=<id>):"] + [f"- {e['id']}: {e['name']}, {e['about']}" for e in out["examples"]]
        return {"output": "\n".join(t for t in text if t), "exit_code": 0, "result": out}


class MiniappDataTool:
    """`action`: read | add | update | remove | value."""

    async def execute(self, content: Any, ctx: dict) -> dict:
        a = _args(content)

        def work() -> Dict[str, Any]:
            from datetime import datetime

            from src.miniapps import data
            app_id, name, action = _find(a.get("id") or a.get("app")), str(a.get("list") or "").strip(), str(a.get("action") or "read").strip().lower()
            now = data.read(app_id)
            have = {n: rows for n, rows in now["lists"].items()}
            if action == "read":
                if name:
                    rows = have.get(name)
                    if rows is None:
                        raise panels.PanelError(f"there is no list {name!r}; there are: {', '.join(have) or 'none yet'}", "miniapp.not_found")
                    where = a.get("where") if isinstance(a.get("where"), dict) else {}
                    since, until = str(a.get("since") or ""), str(a.get("until") or "")
                    rows = [r for r in rows if all(str(r.get(k, "")).lower() == str(v).lower() for k, v in where.items()) and (not since or str(r.get("at") or "") >= since) and (not until or str(r.get("at") or "")[:len(until)] <= until)]
                    limit = max(1, min(int(a.get("limit") or 100), 1000))
                    return {"id": app_id, "list": name, "count": len(rows), "items": rows[-limit:]}
                return {"id": app_id, "lists": data.lists(app_id), "values": {k: v for k, v in now["values"].items() if not k.startswith(("things:", "seed:", "fold:"))}}
            if action == "value":
                if not name or "value" not in a:
                    raise panels.PanelError("`list` is the key and `value` its new value", "miniapp.bad_args")
                data.write(app_id, [{"k": name, "t": "put", "v": a["value"]}], who="agent")
                return {"id": app_id, "changed": 1}
            if name not in have and len(have) == 1:
                name = next(iter(have))
            if not name:
                raise panels.PanelError(f"say the `list`: {', '.join(have) or 'it has none yet'}", "miniapp.bad_args")
            items = a.get("items") if isinstance(a.get("items"), list) else [a.get("item")] if a.get("item") is not None else []
            if action == "add":
                import uuid
                if not items or not all(isinstance(i, dict) for i in items):
                    raise panels.PanelError("`items` is a list of objects with the fields of that list", "miniapp.bad_args")
                stamp = datetime.now().astimezone().isoformat(timespec="seconds")
                rows = [{"at": stamp, **i, "id": str(i.get("id") or uuid.uuid4().hex[:12])} for i in items]
                known = {k for r in have.get(name, [])[-30:] for k in r}
                odd = sorted({k for r in rows for k in r} - known) if known else []
                data.write(app_id, [{"l": name, "k": r["id"], "t": "put", "v": r} for r in rows], who="agent")
                return {"id": app_id, "list": name, "added": [r["id"] for r in rows], **({"note": f"these fields are not used by the other items: {', '.join(odd)}; they use {', '.join(sorted(known))}"} if odd else {})}
            by_id = {r["id"]: r for r in have.get(name, [])}
            if action == "update":
                wrong = [i for i in items if not isinstance(i, dict) or str(i.get("id")) not in by_id]
                if not items or wrong:
                    raise panels.PanelError("each item needs the `id` of one that exists and the fields to change; read the list first", "miniapp.bad_args")
                data.write(app_id, [{"l": name, "k": str(i["id"]), "t": "set", "v": {k: v for k, v in i.items() if k != "id"}} for i in items], who="agent")
                return {"id": app_id, "list": name, "changed": len(items)}
            if action == "remove":
                ids = [str(i.get("id") if isinstance(i, dict) else i) for i in items]
                if not ids or any(i not in by_id for i in ids):
                    raise panels.PanelError("`items` are the ids to remove; read the list first", "miniapp.bad_args")
                data.write(app_id, [{"l": name, "k": i, "t": "del"} for i in ids], who="agent")
                return {"id": app_id, "list": name, "removed": len(ids)}
            raise panels.PanelError("`action` is read, add, update, remove or value", "miniapp.bad_args")
        try:
            out = await asyncio.to_thread(work)
        except panels.PanelError as exc:
            return _error("miniapp_data", exc.detail, exc.error_class)
        except (TypeError, ValueError) as exc:
            return _error("miniapp_data", str(exc), "miniapp.bad_args")
        return {"output": json.dumps(out, ensure_ascii=False, indent=1)[:24_000] + ("" if out.get("items") is not None or "lists" in out else f"\n«{_name(out['id'])}» shows it by itself: /apps/{out['id']}"), "exit_code": 0, "result": out}


class MiniappKeepTool:
    async def execute(self, content: Any, ctx: dict) -> dict:
        a = _args(content)

        def work() -> Dict[str, Any]:
            from src.miniapps import store
            if a.get("example"):
                return store.from_example(str(a["example"]))
            if a.get("undelete"):
                return store.bring_back(str(a["undelete"]))
            app_id = _find(a.get("id") or a.get("app") or _of_session((ctx or {}).get("session_id")))
            if a.get("remove"):
                store.remove(app_id)
                return {"id": app_id, "name": app_id, "removed": True, "state": "removed"}
            if a.get("version"):
                return store.restore(app_id, a["version"], with_data=bool(a.get("with_data")), by="agent")
            if a.get("name") or a.get("icon"):
                return store.change(app_id, name=a.get("name"), icon=a.get("icon"), note="Otro nombre", by="agent")
            return store.keep(app_id, a.get("saved") is not False)
        try:
            out = await asyncio.to_thread(work)
        except panels.PanelError as exc:
            return _error("miniapp_keep", exc.detail, exc.error_class)
        if out.get("removed"):
            return {"output": f"Removed {out['id']}; miniapp_keep undelete={out['id']} brings it back during a month.", "exit_code": 0, "result": out}
        where = "saved: it is among the person's things and opens in its own window" if out["state"] != "draft" else "taken off the person's things; it keeps its data"
        return {"output": f"«{out['name']}» [{out['id']}] version {out['version']}, {where}: /apps/{out['id']}", "exit_code": 0, "result": out}


HANDLERS = {"miniapp_make": MiniappMakeTool, "miniapp_change": MiniappChangeTool, "miniapp_list": MiniappListTool, "miniapp_data": MiniappDataTool, "miniapp_keep": MiniappKeepTool}
