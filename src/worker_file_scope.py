"""Process-owned file permissions for dedicated Agora workers."""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from difflib import get_close_matches
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.worker_app_scope import WorkerApps, check_argument_keys
from src.worker_vitruvius_scope import PROJECT_STATE_DIR, WorkerAppScopeError

_NATIVE_TOOLS = frozenset({
    "read_file", "write_file", "edit_file", "apply_patch", "ls", "glob", "grep",
    "get_workspace", "inspect_media", "inspect_deliverable", "inspect_image", "inspect_text",
    "read_artifact", "artifact_search", "todowrite", "lookup_tools", "plan_status", "plan_done",
})

_READ_TOOLS = frozenset({
    "read_file", "ls", "glob", "grep", "inspect_text", "inspect_image", "inspect_media",
    "inspect_deliverable", "read_artifact", "artifact_search",
    # Inspection and queries through the scoped app connector.
    "data_ingest", "data_query", "wh_document_open", "wh_document_text",
    "app_project_get", "app_project_selection", "app_project_canvas_view",
    "app_project_comments", "app_project_render", "page_check", "tokens_get",
    "design_lint", "design_critique",
})
DEFAULT_READ_BUDGET = 15
READ_NOTICE = "worker_reads_since_write"

_CODE_TOOLS = frozenset({"bash", "python"})

# The connector stays available for production and coordination. Generic
# application forwarding is available only through the launch grants below.
# Worker launch and configuration can reach the host independently of file scope.
_HUB_PREFIX = "mcp__agora__hub_"
_CALL_APP = _HUB_PREFIX + "call_app"
_PIECE_ADD = _HUB_PREFIX + "agora_piece_add"
_VALIDATE = _HUB_PREFIX + "piece_validate"
_RECORD = _HUB_PREFIX + "piece_validate_record"
_POST = _HUB_PREFIX + "agora_post"
# Hub validation profiles that read one file with value-based requirements and
# reach no resource outside it. Video (ffmpeg detects the format by content, so a
# playlist can name URLs or host paths), web (a page can open connections the
# request filter does not see) and game-mesh (a GLB can name buffers and images
# by relative path, outside the worker's folders) are left out: they keep the card.
_OUTPUT_CHECKS = {
    "image": {"size_px", "min_size_px", "alpha", "neutral_background", "neutral_ratio", "sheet", "views", "view_boxes"},
    "spreadsheet": {"sheet", "row_count", "columns", "sha256"},
    "document": {"resolve_remote"},
    "slides": {"size_emu", "slide_count", "resolve_remote"},
    "narrative": {"min_words", "max_words", "page_count", "continuity_declarations"},
    "print-mesh": {"min_wall_mm", "build_volume_mm"},
}
# Suffixes a worker may validate by path before the piece is registered.
_OUTPUT_SUFFIXES = {
    "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"},
    "spreadsheet": {".xlsx"},
    "document": {".docx", ".pdf", ".md", ".txt"},
    "slides": {".pptx"},
    "narrative": {".pdf"},
    "print-mesh": {".3mf", ".stl"},
}
_TASK_WRITES = {
    _HUB_PREFIX + "agora_task_claim": {"locks"},
    _HUB_PREFIX + "agora_task_update": {"status", "note"},
    _HUB_PREFIX + "agora_task_submit": {"summary", "reviewer"},
}
# Family discovery reads the Hub's catalogue, search index and daily overview.
# open_uri resolves an address; opening a window is a separate Hub operation.
_FAMILY_READS = {"open_uri", "search", "today_home"}
_HUB_TOOLS = frozenset(_FAMILY_READS | {
    "agora_board", "agora_inbox", "agora_task", "agora_tasks", "agora_task_claim",
    "agora_task_update", "agora_task_submit", "agora_task_review", "agora_task_done",
    "agora_checkpoint", "agora_checkpoints", "agora_heartbeat", "agora_lock", "agora_unlock",
    "agora_job", "agora_order", "agora_orders", "agora_piece_add", "agora_piece_check",
    "agora_piece_defect", "agora_defect_close", "agora_gate_open",
    "agora_thread", "agora_thread_recent", "agora_post", "agora_channel_read",
    "agora_channel_post", "agora_file_add", "agora_ranks", "agora_pending_decisions",
    "piece_validate", "piece_validate_record", "piece_gate_checked", "eyes_look",
    "list_apps", "app_tools",
})
_HUB_READS = frozenset(_FAMILY_READS | {
    "agora_board", "agora_inbox", "agora_task", "agora_tasks", "agora_checkpoints",
    "agora_job", "agora_order", "agora_orders", "agora_thread", "agora_thread_recent",
    "agora_channel_read", "agora_ranks", "agora_pending_decisions",
    "list_apps", "app_tools", "eyes_look",
})

