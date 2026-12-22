"""Spheres of the family hub, proxied for the browser.

`GET /api/hoard/spheres` and `POST /api/hoard/spheres/active {id}` forward to
the Hoard Hub through `src/hoard_hub.py`, so Studio never calls the hub
cross-origin. A hub that is down or refuses answers 200 with
``{"ok": false, "error": ...}``: the header chip hides itself on that, and
nothing else in Faustus depends on the hub being there.
"""
from __future__ import annotations

import asyncio
from html import escape
import re
from typing import Any, Dict, Literal

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from urllib.parse import urlencode
from pydantic import BaseModel, Field, ConfigDict, StrictInt

from core.middleware import AGORA_DEVELOPMENT_PANEL, require_admin
from routes.agora_routes import browser_hub, hub_request, studio_panel_can_write
from src import family_deliveries, hoard_hub


class ActiveSphere(BaseModel):
    id: str = Field(default="", max_length=64)


class FamilyOpen(BaseModel):
    model_config = ConfigDict(extra='forbid')
    uri: str = Field(min_length=1, max_length=600)
    locator: str = Field('', max_length=200)
    start: bool = False
    mode: Literal['', 'window', 'browser', 'page'] = ''                       # page: only where it is, for a phone


class ConversationLeft(BaseModel):
    model_config = ConfigDict(extra='forbid')
    session: str = Field(min_length=1, max_length=120)
    title: str = Field('', max_length=400)
    start: float = 0
    end: float = 0
    spent_s: float = 0
    did: Dict[str, Any] | None = None
    left: list[str] = Field(default_factory=list, max_length=8)


class ConversationBeside(BaseModel):
    model_config = ConfigDict(extra='forbid')
    session: str = Field(min_length=1, max_length=120)
    only: list[str] = Field(min_length=1, max_length=12)


class FamilyPassage(BaseModel):
    uri: str
    locator: str = ""
    title: str
    excerpt: str
    session_id: str = ""


class ProjectTaskCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(min_length=1, max_length=300)
    body: str = Field('', max_length=200000)
    acceptance: str = Field('', max_length=200000)
    priority: StrictInt = Field(2, ge=0, le=3)
    kind: Literal['feature', 'bug', 'research', 'review', 'chore', 'eval', 'docs', 'task', 'idea'] = 'feature'
    labels: list[str] = Field(default_factory=list, max_length=40)
    owner: str | None = Field(None, max_length=120)
    note: str = Field('', max_length=200000)
    repo: str = Field('', max_length=120)
    request_id: str | None = Field(None, pattern=r'^[a-zA-Z0-9-]{1,64}$')


class ProjectTaskEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_etag: str = Field(min_length=1, max_length=64)
    title: str | None = Field(None, max_length=300)
    body: str | None = Field(None, max_length=200000)
    acceptance: str | None = Field(None, max_length=200000)
    priority: StrictInt | None = Field(None, ge=0, le=3)
    owner: str | None = Field(None, max_length=120)
    note: str = Field('', max_length=200000)
    kind: Literal['feature', 'bug', 'research', 'review', 'chore', 'eval', 'docs', 'task', 'idea'] | None = None
    status: str | None = None
    labels: list[str] | None = Field(None, max_length=40)


# The Hub's own board groups: what is waiting, what is moving, what waits for
# a reviewer, what is finished.
BOARD_COLUMNS = {
    'open': 'open',
    'claimed': 'in_progress', 'in_progress': 'in_progress', 'blocked': 'in_progress', 'changes': 'in_progress',
    'review': 'review',
    'approved': 'done', 'done': 'done',
}
_TASK_FIELDS = ('id', 'title', 'status', 'owner', 'reviewer', 'kind', 'priority', 'repo', 'created', 'updated',
                'claimed_at', 'submitted_at', 'closed_at', 'review_state', 'thread_id', 'created_by')
_CONSOLE_ASSET = re.compile(r"[a-zA-Z0-9_.-]+\.(?:js|css|woff2?)")


