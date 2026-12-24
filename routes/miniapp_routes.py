"""routes/miniapp_routes.py -- the HTTP side of the mini apps (src/miniapps).

The window of an app (what a person opens, also on a phone)
  GET  /apps/                              all of them, with the box to ask for one; ?job= follows one being made
  GET  /apps/{id}                          the window; /apps/{id}/page is the app itself in its frame
  GET  /apps/{id}/manifest.webmanifest, icon.svg, icon.png      to install it
  GET  /apps/_/{host.js,host.css,theme.css,fonts/…}, /apps/sw.js

Making and changing
  GET  /api/miniapps?drafts=1              the apps, latest first, and the ones removed this month
  POST /api/miniapps/make                  {request, context?, apps?, uris?, session?, state?} -> a job
  GET  /api/miniapps/jobs/{job}            its progress and, at the end, `result`; POST …/stop
  GET  /api/miniapps/examples              ready-made ones; POST /api/miniapps/examples/{id}/use
  POST /api/miniapps/bring                 {html} an app saved to a file, back with its data
  GET  /api/miniapps/{id}                  one; POST …/change {request}, …/fix {request} -> a job
  POST …/keep {on} · …/rename {name?, icon?} · …/duplicate {data?} · …/remove · …/unremove · …/check
  GET  …/versions; POST …/restore {version, with_data?}
  GET|PUT …/code {code, css?}              by hand; GET …/file the app as one HTML file; GET …/shot.png?view=phone

What the app's page uses (contract of kit 1: these only grow)
  GET  …/data?since=                       {seq, lists, gone, values}; POST {since, client, ops} -> the same
  POST …/tell {text}                       «apunta una de color» -> {said, undo: [operations]}: for whoever has only the sentence
  GET  …/tables, …/history, …/data.json; POST …/data/back {at}
  GET  …/things?type=&app=&q=, …/thing?uri=&as=, …/preview?uri=, …/open?uri=      the other apps, read
  POST …/call {app, tool, args}, …/send {uri|text|url|json, to, title?}          and written to, as each one declares
  POST …/ask {prompt, json?}, …/notify {text}, …/remind {key, at|minutes|seconds, text} | {key, off}
  POST …/summary {summary}, …/files {data}; GET …/files/{name}
  GET  /api/miniapps/kit/{build}/{file}, /api/miniapps/icon/{name}.svg, /api/miniapps/asset?src=
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from core.middleware import require_admin
from src import model_line, panels
from src.auth_helpers import effective_user
from src.miniapps import data, health, host, house, jobs, kits, maker, reminders, store, tell

IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}
FRESH = {"Cache-Control": "no-cache"}


def _fail(exc: Exception) -> JSONResponse:
    if isinstance(exc, maker.MakerError):
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})
    cls = getattr(exc, "error_class", "")
    status = 404 if cls.endswith("not_found") else 409 if cls.endswith(("exists", "busy", "not_an_app")) else 502 if cls.endswith(("hub_down", "hub_error", "app_error", "no_model")) else 400
    return JSONResponse(status_code=status, content={"ok": False, "error": getattr(exc, "detail", None) or str(exc), "error_class": cls})


async def _json(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    return body if isinstance(body, dict) else {}


def setup_miniapp_routes() -> APIRouter:
    router = APIRouter(tags=["miniapps"])

    async def run(fn: Any, *args: Any, **kw: Any) -> Any:
        try:
            out = await asyncio.to_thread(fn, *args, **kw)
        except (panels.PanelError, maker.MakerError) as exc:
            return _fail(exc)
        except (OSError, ValueError) as exc:
            return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)[:400]})
        return {"ok": True, **out} if isinstance(out, dict) else out

    # -- the window ------------------------------------------------------------------------------------------------
    @router.get("/apps/sw.js")
    async def worker():
        return Response((host.HERE / "sw.js").read_bytes(), media_type="text/javascript", headers={**FRESH, "Service-Worker-Allowed": "/apps/"})

    @router.get("/apps/_/{name:path}")
    async def host_asset(name: str):
        found = host.asset(name)
        return Response(found[0], media_type=found[1], headers=IMMUTABLE if name.startswith("fonts/") else FRESH) if found else JSONResponse(status_code=404, content={"error": "not found"})

    @router.get("/apps")
    @router.get("/apps/")
    async def home(request: Request):
        require_admin(request)
        return HTMLResponse(host.home(), headers=FRESH)

    @router.get("/apps/manifest.webmanifest")
    async def home_manifest(request: Request):
        require_admin(request)
        return Response(json.dumps(host.home_manifest(), ensure_ascii=False), media_type="application/manifest+json", headers=FRESH)

    @router.get("/apps/icon.{kind}")
    async def home_icon(kind: str):
        body = await asyncio.to_thread(host.home_png) if kind == "png" else None
        return Response(body, media_type="image/png", headers=FRESH) if body else Response(host.icon_svg("apps", "layout-grid"), media_type="image/svg+xml", headers=FRESH)

    @router.get("/apps/{app_id}")
    async def window(app_id: str, request: Request):
        require_admin(request)
        busy = jobs.running(app_id)
        try:
            return HTMLResponse(await asyncio.to_thread(host.page, app_id, job=busy[0] if busy else None), headers=FRESH)
        except panels.PanelError:
            return HTMLResponse("<!doctype html><meta charset=utf-8><title>404</title><link rel=stylesheet href=/apps/_/theme.css><body class=h><div class=h-vacio><b>Esta app ya no está</b><a class=h-btn href=/apps/>Ver las miniapps</a></div>", status_code=404)

    @router.get("/apps/{app_id}/page")
    async def app_page(app_id: str, request: Request, theme: str = "dark", version: int = 0):
        require_admin(request)
        try:
            if isinstance((await asyncio.to_thread(host._meta, app_id)).get("app"), dict):  # noqa: SLF001
                body = await asyncio.to_thread(store.served, app_id, theme="light" if theme == "light" else "dark", version=version or None)
            else:
                body = (await asyncio.to_thread(panels.page_html, app_id)).replace("faustus-panel.js\"", f"faustus-panel.js\" data-panel=\"{app_id}\"", 1)
        except panels.PanelError as exc:
            return _fail(exc)
        return HTMLResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/apps/{app_id}/manifest.webmanifest")
    async def manifest(app_id: str, request: Request):
        require_admin(request)
        try:
            return Response(json.dumps(host.manifest(app_id), ensure_ascii=False), media_type="application/manifest+json", headers=FRESH)
        except panels.PanelError as exc:
            return _fail(exc)

    @router.get("/apps/{app_id}/icon.{kind}")
    async def icon(app_id: str, kind: str, request: Request):
        require_admin(request)
        try:
            name = (await asyncio.to_thread(host._meta, app_id)).get("icon")  # noqa: SLF001
        except panels.PanelError as exc:
            return _fail(exc)
        body = await asyncio.to_thread(host.icon_png, app_id, name) if kind == "png" else None
        return Response(body, media_type="image/png", headers=FRESH) if body else Response(host.icon_svg(app_id, name), media_type="image/svg+xml", headers=FRESH)

    # -- fixed addresses, before /api/miniapps/{id} ---------------------------------------------------------------------
    @router.get("/api/miniapps")
    async def apps(request: Request, drafts: bool = False):
        require_admin(request)
        return {"ok": True, "apps": await asyncio.to_thread(store.list_apps, drafts=drafts), "running": jobs.running(), "removed": await asyncio.to_thread(store.removed), "round": health.state()}

    @router.post("/api/miniapps/make")
    async def make(request: Request):
        require_admin(request)
        b = await _json(request)
        if not str(b.get("request") or "").strip():
            return JSONResponse(status_code=400, content={"ok": False, "error": "Di qué app quieres."})
        model_line.person_asks(request, "miniapps")
        return {"ok": True, **jobs.start("make", str(b["request"]), owner=effective_user(request) or "", context=str(b.get("context") or ""), apps=b.get("apps") or None, uris=[str(u) for u in b.get("uris") or []],
                                         session=str(b.get("session") or ""), state="draft" if b.get("state") == "draft" else "saved", by="person")}

    @router.get("/api/miniapps/jobs/{job_id}")
    async def job(job_id: str, request: Request):
        require_admin(request)
        found = jobs.get(job_id)
        return {"ok": True, **found} if found else JSONResponse(status_code=404, content={"ok": False, "error": "ese trabajo ya no está"})

    @router.post("/api/miniapps/jobs/{job_id}/stop")
    async def job_stop(job_id: str, request: Request):
        require_admin(request)
        return {"ok": jobs.stop(job_id)}

    @router.get("/api/miniapps/examples")
    async def examples(request: Request, lang: str = "es"):
        require_admin(request)
        return {"ok": True, "examples": store.examples(lang)}

    @router.post("/api/miniapps/examples/{example_id}/use")
    async def use_example(example_id: str, request: Request, lang: str = "es"):
        require_admin(request)
        return await run(store.from_example, example_id, lang=lang)

    @router.post("/api/miniapps/{app_id}/language")
    async def language(app_id: str, request: Request):
        """A ready-made app follows the language of the interface; one that was changed does not."""
        require_admin(request)
        lang = str((await _json(request)).get("lang") or "es")
        return {"ok": True, "changed": await asyncio.to_thread(store.follow, app_id, lang)}

    @router.post("/api/miniapps/bring")
    async def bring(request: Request):
        require_admin(request)
        return await run(store.bring, str((await _json(request)).get("html") or ""))

    @router.get("/api/miniapps/kit/{build}/{name:path}")
    async def kit(build: str, name: str):
        found = await asyncio.to_thread(kits.body, build, name)
        if not found:
            return JSONResponse(status_code=404, content={"error": "not found"})
        return Response(found[0], media_type=found[1], headers=IMMUTABLE if kits.BUILD_RE.match(build) or name.startswith("fonts/") else FRESH)

    @router.get("/api/miniapps/icon/{name}.svg")
    async def icon_of(name: str):
        return Response('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#000" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + host.icon_paths(name) + "</svg>",
                        media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

    @router.get("/api/miniapps/asset")
    async def asset(request: Request, src: str = ""):
        require_admin(request)
        if not src.startswith("/api/things/"):
            return JSONResponse(status_code=400, content={"error": "only the pictures of a thing"})
        from src.night import family as night_family
        body = await asyncio.to_thread(night_family.download, src, limit=20_000_000)
        if body is None:
            return JSONResponse(status_code=502, content={"error": "the Hub did not give it"})
        kind = "image/png" if body[:4] == b"\x89PNG" else "image/jpeg" if body[:2] == b"\xff\xd8" else "image/webp" if body[8:12] == b"WEBP" else "image/svg+xml" if body.lstrip()[:5] in (b"<svg ", b"<?xml") else "application/octet-stream"
        return Response(body, media_type=kind, headers={"Cache-Control": "private, max-age=300"})

    @router.post("/api/miniapps/round")
    async def round_(request: Request):
        """Try every kept app again now."""
        require_admin(request)
        return await health.round_(force=True)

    # -- one app -------------------------------------------------------------------------------------------------------
    base = "/api/miniapps/{app_id}"

    @router.get(base)
    async def one(app_id: str, request: Request):
        require_admin(request)
        return await run(store.get, app_id, code=False)

    def start(kind: str):
        async def handler(app_id: str, request: Request):
            require_admin(request)
            b = await _json(request)
            try:
                await asyncio.to_thread(store.meta, app_id)
                model_line.person_asks(request, "miniapps")
                return {"ok": True, **jobs.start(kind, str(b.get("request") or ""), app_id=app_id, owner=effective_user(request) or "", context=str(b.get("context") or ""), by="person")}
            except panels.PanelError as exc:
                return _fail(exc)
        return handler
    router.post(base + "/change")(start("change"))
    router.post(base + "/fix")(start("fix"))

    @router.post(base + "/keep")
    async def keep(app_id: str, request: Request):
        require_admin(request)
        return await run(store.keep, app_id, (await _json(request)).get("on") is not False)

    @router.post(base + "/rename")
    async def rename(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)

        def do() -> Dict[str, Any]:
            if isinstance(host._meta(app_id).get("app"), dict):  # noqa: SLF001
                return store.change(app_id, name=b.get("name") or None, icon=b.get("icon") or None, description=b.get("description"), note="Otro nombre", by="person")
            return store.public(panels.update(app_id, name=b.get("name") or None, icon=b.get("icon") or None, description=b.get("description")))
        return await run(do)

    @router.post(base + "/duplicate")
    async def duplicate(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(store.duplicate, app_id, name=b.get("name") or None, with_data=bool(b.get("data")))

    @router.post(base + "/remove")
    async def remove(app_id: str, request: Request):
        require_admin(request)
        return await run(lambda: store.remove(app_id) or {"removed": app_id})

    @router.post(base + "/unremove")
    async def unremove(app_id: str, request: Request):
        require_admin(request)
        return await run(store.bring_back, app_id)

    @router.post(base + "/check")
    async def check(app_id: str, request: Request):
        require_admin(request)
        try:
            return {"ok": True, **{k: v for k, v in (await maker.check(app_id)).items() if k != "text"}}
        except panels.PanelError as exc:
            return _fail(exc)

    @router.get(base + "/versions")
    async def versions(app_id: str, request: Request):
        require_admin(request)
        return await run(lambda: {"versions": store.versions(app_id)})

    @router.post(base + "/restore")
    async def restore(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(store.restore, app_id, b.get("version"), with_data=bool(b.get("with_data")))

    @router.get(base + "/code")
    async def code(app_id: str, request: Request, version: int = 0):
        require_admin(request)
        return await run(lambda: {k: v for k, v in store.get(app_id, version=version or None).items() if k in ("id", "name", "version", "code", "css")})

    @router.put(base + "/code")
    async def code_put(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(store.change, app_id, code=b.get("code"), css=b.get("css"), note="A mano", by="person")

    @router.get(base + "/file")
    async def file(app_id: str, request: Request, data_: bool = True):
        require_admin(request)
        try:
            body, name = await asyncio.to_thread(store.single_file, app_id, with_data=data_), store.meta(app_id)["name"]
        except panels.PanelError as exc:
            return _fail(exc)
        return Response(body, media_type="text/html; charset=utf-8", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quoted(name)}.html"})

    @router.get(base + "/icon.png")
    async def icon_png(app_id: str, request: Request):
        require_admin(request)
        try:
            return Response(await asyncio.to_thread(host.icon_png, app_id, (await asyncio.to_thread(host._meta, app_id)).get("icon")) or b"", media_type="image/png", headers=FRESH)  # noqa: SLF001
        except panels.PanelError as exc:
            return _fail(exc)

    @router.get(base + "/shot.png")
    async def shot(app_id: str, request: Request, view: str = ""):
        require_admin(request)
        try:
            f = store._folder(app_id) / ("check-phone.png" if view == "phone" else "check.png")  # noqa: SLF001
        except panels.PanelError as exc:
            return _fail(exc)
        return FileResponse(str(f), media_type="image/png", headers=FRESH) if f.is_file() else JSONResponse(status_code=404, content={"error": "no picture yet"})

    @router.get(base + "/phone")
    async def phone(app_id: str, request: Request):
        require_admin(request)
        return await run(host.phone, app_id, _origin(request))

    @router.get(base + "/phone.svg")
    async def phone_svg(app_id: str, request: Request):
        require_admin(request)
        found = await asyncio.to_thread(host.phone, app_id, _origin(request))
        return Response(host.qr_svg(found["url"]), media_type="image/svg+xml", headers=FRESH) if found.get("url") else JSONResponse(status_code=404, content={"error": found.get("why")})

    # -- the contract of the kit --------------------------------------------------------------------------------------------
    @router.get(base + "/data")
    async def read(app_id: str, request: Request, since: int = 0):
        require_admin(request)
        return await run(data.read, app_id, since)

    @router.post(base + "/data")
    async def write(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)

        def do() -> Dict[str, Any]:
            data.write(app_id, b.get("ops") or [], who="person")
            return data.read(app_id, int(b.get("since") or 0))
        return await run(do)

    @router.post(base + "/tell")
    async def told(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        model_line.person_asks(request, "miniapps")
        try:
            return {"ok": True, **await tell.tell(app_id, str(b.get("text") or ""), owner=effective_user(request) or "")}
        except (panels.PanelError, maker.MakerError) as exc:
            return _fail(exc)

    @router.get(base + "/tables")
    async def tables(app_id: str, request: Request):
        require_admin(request)
        return await run(lambda: {"lists": data.lists(app_id), "bytes": data.size(app_id)})

    @router.get(base + "/history")
    async def history(app_id: str, request: Request, limit: int = 200):
        require_admin(request)
        return await run(lambda: {"changes": data.history(app_id, limit)})

    @router.get(base + "/data.json")
    async def data_file(app_id: str, request: Request):
        require_admin(request)
        try:
            body, name = await asyncio.to_thread(data.read, app_id), host._meta(app_id)["name"]  # noqa: SLF001
        except panels.PanelError as exc:
            return _fail(exc)
        return Response(json.dumps({"app": name, "lists": body["lists"], "values": {k: v for k, v in body["values"].items() if not k.startswith(data.CACHED)}}, ensure_ascii=False, indent=2),
                        media_type="application/json", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_quoted(name)}.json"})

    @router.post(base + "/data/back")
    async def data_back(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: {"seq": data.put_back(app_id, data.at(app_id, float(b["at"])), who="person")} if b.get("at") else (_ for _ in ()).throw(ValueError("`at` es un instante en segundos")))

    @router.get(base + "/things")
    async def things(app_id: str, request: Request):
        require_admin(request)
        return await run(lambda: {"things": house.things(dict(request.query_params))})

    @router.get(base + "/thing")
    async def thing(app_id: str, request: Request, uri: str = "", as_: str = ""):
        require_admin(request)
        return await run(house.content, uri, request.query_params.get("as") or as_)

    @router.get(base + "/preview")
    async def preview(app_id: str, request: Request, uri: str = ""):
        require_admin(request)
        return await run(house.preview, uri)

    @router.get(base + "/open")
    async def open_(app_id: str, request: Request, uri: str = "", phone: bool = False):
        require_admin(request)
        return await run(house.where, uri, phone)

    @router.post(base + "/call")
    async def call(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: {"result": house.call(str(b.get("app") or ""), str(b.get("tool") or ""), b.get("args") or {}, who=store.meta(app_id)["name"])})

    @router.post(base + "/send")
    async def send(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(house.send, {"title": host._meta(app_id).get("name"), **b})  # noqa: SLF001

    @router.post(base + "/ask")
    async def ask(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        model_line.person_asks(request, "miniapps")
        try:
            return {"ok": True, **await maker.answer(str(b.get("prompt") or ""), shape=b.get("json"), owner=effective_user(request) or "", app=host._meta(app_id).get("name") or "")}  # noqa: SLF001
        except (panels.PanelError, maker.MakerError) as exc:
            return _fail(exc)

    @router.post(base + "/notify")
    async def notify(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: reminders.tell(app_id, str(b.get("text") or ""), detail=str(b.get("detail") or ""), owner=effective_user(request) or ""))

    @router.post(base + "/remind")
    async def remind(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: reminders.set_(app_id, str(b.get("key") or ""), at=b.get("at"), minutes=b.get("minutes"), seconds=b.get("seconds"), text=str(b.get("text") or ""), off=bool(b.get("off")),
                                                owner=effective_user(request) or ""))

    @router.post(base + "/summary")
    async def summary(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: store.summary(app_id, b.get("summary")) or {"saved": True})

    @router.post(base + "/files")
    async def files(app_id: str, request: Request):
        require_admin(request)
        b = await _json(request)
        return await run(lambda: {"file": store.add_file(app_id, str(b.get("data") or ""))})

    @router.get(base + "/files/{name}")
    async def file_get(app_id: str, name: str, request: Request):
        require_admin(request)
        try:
            f = store.files_dir(app_id) / name
        except panels.PanelError as exc:
            return _fail(exc)
        if not store.FILES.fullmatch(f'"{name}"') or not f.is_file():
            return JSONResponse(status_code=404, content={"error": "not found"})
        return FileResponse(str(f), headers=IMMUTABLE)
    return router


def _quoted(name: str) -> str:
    from urllib.parse import quote
    return quote(str(name or "app"), safe="")


def _origin(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{proto.split(',')[0].strip()}://{request.headers.get('x-forwarded-host') or request.headers.get('host') or request.url.netloc}"