_EYES_FILE_KINDS = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
    ".bmp": "image", ".gif": "image", ".tif": "image", ".tiff": "image",
    ".pdf": "document", ".glb": "mesh", ".blend": "mesh",
}

APPROVAL_MODE = "auto"

_SECRET_DIRECTORIES = frozenset({"credentials", ".credentials", "secrets", ".secrets", PROJECT_STATE_DIR})
_SECRET_FILE = re.compile(r"(?:^|[._-])(?:credentials?|secrets?|tokens?)(?:[._-]|$)")
_SECRET_SUFFIXES = frozenset({"", ".json", ".txt", ".db", ".sqlite", ".sqlite3", ".yaml", ".yml",
                              ".toml", ".ini", ".cfg", ".conf", ".dat"})


def _check_requirements(profile: str, requirements: Any) -> None:
    if not isinstance(requirements, dict):
        raise ValueError('Use an object in "requirements". / Usa un objeto en "requirements".')
    check_argument_keys(requirements, set(), _OUTPUT_CHECKS[profile])
    if requirements.get("resolve_remote", False) is not False:
        raise ValueError('"resolve_remote" must be false: the Hub does not fetch remote links for a confined worker. '
                         '/ "resolve_remote" debe ser false: el Hub no consulta enlaces remotos por un trabajador confinado.')