def compact_board(board, *, done_limit=40):
    columns = {'open': [], 'in_progress': [], 'review': [], 'done': []}
    dropped = 0
    for task in board.get('tasks') or ():
        column = BOARD_COLUMNS.get(str(task.get('status') or ''))
        if column is None:
            dropped += 1
            continue
        row = {key: task.get(key) for key in _TASK_FIELDS}
        row['body'] = str(task.get('body') or '')[:600]
        activity = task.get('activity') if isinstance(task.get('activity'), dict) else {}
        row['activity'] = activity.get('state')
        columns[column].append(row)
    for name, rows in columns.items():
        if name == 'done':
            rows.sort(key=lambda r: r.get('closed_at') or r.get('updated') or 0, reverse=True)
        else:
            rows.sort(key=lambda r: (r.get('priority') if isinstance(r.get('priority'), int) else 2, -(r.get('updated') or 0)))
    counts = board.get('counts') if isinstance(board.get('counts'), dict) else {}
    # The Hub sends only the recent finished tasks; its counts know them all.
    done_total = max(len(columns['done']), int(counts.get('done') or 0) + int(counts.get('approved') or 0))
    columns['done'] = columns['done'][:done_limit]
    agents = [{k: a.get(k) for k in ('id', 'state', 'doing', 'stale')} for a in board.get('agents') or ()
              if isinstance(a, dict)]
    return {'ok': True, 'space_id': board.get('space_id'), 'columns': columns, 'counts': board.get('counts') or {},
            'done_total': done_total, 'dropped': dropped, 'agents': agents}


def darwin_panel_result(raw):
    """Darwin's `darwin_panel` answer through the hub's family proxy, or why it is not there (never raises)."""
    if not isinstance(raw, dict):
        return {'ok': False, 'error': "Darwin's Hoard did not answer"}
    if not raw.get('ok'):
        return {'ok': False, 'error': str(raw.get('error') or "Darwin's Hoard did not answer")[:300]}
    body = raw.get('result')
    if not isinstance(body, dict) or 'scope' not in body:
        error = body.get('error') if isinstance(body, dict) else None
        return {'ok': False, 'error': str(error or "Unexpected answer from Darwin's Hoard")[:300]}
    return {'ok': True, **body}


