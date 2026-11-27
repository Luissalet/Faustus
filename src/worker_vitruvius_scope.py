"""Ownership and receipt checks for a production worker's Vitruvius project."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from threading import Lock
from urllib.parse import unquote, urlsplit

PROJECT_STATE_DIR = ".worker-apps"
PROJECT_NAME_PREFIX = "Encargo del aprendiz · "
_PROJECT_ID = re.compile(r"[0-9a-f]{16}")
_EDITABLE_ASSETS = {".css", ".js", ".mjs", ".ts", ".json", ".svg", ".txt"}
_UPDATE_ASSETS = {".css", ".js", ".svg"}
_WINDOWS_DEVICE = re.compile(r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]", re.IGNORECASE)
_UPDATE_FILE_BYTES = 256 * 1024
_UPDATE_TOTAL_BYTES = 1024 * 1024
_CURSOR_TOOLS = {"app_project_edit_source", "app_project_canvas_edit",
                 "app_project_canvas_view", "app_project_canvas_act"}
_TARGET_FIELDS = {"ref", "text", "label"}
_CANVAS_ARGUMENTS = {
    "click": _TARGET_FIELDS,
    "fill": _TARGET_FIELDS | {"value", "submit"},
    "select": _TARGET_FIELDS | {"option"},
    "navigate": {"to"},
    "scroll": _TARGET_FIELDS | {"by"},
    "highlight": _TARGET_FIELDS | {"note"},
    "wait": {"text", "ms"},
}


class WorkerAppDenial(str):
    code: str

    def __new__(cls, message: str, *, code: str = ""):
        denial = super().__new__(cls, message)
        denial.code = code
        return denial


class WorkerAppScopeError(ValueError):
    def __init__(self, code: str, english: str, spanish: str):
        self.denial = WorkerAppDenial(f"[{code}] {english} / {spanish}", code=code)
        super().__init__(self.denial)

    def reply(self) -> dict:
        return {"error": self.denial, "error_code": self.denial.code, "exit_code": 1,
                "blocked": True, "policy": "worker_file_scope", "approval_required": False}


def _editable_source(value: str, *, update=False) -> bool:
    path = PurePosixPath(value)
    if (value != path.as_posix() or path.is_absolute() or ".." in path.parts
            or any(ord(char) < 32 or char in '\\:<>"|?*' for char in value)
            or any(part != part.rstrip(" .") or _WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
                   for part in path.parts)):
        return False
    if value == "layout.html" or (not update and value == "project.json"):
        return True
    if len(path.parts) < 2:
        return False
    asset_extensions = _UPDATE_ASSETS if update else _EDITABLE_ASSETS
    return ((path.parts[0] == "pages" and path.suffix == ".html")
            or (path.parts[0] == "assets" and path.suffix in asset_extensions))


def _check_source_files(files, *, update=False):
    if (not isinstance(files, dict)
            or any(not isinstance(name, str) or not _editable_source(name, update=update)
                   or not isinstance(source, str)
                   for name, source in files.items())):
        metadata = "" if update else "project.json, "
        assets = "CSS, JS or SVG assets" if update else "front-end assets"
        assets_es = "recursos CSS, JS o SVG" if update else "recursos de la interfaz"
        raise WorkerAppScopeError(
            "worker_project_source_files",
            f'Use {metadata}layout.html, HTML pages or {assets} in "files".',
            f'Indica en "files" {metadata}layout.html, páginas HTML o {assets_es}.',
        )
    if not update:
        return

    total = 0
    for source in files.values():
        try:
            size = len(source.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise WorkerAppScopeError(
                "worker_project_source_encoding",
                'Use UTF-8 text in "files".',
                'Usa texto UTF-8 en "files".',
            ) from exc
        total += size
        if size > _UPDATE_FILE_BYTES or total > _UPDATE_TOTAL_BYTES:
            raise WorkerAppScopeError(
                "worker_project_source_size",
                'Use at most 256 KiB per file and 1 MiB in total in "files".',
                'Usa como máximo 256 KiB por fichero y 1 MiB en total en "files".',
            )


def _check_preview_path(value, argument="path"):
    if isinstance(value, str) and value.startswith("/") and not value.startswith("//"):
        decoded = unquote(value)
        if (not any(ord(char) < 32 or char == "\\" for char in decoded)
                and not decoded.startswith("//") and ".." not in urlsplit(decoded).path.split("/")):
            return
    raise WorkerAppScopeError(
        "worker_project_preview_path", f'Use a local page of your project in "{argument}".',
        f'Indica en "{argument}" una página local de tu proyecto.',
    )


def _check_canvas_action(action, fields):
    if (not isinstance(action, str) or action not in _CANVAS_ARGUMENTS
            or not isinstance(fields, dict) or fields.keys() - _CANVAS_ARGUMENTS[action]):
        raise WorkerAppScopeError(
            "worker_project_canvas_arguments", 'Use the canvas action and its matching "args".',
            'Indica una acción del lienzo y sus argumentos en "args".',
        )
    if action == "navigate":
        target = fields.get("to")
        if not (isinstance(target, str) and target.startswith("#") and not any(ord(char) < 32 for char in target)):
            _check_preview_path(target, "args.to")


@dataclass
class WorkerVitruvius:
    project_id: str | None = None
    project_revision: str | None = None
    render_ids: set[str] = field(default_factory=set)
    tokens_ids: set[str] = field(default_factory=set)
    _attempted: bool = False
    _create_pending: bool = False
    _state_path: Path | None = None
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def bind(self, data_dir: Path, production):
        space, task, _, agent = production
        key = hashlib.sha256(json.dumps([space, task, agent]).encode()).hexdigest()
        self._state_path = data_dir / PROJECT_STATE_DIR / f"{key}.vitruvius"
        try:
            project = self._state_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return
        except (OSError, UnicodeError):
            project = ""
        self._attempted = True
        if _PROJECT_ID.fullmatch(project):
            self.project_id = project

    @staticmethod
    def _already_dispatched():
        return WorkerAppScopeError(
            "worker_project_already_dispatched",
            "Creation has already been sent for this worker and task. Use its project receipt.",
            "La creación ya se ha enviado para este trabajador y tarea. Usa el recibo de su proyecto.",
        )

    @staticmethod
    def _state_error():
        return WorkerAppScopeError(
            "worker_project_receipt_unavailable",
            "The worker could not store its project receipt.",
            "No se ha podido guardar el recibo del proyecto del trabajador.",
        )

    def _reserve_create(self):
        with self._lock:
            if self._attempted:
                raise self._already_dispatched()
            if self._state_path is not None:
                try:
                    self._state_path.parent.mkdir(parents=True, exist_ok=True)
                    # An empty receipt blocks another dispatch while the outcome is unknown.
                    self._state_path.touch(exist_ok=False)
                except FileExistsError as exc:
                    self._attempted = True
                    raise self._already_dispatched() from exc
                except OSError as exc:
                    raise self._state_error() from exc
            self._attempted = True
            self._create_pending = True

    def observe_create_error(self, reply):
        """Release a reservation only after the native app confirms a rejection."""
        status = reply.get("status")
        # A timeout or client disconnect can leave the result of a write unknown.
        if (reply.get("ok") is not False or reply.get("app") != "vitruvius"
                or reply.get("tool") != "app_project_create"
                or type(status) is not int or not 400 <= status < 500 or status in (408, 499)):
            return
        body = reply.get("result", reply)
        if not isinstance(body, dict):
            return
        code, error = body.get("code"), body.get("error")
        if not (isinstance(code, str) and code.strip() and isinstance(error, str) and error.strip()):
            return
        for data in (reply, body, reply.get("details"), body.get("details")):
            if isinstance(data, dict) and any(
                data.get(key) for key in ("id", "project_id", "outcome_unknown", "submission_unknown")
            ):
                return

        with self._lock:
            if not self._create_pending or self.project_id is not None:
                return
            if self._state_path is not None:
                try:
                    if self._state_path.stat().st_size != 0:
                        return
                    self._state_path.unlink()
                except OSError:
                    # Keep the reservation and let the original app error reach the worker.
                    return
            self._attempted = False
            self._create_pending = False

    def prepare(self, tool, args, agent, *, dispatch=False):
        if tool == "app_project_create":
            name = args["name"]
            if (not isinstance(name, str) or not name.startswith(PROJECT_NAME_PREFIX)
                    or not name[len(PROJECT_NAME_PREFIX):].strip()):
                raise WorkerAppScopeError(
                    "worker_project_name",
                    f'Use "{PROJECT_NAME_PREFIX}" followed by a title in "name".',
                    f'Indica en "name" el prefijo "{PROJECT_NAME_PREFIX}" seguido de un título.',
                )
            if self._attempted:
                raise self._already_dispatched()
            if "files" in args:
                _check_source_files(args["files"])
            if dispatch:
                self._reserve_create()
            return args

        if tool.startswith("app_project_"):
            if not self.project_id or args["id"] != self.project_id:
                raise WorkerAppScopeError(
                    "worker_project_not_owned",
                    'Use the project created by this worker in "id".',
                    'Indica en "id" el proyecto que ha creado este trabajador.',
                )

            if tool == "app_project_update":
                revision = args.get("expected_revision")
                if not isinstance(revision, str) or not revision.strip():
                    raise WorkerAppScopeError(
                        "worker_project_expected_revision",
                        'Give a non-empty project revision in "expected_revision".',
                        'Indica una revisión del proyecto en "expected_revision".',
                    )
                _check_source_files(args["files"], update=True)
            if "vsrc" in args:
                position = args["vsrc"]
                source = position.rsplit(":", 2)[0] if isinstance(position, str) else ""
                if not source.endswith(".html") or not _editable_source(source):
                    raise WorkerAppScopeError(
                        "worker_project_source_position",
                        'Use a source position from a project HTML page in "vsrc".',
                        'Indica en "vsrc" una posición de una página HTML del proyecto.',
                    )
            if "path" in args:
                _check_preview_path(args["path"])
            if tool == "app_project_canvas_act":
                _check_canvas_action(args["action"], args.get("args", {}))
            return {**args, "actor": {"id": agent}} if tool in _CURSOR_TOOLS else args

        if tool in ("design_lint", "design_critique", "page_check"):
            render_id = args["render_id"]
            if not isinstance(render_id, str) or render_id not in self.render_ids:
                raise WorkerAppScopeError(
                    "worker_project_render_not_owned",
                    'Use a capture of your project in "render_id".',
                    'Indica en "render_id" una captura de tu proyecto.',
                )
        if tool == "tokens_get" and (not isinstance(args["id"], str) or not args["id"].strip()):
            raise WorkerAppScopeError(
                "worker_project_tokens_id",
                'Give the exact design system ID in "id".',
                'Indica en "id" el identificador exacto del sistema de diseño.',
            )
        if "tokens_id" in args and (not isinstance(args["tokens_id"], str) or args["tokens_id"] not in self.tokens_ids):
            raise WorkerAppScopeError(
                "worker_project_tokens_not_owned",
                'Use a design system read with "tokens_get" during this run in "tokens_id".',
                'Indica en "tokens_id" un sistema de diseño leído con "tokens_get" durante esta ejecución.',
            )
        return args

    def observe(self, tool, arguments, data):
        identifier = data.get("id")
        if not isinstance(identifier, str) or not identifier:
            return
        if tool == "app_project_create" and _PROJECT_ID.fullmatch(identifier):
            with self._lock:
                if not self._attempted or self.project_id is not None:
                    return
                if self._state_path is not None:
                    next_path = self._state_path.with_suffix(".tmp")
                    try:
                        next_path.write_text(identifier, encoding="ascii")
                        next_path.replace(self._state_path)
                    except OSError as exc:
                        raise self._state_error() from exc
                self.project_id = identifier
                self._create_pending = False
                self._observe_revision(data)
        elif tool in ("app_project_edit_source", "app_project_update", "app_project_undo"):
            if identifier == arguments["id"] == self.project_id:
                with self._lock:
                    self._observe_revision(data)
        elif tool == "app_project_render" and arguments["id"] == self.project_id:
            receipt = data.get("app_project")
            requested = arguments.get("revision")
            if (isinstance(receipt, dict) and receipt.get("id") == self.project_id
                    and (not requested or receipt.get("revision") == requested)):
                self.render_ids.add(identifier)
        elif tool == "tokens_get" and arguments["id"] == identifier:
            self.tokens_ids.add(identifier)

    def _observe_revision(self, data):
        revision = data.get("revision")
        if isinstance(revision, str) and revision.strip():
            self.project_revision = revision