def _contains(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _local_path(value: str) -> Path:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError("Use a local path. / Usa una ruta local.")
    path = Path(value.strip())
    # Reject network/device namespaces, drive-relative paths and alternate streams.
    if os.name == "nt" and (path.drive.startswith("\\") or
                            (path.anchor and not path.is_absolute()) or
                            any(":" in part for part in path.parts[bool(path.anchor):])):
        raise ValueError("Use a local path. / Usa una ruta local.")
    return path


@lru_cache(maxsize=1)
def _configured_secrets(raw: str, hub_token: str) -> frozenset[Path]:
    paths = [*json.loads(raw), hub_token]
    return frozenset(Path(os.path.abspath(path)) for path in paths if path)


def _protected(path: Path) -> bool:
    from src.sensitive_paths import FAUSTUS_SECRET_DIRS, FAUSTUS_SECRET_FILES, _is_env_file, _is_key_file
    from src.tool_execution import _is_sensitive_path

    parts = [part.rstrip(" .").casefold() for part in path.parts]
    configured = _configured_secrets(os.environ.get("FAUSTUS_AGORA_PROTECTED_PATHS", "[]"),
                                      os.environ.get("HOARD_HUB_TOKEN_FILE", ""))
    return (path in configured or _is_sensitive_path(str(path))
            or any(part in _SECRET_DIRECTORIES or part in FAUSTUS_SECRET_DIRS for part in parts)
            or any(part in FAUSTUS_SECRET_FILES or _is_env_file(part) or _is_key_file(part)
                   for part in parts[bool(path.anchor):])
            or (Path(parts[-1]).suffix in _SECRET_SUFFIXES and bool(_SECRET_FILE.search(parts[-1]))))


def _checked_path(path: Path) -> Path:
    from src.tool_execution import _is_sensitive_path

    if _protected(path):
        raise ValueError("Sensitive path. / Ruta protegida.")
    # Inspect existing components before opening the path. Refuse a link even
    # if its target is in another declared root with different access.
    for component in (*reversed(path.parents), path):
        try:
            info = component.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise ValueError("Path could not be verified. / No se pudo comprobar la ruta.") from exc
        if (stat.S_ISLNK(info.st_mode) or
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
                _is_sensitive_path(str(component)) or
                (not stat.S_ISDIR(info.st_mode) and
                 (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1))):
            raise ValueError("Protected path, link or special file. / Ruta protegida, enlace o archivo especial.")
    if Path(os.path.realpath(path)) != path:
        raise ValueError("Use the declared path. / Usa la ruta declarada.")
    return path


def _root(value: str) -> Path:
    path = _local_path(value)
    if not path.is_absolute():
        raise ValueError("The launch scope requires absolute paths.")
    return _checked_path(Path(os.path.abspath(path)))


@dataclass
class _ReadStreak:
    count: int = 0


@dataclass(frozen=True)
class WorkerFileScope:
    workspace: Path
    read_paths: tuple[Path, ...]
    write_paths: tuple[Path, ...]
    read_files: tuple[Path, ...]
    production: tuple[str, int, int | None, str] | None = None
    apps: WorkerApps | None = None
    task_thread: int | None = None
    read_budget: int = DEFAULT_READ_BUDGET
    _read_streak: _ReadStreak = field(default_factory=_ReadStreak, init=False, compare=False, repr=False)

    @classmethod
    def from_launch(cls, fields: dict[str, Any]) -> WorkerFileScope:
        keys = {"workspace", "read_paths", "write_paths", "read_files"}
        optional = {"production", "apps", "read_budget", "vitruvius_receipt_agent"}
        if not isinstance(fields, dict) or not keys <= fields.keys() <= keys | optional:
            raise ValueError("Invalid Agora worker file scope.")
        read_budget = fields.get("read_budget", DEFAULT_READ_BUDGET)
        if type(read_budget) is not int or read_budget < 0:
            raise ValueError("read_budget must be a non-negative integer. "
                             "/ read_budget debe ser un número entero igual o mayor que cero.")
        root_groups = [fields[key] for key in ("read_paths", "write_paths", "read_files")]
        if any(not isinstance(group, list) for group in root_groups):
            raise ValueError("Invalid Agora worker file roots.")
        workspace = _root(fields["workspace"])
        production = fields.get("production")
        task = None
        if production is not None:
            if not isinstance(production, dict) or set(production) != {"space_id", "task_id", "order_id", "agent"}:
                raise ValueError("Invalid Agora worker production task.")
            space, task_id, order, agent = (production[key] for key in ("space_id", "task_id", "order_id", "agent"))
            if (not all(isinstance(key, str) and key for key in (space, agent))
                    or type(task_id) is not int or task_id < 1
                    or (order is not None and (type(order) is not int or order < 1))):
                raise ValueError("Invalid Agora worker production task.")
            task = (space, task_id, order, agent)
        apps = WorkerApps.from_launch(fields.get("apps", {}), workspace)
        if apps and task is None:
            raise ValueError("Studio app tools require a production task. / Las herramientas de aplicaciones requieren una tarea de producción.")
        # The launching Hub resolves the thread from this task in this space.
        thread = os.environ.get("FAUSTUS_AGORA_WORKER_TASK_THREAD", "")
        task_thread = (int(thread) or None) if task and 0 < len(thread) <= 19 and thread.isdecimal() else None
        return cls(workspace, *(tuple(map(_root, group)) for group in root_groups),
                   task, apps, task_thread, read_budget)

    def note_output_write(self, path: str) -> bool:
        if not self.read_budget:
            return False
        target = Path(path)
        if any(_contains(target, root) for root in self.write_paths):
            self._read_streak.count = 0
            return True
        return False

    def note_read(self, name: str, result: dict) -> None:
        if not self.read_budget:
            return
        if name == "inspect_image":
            if result.get("removed"):
                return
            if any(self.note_output_write(crop["path"]) for crop in result.get("saved", ())):
                return
        if name not in _READ_TOOLS and name not in {_VALIDATE, _HUB_PREFIX + "eyes_look"}:
            return
        self._read_streak.count += 1
        count = self._read_streak.count
        if count > self.read_budget and (count - 1) % self.read_budget == 0:
            result[READ_NOTICE] = count

    def resolve(self, value: str, *, write: bool = False, list_entries: bool = False) -> str:
        path = Path(os.path.abspath(self.workspace / _local_path(value)))
        # What a worker may write it may also read back (its own output folders); nothing else widens.
        roots = (self.workspace, *self.write_paths, *(() if write else self.read_paths))
        if not any(_contains(path, root) for root in roots) and (write or path not in self.read_files):
            operation = "writing" if write else "reading"
            spanish = "escritura" if write else "lectura"
            raise ValueError(f"Path is outside this worker's declared roots for {operation}. "
                             f"/ Ruta fuera del ámbito de {spanish} del encargo.")
        return str(_checked_path(path))

    def readable(self, path: str, *, list_entries: bool = False) -> bool:
        try:
            self.resolve(path, list_entries=list_entries)
        except ValueError:
            return False
        return True

    def with_launch_space(self, fields: dict) -> dict:
        return {"space_id": self.production[0], **fields} if self.production else fields

    def matches_task(self, fields: dict) -> bool:
        return (self.production is not None and type(fields.get("task_id")) is int
                and (fields.get("space_id"), fields["task_id"], fields.get("agent"))
                == (self.production[0], self.production[1], self.production[3]))

    def recorded_output(self, fields: dict) -> str | None:
        if self.production is None or self.production[2] is None:
            return None
        fields = self.with_launch_space(fields)
        identity = {"agent": self.production[3], **fields}
        if not self.matches_task(identity):
            return None
        profile = fields.get("profile")
        if not isinstance(profile, str) or profile not in _OUTPUT_CHECKS:
            return None
        check_argument_keys(fields, {"space_id", "task_id", "piece_id", "profile"},
                            {"agent", "output_path", "path", "requirements", "language"})
        _check_requirements(profile, fields.get("requirements", {}))
        if type(fields["piece_id"]) is not int or fields["piece_id"] < 1:
            raise ValueError('Use the registered "piece_id". / Usa el "piece_id" de la pieza registrada.')
        if "output_path" not in fields and "path" not in fields:
            check_argument_keys({}, {"output_path"})
        output = self.output_file(fields.get("output_path", fields.get("path")))
        if "path" in fields and "output_path" in fields and Path(self.output_file(fields["path"])) != Path(output):
            raise ValueError('"path" and "output_path" must identify the same output. '
                             '/ "path" y "output_path" deben indicar la misma salida.')
        return output

    def output_file(self, value: str) -> str:
        path = _local_path(value)
        if path.is_absolute() and value == value.strip():
            resolved = self.resolve(value, write=True)
            if Path(resolved).is_file():
                return resolved
        raise ValueError("Use the absolute declared output file. / Usa la ruta absoluta de la salida declarada.")

    def direct_output_check(self, fields: dict) -> bool:
        """Allow local checks of any profile to read the worker's declared output file."""
        profile, value = fields.get("profile"), fields.get("path")
        if (self.production is None or self.production[2] is None or profile not in _OUTPUT_CHECKS
                or not isinstance(value, str) or fields.get("piece_id") is not None):
            return False
        if Path(value).suffix.lower() not in _OUTPUT_SUFFIXES[profile]:
            return False
        try:
            self.output_file(value)
        except ValueError:
            return False
        _check_requirements(profile, fields.get("requirements", {}))
        return True

    def registered_check_path(self, fields: dict) -> str | None:
        if self.production is None or self.production[2] is None:
            return None
        identity = {"task_id": self.production[1], "agent": self.production[3], **fields}
        profile, piece_id, value = fields.get("profile"), fields.get("piece_id"), fields.get("path")
        if (not self.matches_task(identity) or not isinstance(profile, str) or profile not in _OUTPUT_CHECKS
                or type(piece_id) is not int or piece_id < 1 or not isinstance(value, str)):
            return None
        try:
            check_argument_keys(fields, {"space_id", "piece_id", "profile", "path"}, {"requirements", "task_id"})
            path = _local_path(value)
            if not path.is_absolute() or value != value.strip() or path.suffix.lower() not in _OUTPUT_SUFFIXES[profile]:
                return None
            path = Path(self.resolve(value))
            _check_requirements(profile, fields.get("requirements", {}))
            return str(path) if path.is_file() else None
        except ValueError:
            return None

    def permits_task_write(self, name: str, fields: dict) -> bool:
        if name == _RECORD:
            try:
                return self.recorded_output(fields) is not None
            except ValueError:
                return False
        if name in {_PIECE_ADD, _POST}:
            fields = self.with_launch_space(fields)
        if name == _POST:
            return (self.production is not None and self.task_thread is not None
                    and type(fields.get("thread_id")) is int and fields["thread_id"] == self.task_thread
                    and (fields.get("space_id"), fields.get("agent")) == (self.production[0], self.production[3])
                    and fields.get("kind", "comment") == "comment" and isinstance(fields.get("body"), str)
                    and fields.keys() <= {"agent", "space_id", "thread_id", "body", "kind"})
        if not self.matches_task(fields):
            return False
        common = {"space_id", "task_id", "agent"}
        if name in _TASK_WRITES:
            return (not fields.keys() - common - _TASK_WRITES[name]
                    and (name != _HUB_PREFIX + "agora_task_claim" or fields.get("locks", []) == []))
        order_id = self.production[2]
        if order_id is None:
            return False
        if name == _PIECE_ADD:
            if (type(fields.get("order_id")) is not int or fields["order_id"] != order_id
                    or any(key in fields for key in ("url", "app", "object", "place", "by"))
                    or any(key.startswith("_") for key in fields)):
                return False
            try:
                path = _local_path(fields.get("path"))
                return path.is_absolute() and Path(self.resolve(str(path), write=True)).is_file()
            except (TypeError, ValueError):
                return False
        return False


_scope: WorkerFileScope | None = None


def configure(fields: dict[str, Any], *, app_state_dir: Path | None = None) -> None:
    global _scope
    if _scope is not None:
        raise RuntimeError("The worker file scope is already configured.")
    scope = WorkerFileScope.from_launch(fields)
    if app_state_dir is not None and "vitruvius" in scope.apps.tools:
        scope.apps.vitruvius.bind(app_state_dir, scope.production,
                                  receipt_agent=fields.get("vitruvius_receipt_agent", ""))
    _scope = scope


def current() -> WorkerFileScope | None:
    return _scope


def note_output_write(path: str) -> None:
    if _scope is not None:
        _scope.note_output_write(path)


def allows_tool(name: Any) -> bool:
    if _scope is None:
        return True
    if not isinstance(name, str):
        return False
    from src.coordination.tools import NAMES

    return (name in _NATIVE_TOOLS or name in _CODE_TOOLS or name in NAMES
            or (name == _CALL_APP and bool(_scope.apps))
            or (name.startswith(_HUB_PREFIX) and name[len(_HUB_PREFIX):] in _HUB_TOOLS))


_VALIDATION_TOOLS = frozenset(_HUB_PREFIX + tool for tool in (
    "piece_validate", "piece_validate_record", "piece_gate_checked",
))


def connector_arguments(name: str, fields: dict) -> dict:
    if _scope is None:
        return fields
    if name == _CALL_APP:
        return _scope.apps.arguments(_scope, fields, dispatch=True)
    if not name.startswith(_HUB_PREFIX):
        return fields
    own_write = name in {_PIECE_ADD, _POST} and _scope.permits_task_write(name, fields)
    check_path = _scope.registered_check_path(fields) if name == _VALIDATE else None
    fields = {key: value for key, value in fields.items() if not key.startswith("_")}
    if own_write:
        fields = _scope.with_launch_space(fields)
        if name == _PIECE_ADD:
            return {**fields, "_worker_task_id": _scope.production[1]}
        return fields
    if name in _VALIDATION_TOOLS:
        read_files = [str(path) for path in _scope.read_files if _scope.readable(str(path))]
        if check_path is not None:
            fields.pop("path")
            fields["task_id"] = _scope.production[1]
            fields["_worker_piece_path"] = check_path
            read_files.append(check_path)
        if name == _RECORD:
            if output := _scope.recorded_output(fields):
                fields = _scope.with_launch_space(fields)
                fields["_worker_output_path"] = output
                fields["agent"] = _scope.production[3]
                fields.pop("path", None)
            fields.pop("output_path", None)
        return {**fields, "_worker_read_files": read_files,
                "_worker_read_paths": [str(path) for path in _scope.read_paths],
                "_worker_write_paths": [str(path) for path in _scope.write_paths]}
    if name == _HUB_PREFIX + "eyes_look" and Path(fields["path"]).suffix.lower() in {".glb", ".blend"}:
        return {"resources": [], **fields}
    return fields


def permits_unattended_io(name: Any, content: Any = None) -> bool:
    if _scope is None or not isinstance(name, str):
        return False
    if name in _TASK_WRITES or name in {_PIECE_ADD, _RECORD, _CALL_APP, _POST}:
        try:
            fields = json.loads(content) if isinstance(content, str) else content
            if not isinstance(fields, dict) or call_denial(name, fields):
                return False
            return name == _CALL_APP or _scope.permits_task_write(name, fields)
        except (ValueError, TypeError):
            return False
    if name == _VALIDATE:
        try:
            fields = json.loads(content) if isinstance(content, str) else content
            if not isinstance(fields, dict) or call_denial(name, fields):
                return False
            if _scope.registered_check_path(fields) or _scope.direct_output_check(fields):
                return True
            # Keep ordinary image checks on declared read paths available.
            if fields.get("profile") != "image" or fields.get("piece_id") is not None:
                return False
            path = Path(_scope.resolve(fields.get("path")))
            return path.is_file() and _EYES_FILE_KINDS.get(path.suffix.lower()) == "image"
        except (ValueError, TypeError):
            return False
    return name in _NATIVE_TOOLS or (name.startswith(_HUB_PREFIX) and name[len(_HUB_PREFIX):] in _HUB_READS)


TOOL_DENIAL = ("This tool is unavailable in the scoped worker. Use the file tools or the Hub connector. "
               "/ Esta herramienta no está disponible en este encargo. Usa las herramientas de ficheros "
               "o el conector del Hub.")


# Undo is the person's tool: an undo token reverses whatever one write changed, and a worker has no way to
# tell whose write that was. A worker replaces its own piece by registering the next one.
_ORDER_UNDO = _HUB_PREFIX + "agora_order_undo"
UNDO_DENIAL = ("Undo is not available in this task, and nobody is here to approve it. To replace one of your own pieces, register the "
               "new one with hub_agora_piece_add: the same path with changed content is its next revision, or pass supersedes with "
               "the old piece id; no undo is needed. If something else must be undone, say so in your delivery. "
               "/ Deshacer no está disponible en esta tarea y no hay nadie que lo apruebe. Para sustituir una pieza tuya, registra la "
               "nueva con hub_agora_piece_add: la misma ruta con contenido cambiado es su revisión siguiente, o pasa supersedes con "
               "el id de la pieza anterior; no hace falta deshacer. Si hay que deshacer otra cosa, dilo en tu entrega.")
PIECE_ADD_HINT = (" In a scoped task, to replace a piece of your own register the new one: the same path with changed content is its next "
                  "revision, or pass supersedes with the old piece id. Do not undo. / En una tarea acotada, para sustituir una pieza tuya "
                  "registra la nueva: la misma ruta con contenido cambiado es su revisión siguiente, o pasa supersedes con el id de la "
                  "pieza anterior. No deshagas.")


def scoped_description(name: Any, description: str) -> str:
    """What a confined worker reads about a tool: the same text, plus how to replace a piece it made."""
    if _scope is not None and name == _PIECE_ADD and PIECE_ADD_HINT not in (description or ""):
        return (description or "") + PIECE_ADD_HINT
    return description


def needs_person_denial(name: Any, reason: Any = None) -> str | None:
    """The answer a confined worker gets when a call would need a person's approval, or None outside a worker.

    The worker has nobody to click a card, so the call is refused on the spot and the turn goes on."""
    if _scope is None:
        return None
    tool = name if isinstance(name, str) and name else "this tool"
    return (f"This action needs the person, and nobody is here to approve it: '{tool}' was not run. Use a tool declared for this task, "
            "or say in your delivery that this step needs the person. "
            f"/ Esta acción necesita a la persona y aquí no hay nadie que la apruebe: «{tool}» no se ha ejecutado. Usa una herramienta "
            "declarada para esta tarea o di en tu entrega que este paso necesita a la persona.")


def _unavailable_tool(name: Any) -> str:
    if name == _ORDER_UNDO:
        return UNDO_DENIAL
    if not isinstance(name, str) or not name.startswith(_HUB_PREFIX):
        return TOOL_DENIAL
    from src.tool_utils import get_mcp_manager

    manager = get_mcp_manager()
    known = {tool["qualified_name"] for tool in manager.get_all_tools()
             if tool["qualified_name"].startswith(_HUB_PREFIX)} if manager else set()
    if name in known or name == _CALL_APP:
        return TOOL_DENIAL
    candidates = known or {_HUB_PREFIX + tool for tool in _HUB_TOOLS}
    similar = get_close_matches(name[len(_HUB_PREFIX):],
                                [tool[len(_HUB_PREFIX):] for tool in candidates if allows_tool(tool)],
                                n=1, cutoff=0.6)
    short = "hub_" + name[len(_HUB_PREFIX):]
    error = f'Tool "{short}" does not exist in the Hub connector. / La herramienta "{short}" no existe en el conector del Hub.'
    if similar:
        suggested = _HUB_PREFIX + similar[0]
        error += f' Closest available tool "{suggested}". / La herramienta disponible más parecida es "{suggested}".'
    return error


CODE_DENIAL = ("This worker has no execution sandbox limited to its declared files and without network access. "
               "Use inspect_text or inspect_image for measurements, the file tools for outputs and the Hub connector for coordination. "
               "/ Este trabajador no dispone de un entorno aislado sin red y limitado a sus archivos declarados. "
               "Usa inspect_text o inspect_image para medir, las herramientas de ficheros para guardar resultados "
               "y el conector del Hub para coordinarte.")


def _requirement_paths(requirements: Any):
    if isinstance(requirements, dict):
        for key, value in requirements.items():
            if key in {"path", "source_path", "_base"} and value:
                yield value
            elif isinstance(value, (list, dict)):
                yield from _requirement_paths(value)
    elif isinstance(requirements, list):
        for item in requirements:
            yield from _requirement_paths(item)


def call_denial(name: Any, content: Any) -> str | None:
    if not allows_tool(name):
        return _unavailable_tool(name)
    # The generic execution backends have broader mounts or a host fallback.
    if _scope is not None and name in _CODE_TOOLS:
        return CODE_DENIAL
    if _scope is None or name not in _VALIDATION_TOOLS | {
        "inspect_image", "inspect_text", _HUB_PREFIX + "eyes_look", _PIECE_ADD, _CALL_APP,
    }:
        return None
    try:
        fields = json.loads(content) if isinstance(content, str) else content
        if not isinstance(fields, dict):
            raise ValueError("Expected tool arguments. / Se esperaban argumentos.")
        if name == _CALL_APP:
            _scope.apps.arguments(_scope, fields)
            return None
        if name == "inspect_text":
            _scope.resolve(fields.get("path"))
            if fields.get("action") == "diff":
                _scope.resolve(fields.get("path_b"))
            return None
        own_record = name == _RECORD and _scope.recorded_output(fields)
        if name == "inspect_image":
            if fields.get("url") or fields.get("url_b"):
                raise ValueError("Use a declared local image path. / Usa la ruta declarada de una imagen local.")
            # A saved crop goes to (and is removed from) the worker's own write roots.
            undo = str(fields.get("action") or "").strip().lower() == "unsave"
            for key in ("path", "path_b", "text_path"):
                if fields.get(key):
                    _scope.resolve(fields[key], write=undo and key == "path")
            if fields.get("save_to"):
                _scope.resolve(fields["save_to"], write=True)
            return None
        if name == _HUB_PREFIX + "eyes_look":
            source = fields.get("path")
            if not source or any(fields.get(key) for key in ("url", "app", "same_as")):
                raise ValueError("Give an explicit declared image, PDF, GLB or BLEND path. / Indica la ruta declarada de una imagen, PDF, GLB o BLEND.")
            if fields.get("agent") and fields["agent"] != os.environ.get("FAUSTUS_AGORA_STUDIO_WORKER"):
                raise ValueError("Use the worker's own identity. / Usa la identidad del propio trabajador.")
            if not _local_path(source).is_absolute() or source.strip() != source:
                raise ValueError("Use an absolute declared path. / Usa una ruta absoluta declarada.")
            path = Path(_scope.resolve(source))
            kind = _EYES_FILE_KINDS.get(path.suffix.lower())
            if not path.is_file() or kind is None or fields.get("kind", kind) != kind:
                raise ValueError("Use a declared image, PDF, GLB or BLEND file. / Usa una imagen, un PDF, un GLB o un BLEND declarado.")
            resources = fields.get("resources", [])
            if not isinstance(resources, list) or len(resources) > 32 or (resources and kind != "mesh"):
                raise ValueError("Use up to 32 local mesh resources. / Indica hasta 32 recursos locales de la malla.")
            for resource in resources:
                if not _local_path(resource).is_absolute() or not Path(_scope.resolve(resource)).is_file():
                    raise ValueError("Use absolute paths to declared resource files. "
                                     "/ Usa rutas absolutas de ficheros de recursos declarados.")
            return None
        values = fields.get("previews", [])
        if not isinstance(values, list):
            raise ValueError("Use a list of preview paths. / Usa una lista de rutas de vistas previas.")
        direct_output = name == _VALIDATE and _scope.direct_output_check(fields)
        paths = ([fields["path"]] if fields.get("path") and not (own_record or direct_output) else []) + values
        checks = [fields, *fields.get("pieces", [])] if name.endswith("piece_gate_checked") else [fields]
        for check in checks:
            requirements = check.get("requirements") if isinstance(check, dict) else None
            paths.extend(_requirement_paths(requirements))
        own_output = name == _PIECE_ADD and _scope.permits_task_write(name, fields)
        for value in paths:
            if not _local_path(value).is_absolute() or value.strip() != value:
                raise ValueError("Use an absolute declared path. / Usa una ruta absoluta declarada.")
            path = Path(_scope.resolve(value, list_entries=own_output))
            if own_output and not path.is_file():
                raise ValueError("Use a declared file. / Usa un fichero declarado.")
            if name == _PIECE_ADD and Path(value).suffix.lower() in {".html", ".htm"}:
                raise ValueError("Register hosted web pieces by URL. / Registra las piezas web alojadas por su URL.")
    except WorkerAppScopeError as exc:
        return exc.denial
    except (ValueError, TypeError) as exc:
        return str(exc)
    return None
