"""Process-owned file permissions for dedicated Agora workers."""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_NATIVE_TOOLS = frozenset({
    "read_file", "write_file", "edit_file", "apply_patch", "ls", "glob", "grep",
    "get_workspace", "inspect_media", "inspect_deliverable", "inspect_image",
    "read_artifact", "artifact_search", "todowrite", "lookup_tools", "plan_status", "plan_done",
})

_CODE_TOOLS = frozenset({"bash", "python"})

# The connector stays available for production and coordination. Generic
# application forwarding, worker launch and config operations can reach the
# host independently of the worker's file tools, so do not expose them here.
_HUB_PREFIX = "mcp__agora__hub_"
_HUB_TOOLS = frozenset({
    "agora_board", "agora_inbox", "agora_task", "agora_tasks", "agora_task_claim",
    "agora_task_update", "agora_task_submit", "agora_task_review", "agora_task_done",
    "agora_checkpoint", "agora_checkpoints", "agora_heartbeat", "agora_lock", "agora_unlock",
    "agora_job", "agora_order", "agora_orders", "agora_piece_add", "agora_piece_check",
    "agora_piece_defect", "agora_defect_close", "agora_gate_open", "agora_order_undo",
    "agora_thread", "agora_thread_recent", "agora_post", "agora_channel_read",
    "agora_channel_post", "agora_file_add", "agora_ranks", "agora_pending_decisions",
    "piece_validate", "piece_validate_record", "piece_gate_checked", "eyes_look",
    "list_apps", "app_tools",
})
_HUB_READS = frozenset({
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

_SECRET_DIRECTORIES = frozenset({"credentials", ".credentials", "secrets", ".secrets"})
_SECRET_FILE = re.compile(r"(?:^|[._-])(?:credentials?|secrets?|tokens?)(?:[._-]|$)")
_SECRET_SUFFIXES = frozenset({"", ".json", ".txt", ".db", ".sqlite", ".sqlite3", ".yaml", ".yml",
                              ".toml", ".ini", ".cfg", ".conf", ".dat"})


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


@dataclass(frozen=True)
class WorkerFileScope:
    workspace: Path
    read_paths: tuple[Path, ...]
    write_paths: tuple[Path, ...]
    read_files: tuple[Path, ...]

    @classmethod
    def from_launch(cls, fields: dict[str, Any]) -> WorkerFileScope:
        if not isinstance(fields, dict) or set(fields) != {"workspace", "read_paths", "write_paths", "read_files"}:
            raise ValueError("Invalid Agora worker file scope.")
        root_groups = [fields[key] for key in ("read_paths", "write_paths", "read_files")]
        if any(not isinstance(group, list) for group in root_groups):
            raise ValueError("Invalid Agora worker file roots.")
        return cls(_root(fields["workspace"]), *(tuple(map(_root, group)) for group in root_groups))

    def resolve(self, value: str, *, write: bool = False) -> str:
        path = Path(os.path.abspath(self.workspace / _local_path(value)))
        roots = (self.workspace, *(self.write_paths if write else self.read_paths))
        if not any(_contains(path, root) for root in roots) and (write or path not in self.read_files):
            operation = "writing" if write else "reading"
            spanish = "escritura" if write else "lectura"
            raise ValueError(f"Path is outside this worker's declared roots for {operation}. "
                             f"/ Ruta fuera del ámbito de {spanish} del encargo.")
        return str(_checked_path(path))

    def readable(self, path: str) -> bool:
        try:
            self.resolve(path)
        except ValueError:
            return False
        return True


_scope: WorkerFileScope | None = None


def configure(fields: dict[str, Any]) -> None:
    global _scope
    if _scope is not None:
        raise RuntimeError("The worker file scope is already configured.")
    _scope = WorkerFileScope.from_launch(fields)


def current() -> WorkerFileScope | None:
    return _scope


def allows_tool(name: Any) -> bool:
    if _scope is None:
        return True
    if not isinstance(name, str):
        return False
    from src.coordination.tools import NAMES

    return (name in _NATIVE_TOOLS or name in _CODE_TOOLS or name in NAMES
            or (name.startswith(_HUB_PREFIX) and name[len(_HUB_PREFIX):] in _HUB_TOOLS))


_VALIDATION_TOOLS = frozenset(_HUB_PREFIX + tool for tool in (
    "piece_validate", "piece_validate_record", "piece_gate_checked",
))


def connector_arguments(name: str, fields: dict) -> dict:
    if _scope is None:
        return fields
    if name in _VALIDATION_TOOLS:
        return {**fields, "_worker_read_files": [str(path) for path in _scope.read_files if _scope.readable(str(path))]}
    if name == _HUB_PREFIX + "eyes_look" and Path(fields["path"]).suffix.lower() in {".glb", ".blend"}:
        return {"resources": [], **fields}
    return fields


def permits_unattended_io(name: Any, content: Any = None) -> bool:
    if _scope is None or not isinstance(name, str):
        return False
    if name == _HUB_PREFIX + "piece_validate":
        # Only the single-image profile reads exclusively the checked path.
        # Piece IDs and other profiles can cause independent Hub-side reads.
        try:
            fields = json.loads(content) if isinstance(content, str) else content
            if not isinstance(fields, dict) or fields.get("profile") != "image" or fields.get("piece_id") is not None:
                return False
            path = Path(_scope.resolve(fields.get("path")))
            return path.is_file() and _EYES_FILE_KINDS.get(path.suffix.lower()) == "image"
        except (ValueError, TypeError):
            return False
    return name in _NATIVE_TOOLS or (name.startswith(_HUB_PREFIX) and name[len(_HUB_PREFIX):] in _HUB_READS)


TOOL_DENIAL = ("This tool is unavailable in the scoped worker. Use the file tools or the Hub connector. "
               "/ Esta herramienta no está disponible en este encargo. Usa las herramientas de ficheros "
               "o el conector del Hub.")


CODE_DENIAL = ("This worker has no execution sandbox limited to its declared files and without network access. "
               "Use inspect_image for measurements, the file tools for outputs and the Hub connector for coordination. "
               "/ Este trabajador no dispone de un entorno aislado sin red y limitado a sus archivos declarados. "
               "Usa inspect_image para medir, las herramientas de ficheros para guardar resultados "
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
        return TOOL_DENIAL
    # The generic execution backends have broader mounts or a host fallback.
    if _scope is not None and name in _CODE_TOOLS:
        return CODE_DENIAL
    if _scope is None or name not in _VALIDATION_TOOLS | {
        "inspect_image", _HUB_PREFIX + "eyes_look", _HUB_PREFIX + "agora_piece_add",
    }:
        return None
    try:
        fields = json.loads(content) if isinstance(content, str) else content
        if not isinstance(fields, dict):
            raise ValueError("Expected tool arguments. / Se esperaban argumentos.")
        if name == "inspect_image":
            if fields.get("url") or fields.get("url_b"):
                raise ValueError("Use a declared local image path. / Usa la ruta declarada de una imagen local.")
            for key in ("path", "path_b", "text_path"):
                if fields.get(key):
                    _scope.resolve(fields[key])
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
        paths = ([fields["path"]] if fields.get("path") else []) + values
        checks = [fields, *fields.get("pieces", [])] if name.endswith("piece_gate_checked") else [fields]
        for check in checks:
            requirements = check.get("requirements") if isinstance(check, dict) else None
            paths.extend(_requirement_paths(requirements))
        for value in paths:
            if not _local_path(value).is_absolute() or value.strip() != value:
                raise ValueError("Use an absolute declared path. / Usa una ruta absoluta declarada.")
            _scope.resolve(value)
            if name.endswith("agora_piece_add") and Path(value).suffix.lower() in {".html", ".htm"}:
                raise ValueError("Register hosted web pieces by URL. / Registra las piezas web alojadas por su URL.")
    except (ValueError, TypeError) as exc:
        return str(exc)
    return None