def setup_hoard_hub_routes() -> APIRouter:
    router = APIRouter(tags=["hoard-hub"])

    def project_for_tasks(project_id, request):
        require_admin(request)
        from services.projects import get_store
        from src.auth_helpers import effective_user
        project = get_store().get(project_id, effective_user(request))
        if not project:
            raise HTTPException(404, 'Project not found')
        return project

    async def task_call(function, *args):
        from src.project_tasks import TaskError
        try:
            return await asyncio.to_thread(function, *args)
        except TaskError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @router.post('/api/projects/{project_id}/tasks/prepare')
    async def prepare_tasks(project_id: str, request: Request):
        from src.project_tasks import prepare
        return await task_call(prepare, project_for_tasks(project_id, request))

    @router.get('/api/projects/{project_id}/tasks')
    async def project_tasks(project_id: str, request: Request):
        from src.project_tasks import listing
        return await task_call(listing, project_for_tasks(project_id, request))

    @router.post('/api/projects/{project_id}/tasks')
    async def create_task(project_id: str, request: Request, body: ProjectTaskCreate):
        from src.project_tasks import command
        allowed = body.model_dump(exclude={'request_id'})
        if body.request_id:
            allowed['origin_ref'] = f"faustus:{project_id}:request:{body.request_id}"
        return await task_call(command, project_for_tasks(project_id, request), 'task_add', allowed)

    @router.get('/api/projects/{project_id}/tasks/{task_id}')
    async def project_task(project_id: str, task_id: int, request: Request):
        from src.project_tasks import command
        return await task_call(command, project_for_tasks(project_id, request), 'task', {'task_id': task_id})

    @router.patch('/api/projects/{project_id}/tasks/{task_id}')
    async def edit_task(project_id: str, task_id: int, request: Request, body: ProjectTaskEdit):
        from src.project_tasks import command
        allowed = body.model_dump(exclude_unset=True)
        return await task_call(command, project_for_tasks(project_id, request), 'task_edit', {**allowed, 'task_id': task_id})

    @router.get('/api/hoard/coordination')
    def coordination_status():
        from src.shared_coordination import status
        return status()

    @router.get('/api/hoard/agora/spaces')
    async def coordination_spaces():
        from src.shared_coordination import call
        return await asyncio.to_thread(call, 'hub_agora_spaces')

    @router.get('/api/hoard/agora/rooms')
    async def coordination_rooms(request: Request, space_id: str = 'ecosystem'):
        from src.shared_coordination import call
        from routes.council_routes import _require_owner
        from routes.group_routes import group_owner
        return await asyncio.to_thread(call, 'hub_coordination_rooms', {'space_id': space_id,
            'owner': _require_owner(request), 'group_owner': group_owner(request) or ''})

    @router.get('/api/hoard/agora/board')
    async def coordination_board(space_id: str = 'ecosystem', done_limit: int = 40):
        """The Agora task board of one space, trimmed to what a kanban draws."""
        from src.shared_coordination import call
        result = await asyncio.to_thread(call, 'hub_agora_board', {'space_id': space_id})
        if not isinstance(result, dict) or not result.get('ok'):
            return {'ok': False, 'error': (result or {}).get('error') if isinstance(result, dict) else 'Agora unavailable'}
        return compact_board(result, done_limit=max(0, min(done_limit, 200)))

    @router.post('/api/hoard/agora/spaces')
    async def create_coordination_space(request: Request):
        require_admin(request)
        from src.shared_coordination import call
        body = await request.json()
        args = {'agent': 'faustus', 'title': body.get('title', '')}
        # A project's own agora: bound to the project and its main folder.
        for key in ('project_id', 'workspace', 'description'):
            if body.get(key):
                args[key] = str(body[key])
        return await asyncio.to_thread(call, 'hub_agora_space_create', args)

    @router.get('/api/hoard/darwin/panel')
    async def darwin_panel(request: Request, space: str = '', project: str = '', limit: int = 6):
        """What Darwin's Hoard knows about the Hoard a project is about (Research and ecosystem: the whole family),
        through the hub's family proxy, so Studio never calls the app cross-origin."""
        require_admin(request)
        from src.family_services import configure as configure_family
        from src.hoard_link import family
        configure_family()
        args = {'space': space[:60], 'project': project[:200], 'limit': max(1, min(limit, 20))}
        raw = await asyncio.to_thread(family.call, 'darwin', 'darwin_panel', args, timeout=40)
        return darwin_panel_result(raw)

    @router.get('/api/hoard/agora/open')
    def open_coordination_board(space_id: str = 'ecosystem', embedded: bool = False, live: bool = False, decision: str = ''):
        where = hoard_hub.hub_location()
        if decision:
            if not re.fullmatch(r'(?:gate|draft)-[0-9]+', decision):
                raise HTTPException(status_code=400, detail='Invalid decision link')
            return RedirectResponse(where['url'].rstrip('/') + '/?' + urlencode({'space_id': space_id, 'decision': decision}) + '#hub/orders')
        args = {'space_id': space_id, **({'embedded': '1'} if embedded else {}), **({'view': 'live'} if live else {})}
        return RedirectResponse(where['url'].rstrip('/') + '/agora/?' + urlencode(args))

    @router.get(AGORA_DEVELOPMENT_PANEL)
    def development_panel(request: Request, lang: Literal['es', 'en'] = 'en'):
        require_admin(request)
        status, content, content_type = hub_request("GET", "/agora/", raw=True, timeout=5.0)
        headers = {"Cache-Control": "no-store"}
        if status != 200 or not content_type.startswith("text/html"):
            title, retry = (
                ('No se puede abrir Desarrollo. Inténtalo de nuevo.', 'Volver a intentar') if lang == 'es'
                else ('Development is unavailable. Try again.', 'Try again')
            )
            return HTMLResponse(
                f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                '<style>html{color-scheme:light dark}body{font:1rem system-ui;padding:1rem}</style>'
                f'<title>{title}</title></head><body><main><p role="alert">{title}</p>'
                f'<p><a href="">{retry}</a></p></main></body></html>',
                status_code=503, headers=headers)
        # The Hub rewrites the built console's relative assets to its /agora/
        # mount. Keep assets and the person's relay on the Studio origin.
        html = content.decode("utf-8").replace('="/agora/', '="' + AGORA_DEVELOPMENT_PANEL)
        html = html.replace('<script src="/ui/browser-session.js"></script>', '')
        writable = 'yes' if studio_panel_can_write(request) else 'no'
        order_base = escape(browser_hub(request) or '')
        html = html.replace('<html ', f'<html data-studio-write="{writable}" data-studio-order-base="{order_base}" ', 1)
        return HTMLResponse(html, headers=headers)

    @router.get(AGORA_DEVELOPMENT_PANEL + 'assets/{name}')
    def development_asset(name: str, request: Request):
        require_admin(request)
        if not _CONSOLE_ASSET.fullmatch(name):
            return Response(status_code=404)
        status, content, content_type = hub_request("GET", "/agora/assets/" + name, raw=True, timeout=10.0)
        if status != 200 or not content:
            return Response(status_code=404)
        return Response(content, media_type=content_type.split(';', 1)[0],
                        headers={"Cache-Control": "private, max-age=86400"})

    # Changes the family's apps propose and nobody has decided yet: the Hub gathers them (its /api/proposals)
    # and the panel beside the chat keeps or discards them from here, on the same origin.
    def _proposal_path(app: str, proposal_id: str, action: str = "") -> str:
        for part in (app, proposal_id):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,80}", part or ""):
                raise HTTPException(400, "Unknown proposal")
        return f"/api/proposals/{app}/{proposal_id}" + (f"/{action}" if action else "")

    def _relay(method: str, path: str, body: Optional[dict] = None, *, timeout: float = 20.0) -> Any:
        status, data, _where = hoard_hub._call(method, path, body, timeout=timeout)
        if status is None:
            raise HTTPException(503, "The Hub does not answer")
        if status >= 400:
            detail = data.get("error") or data.get("detail") if isinstance(data, dict) else None
            raise HTTPException(status, str(detail or "The Hub could not do it"))
        return data if isinstance(data, dict) else {}

    @router.get("/api/hoard/proposals")
    async def list_proposals(request: Request, limit: int = 50) -> Dict[str, Any]:
        require_admin(request)
        data = await asyncio.to_thread(_relay, "GET", f"/api/proposals?limit={max(1, min(limit, 200))}", timeout=6.0)
        return {"proposals": data.get("proposals") or [], "counts": data.get("counts") or {}}

    @router.get("/api/hoard/proposals/{app}/{proposal_id}")
    async def read_proposal(app: str, proposal_id: str, request: Request) -> Dict[str, Any]:
        require_admin(request)
        return await asyncio.to_thread(_relay, "GET", _proposal_path(app, proposal_id))

    @router.post("/api/hoard/proposals/{app}/{proposal_id}/{action}")
    async def settle_proposal(app: str, proposal_id: str, action: str, request: Request) -> Dict[str, Any]:
        """``decide`` with {keep?, discard?} (ids or "all"), or ``undo``. A stopped app is started by the Hub, so this waits."""
        require_admin(request)
        if action not in ("decide", "undo"):
            raise HTTPException(404, "Unknown action")
        try:
            body = await request.json()
        except ValueError:
            body = {}
        return await asyncio.to_thread(_relay, "POST", _proposal_path(app, proposal_id, action), body if isinstance(body, dict) else {}, timeout=90.0)

    @router.get("/api/hoard/spheres")
    async def get_spheres() -> Dict[str, Any]:
        return await asyncio.to_thread(hoard_hub.get_spheres)

    @router.get("/api/hoard/fleet")
    async def get_fleet(request: Request) -> Dict[str, Any]:
        # Fleet labels span the machine, including other users' scheduled tasks.
        require_admin(request)
        return await asyncio.to_thread(hoard_hub.get_fleet)

    @router.get("/api/family/fleet")
    def publish_fleet(request: Request):
        # The already configured Hub credential authenticates the family observer;
        # ordinary authenticated administrators can read the same published metadata.
        # AuthMiddleware lets exactly this GET through when it carries the Hub's token; the handler checks it
        # again, so a request that reaches here without it still needs an administrator session.
        if not hoard_hub.hub_bearer_matches(request.headers.get("Authorization", "")):
            require_admin(request)
        from core.database import SessionLocal
        from src.fleet_status import build
        with SessionLocal() as db:
            return build(db)

    # The family memory's citations (src/family_memory.py). Studio never calls the Hub: it asks here where a
    # hoard:// item lives (GET, opens nothing) and asks here to open it in its app's usual window (POST; a stopped
    # app starts only with start=true, so Studio asks first). The memory and the windows are the machine owner's.
    @router.get("/api/family/open")
    async def family_open_resolve(request: Request, uri: str = "", locator: str = ""):
        require_admin(request)
        from src import family_memory
        status, body = await asyncio.to_thread(family_memory.resolve, uri, locator or None)
        return JSONResponse(status_code=status, content=body)

    # A link's label: «app · title» instead of the bare URI. Studio asks it lazily while the link is on screen, so the
    # answer is short-deadlined and cached (src/family_memory.py describe); it opens nothing.
    @router.get("/api/family/open/describe")
    async def family_open_describe(request: Request, uri: str = ""):
        require_admin(request)
        from src import family_memory
        status, body = await asyncio.to_thread(family_memory.describe, uri)
        return JSONResponse(status_code=status, content=body, headers={"Cache-Control": "private, max-age=60"})

    @router.post("/api/family/open")
    async def family_open(body: FamilyOpen, request: Request):
        require_admin(request)
        from src import family_memory
        status, answer = await asyncio.to_thread(family_memory.open_item, body.uri, body.locator or None,
                                                 start=body.start, mode=body.mode or None)
        return JSONResponse(status_code=status, content=answer)

    # Where a conversation was left (src/family_places.py): Studio tells it on leaving and asks it on opening it again.
    @router.get("/api/family/places")
    async def conversation_place(request: Request, session: str):
        require_admin(request)
        from src import family_places
        return await asyncio.to_thread(family_places.where, session[:120])

    @router.post("/api/family/places")
    async def conversation_left(body: ConversationLeft, request: Request):
        require_admin(request)
        from src import family_places
        return await asyncio.to_thread(family_places.left, body.session, body.model_dump(exclude={"session"}))

    @router.post("/api/family/places/open")
    async def conversation_beside(body: ConversationBeside, request: Request):
        require_admin(request)
        from src import family_places
        return await asyncio.to_thread(family_places.reopen, body.session, body.only)

    @router.get("/api/family/library/search")
    async def library_search(request: Request, q: str):
        require_admin(request)
        from src.family_library import search
        return await asyncio.to_thread(search, q)

    @router.get("/api/family/library/related")
    async def library_related(request: Request, uri: str):
        require_admin(request)
        from src.family_library import related
        return await asyncio.to_thread(related, uri)

    @router.post("/api/family/library/passages")
    async def library_save_passage(request: Request, body: FamilyPassage):
        require_admin(request)
        from src.auth_helpers import effective_user
        from src.family_library import save_passage
        ctx = {"session_id": body.session_id, "owner": effective_user(request)}
        return await asyncio.to_thread(save_passage, body.uri, body.locator, body.title, body.excerpt, ctx)

    @router.get("/api/agent/tools")
    def family_delivery_tools(request: Request):
        require_admin(request)
        return {"tools": family_deliveries.tool_specs()}

    @router.post("/api/agent/call")
    async def family_delivery_call(request: Request, body: dict):
        require_admin(request)
        name = body.get("tool") or body.get("name")
        try:
            result = await asyncio.to_thread(family_deliveries.call, name, body.get("arguments") or {})
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "result": result}

    @router.get("/api/family/library/deliveries")
    def family_incoming(request: Request, request_id: str | None = None):
        require_admin(request)
        return {"deliveries": family_deliveries.recent(request_id)}

    @router.post("/api/family/library/deliveries/resume")
    def family_resume(request: Request, request_id: str):
        require_admin(request)
        return family_deliveries.resume(request_id)

    @router.get("/api/family/memory/status")
    async def family_memory_status(request: Request, refresh: bool = False):
        require_admin(request)
        from src import family_memory
        return await asyncio.to_thread(family_memory.status, refresh)

    @router.post("/api/hoard/spheres/active")
    async def set_active_sphere(body: ActiveSphere, request: Request):
        # The sphere is machine-wide state shared by every app in the family,
        # so switching it is an admin act, like the other routes that act on
        # a plugin app.
        require_admin(request)
        result = await asyncio.to_thread(hoard_hub.set_active, body.id)
        if result.get("status") == 400:
            return JSONResponse(status_code=400, content={"ok": False, "error": result.get("error", "bad request")})
        if result.get("status") == 404:
            return JSONResponse(status_code=404, content={"ok": False, "error": result.get("error", "unknown sphere")})
        result.pop("status", None)
        return result

    return router
