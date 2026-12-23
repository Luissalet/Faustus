"""Materials: what an app has, takes and gives, so the Hub can work out the way between any two apps.

An app declares ``x-family.materials`` in its manifest (``things``, ``accepts``, ``delivers``) and answers three routes
with three short functions of its own::

    from .hoard_link import fam_materials as fm

    def things(q):            # q.text, q.since, q.limit, q.kinds, q.id
        return [fm.thing("deck", r["id"], r["title"], updated=r["updated_at"], summary="14 slides") for r in recent(q)]

    def preview(ref):         # ref.kind, ref.id, ref.locator, ref.uri; None when it does not exist
        return [fm.image(thumbnail(ref.id)), fm.text(markdown(ref.id), format="markdown")]

    def material(ref, type):  # one of the formats the manifest lists for that kind; None when it does not exist
        return fm.file(export(ref.id, type))      # or fm.content(text), fm.url(address), fm.data(obj)

    fm.install_fastapi(app, "cicero", things=things, preview=preview, material=material)

which serves ``GET /api/family/things``, ``/api/family/things/preview``, ``/api/family/things/asset`` and
``/api/family/material``. The contract is ``docs/commons/materials.md``; the Node twin is
``js/hoard-commons/materials.js``. The vocabulary, the manifest reader and the ``$marks`` live here too, because the Hub
(``hoard_link/hub/materials.py``) uses the same ones.

``python -m hoard_link.fam_materials check faustus-plugin.json`` checks a declaration; ``... probe http://127.0.0.1:5194
--token data/mcp-token`` checks a running app. Standard library only; ``starlette`` is imported by
:func:`install_fastapi`.
"""

from __future__ import annotations

import csv
import functools
import hashlib
import inspect
import json
import mimetypes
import os
import re
import struct
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, unquote

VERSION = 1
THINGS_PATH = "/api/family/things"
PREVIEW_PATH = THINGS_PATH + "/preview"
ASSET_PATH = THINGS_PATH + "/asset"
MATERIAL_PATH = "/api/family/material"

# ---------------------------------------------------------------------------------------------------------------------
# the vocabulary (closed)
# ---------------------------------------------------------------------------------------------------------------------
#: ``type: (Spanish, English, formats)``; the first format is the usual one.
TYPES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "text": ("Texto", "Text", ("plain", "markdown", "html", "srt", "vtt", "json")),
    "quote": ("Pasaje", "Passage", ("json",)),
    "document": ("Documento", "Document", ("pdf", "docx", "odt", "epub", "html", "pptx", "rtf", "txt", "md")),
    "deck": ("Presentación", "Presentation", ("pptx", "pdf", "html", "json")),
    "table": ("Tabla", "Table", ("csv", "tsv", "xlsx", "json", "parquet", "ods")),
    "image": ("Imagen", "Image", ("png", "jpeg", "webp", "svg", "gif", "avif", "tiff", "heic", "psd", "bmp")),
    "audio": ("Audio", "Audio", ("wav", "mp3", "ogg", "m4a", "flac", "opus", "webm")),
    "video": ("Vídeo", "Video", ("mp4", "webm", "mov", "mkv", "gif", "avi")),
    "voice": ("Voz", "Voice", ("json", "wav")),
    "mesh": ("Modelo 3D", "3D model", ("stl", "3mf", "glb", "gltf", "obj", "ply", "step", "blend", "vox", "fbx", "zip")),
    "print": ("Impresión", "Print job", ("gcode", "3mf")),
    "page": ("Página web", "Web page", ("html", "markdown")),
    "link": ("Enlace", "Link", ("url",)),
    "code": ("Código", "Code", ("text", "zip", "json")),
    "design": ("Diseño", "Design", ("html", "json", "svg", "png", "zip")),
    "miniapp": ("Miniapp", "Mini app", ("html",)),
    "style": ("Estilo", "Style", ("json", "css")),
    "character": ("Personaje", "Character", ("json",)),
    "place": ("Lugar", "Place", ("geojson", "json", "gpx", "kml")),
    "task": ("Tarea", "Task", ("json",)),
    "deadline": ("Plazo", "Deadline", ("json", "ics")),
    "contact": ("Contacto", "Contact", ("json", "vcf")),
    "expense": ("Gasto", "Expense", ("json", "csv")),
    "product": ("Producto", "Product", ("json",)),
    "item": ("Objeto", "Item", ("json",)),
    "recipe": ("Receta", "Recipe", ("json", "markdown")),
    "game": ("Juego", "Game", ("json",)),
    "card": ("Tarjeta de estudio", "Study card", ("json", "csv")),
    "model": ("Modelo de IA", "AI model", ("json", "safetensors", "gguf", "zip")),
    "data": ("Datos", "Data", ("json", "zip", "sqlite")),
}
#: Types a route may go through on its way to another; the rest only start or end one.
PIVOTS = frozenset({"text", "quote", "document", "deck", "table", "image", "audio", "video", "mesh", "page", "voice"})
#: What a material is also worth, with no step in between: ``have -> also fits``.
KIN: dict[str, tuple[str, ...]] = {
    "quote": ("text",),
    "quote/json": ("text/plain",),
    "code": ("text",),
    "code/text": ("text/plain",),
    "page/markdown": ("text/markdown", "text/plain"),
    "page/html": ("text/html", "document/html"),
    "text/markdown": ("text/plain", "document/md"),
    "text/plain": ("document/txt",),
    "text/srt": ("text/plain",),
    "text/vtt": ("text/plain",),
    "text/html": ("document/html",),
    "document/md": ("text/markdown", "text/plain"),
    "document/txt": ("text/plain",),
    "document/html": ("text/html", "page/html"),
    "deck/pdf": ("document/pdf",),
    "deck/pptx": ("document/pptx",),
    "document/pptx": ("deck/pptx",),
    "deck/html": ("document/html", "page/html"),
    "print/3mf": ("mesh/3mf",),
    "voice/wav": ("audio/wav",),
    "recipe/markdown": ("text/markdown", "text/plain"),
    "expense/csv": ("table/csv",),
    "card/csv": ("table/csv",),
    "design/svg": ("image/svg",),
    "design/png": ("image/png",),
    "design/html": ("page/html",),
    "image/gif": ("video/gif",),
}
#: File extension -> material.
EXTENSIONS: dict[str, str] = {
    "txt": "text/plain", "md": "text/markdown", "markdown": "text/markdown", "srt": "text/srt", "vtt": "text/vtt",
    "pdf": "document/pdf", "docx": "document/docx", "odt": "document/odt", "epub": "document/epub", "rtf": "document/rtf",
    "pptx": "deck/pptx", "csv": "table/csv", "tsv": "table/tsv", "xlsx": "table/xlsx", "ods": "table/ods", "parquet": "table/parquet",
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "svg": "image/svg", "gif": "image/gif",
    "avif": "image/avif", "tif": "image/tiff", "tiff": "image/tiff", "heic": "image/heic", "psd": "image/psd", "bmp": "image/bmp",
    "wav": "audio/wav", "mp3": "audio/mp3", "ogg": "audio/ogg", "oga": "audio/ogg", "m4a": "audio/m4a", "flac": "audio/flac", "opus": "audio/opus",
    "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/mov", "mkv": "video/mkv", "avi": "video/avi",
    "stl": "mesh/stl", "3mf": "mesh/3mf", "glb": "mesh/glb", "gltf": "mesh/gltf", "obj": "mesh/obj", "ply": "mesh/ply",
    "step": "mesh/step", "stp": "mesh/step", "blend": "mesh/blend", "vox": "mesh/vox", "fbx": "mesh/fbx",
    "gcode": "print/gcode", "html": "page/html", "htm": "page/html", "url": "link/url", "geojson": "place/geojson", "gpx": "place/gpx",
    "kml": "place/kml", "ics": "deadline/ics", "vcf": "contact/vcf", "css": "style/css", "safetensors": "model/safetensors",
    "gguf": "model/gguf", "json": "data/json", "zip": "data/zip", "sqlite": "data/sqlite", "db": "data/sqlite",
    "py": "code/text", "js": "code/text", "ts": "code/text",
}
_MIME = {
    "markdown": "text/markdown; charset=utf-8", "md": "text/markdown; charset=utf-8", "plain": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8", "text": "text/plain; charset=utf-8", "srt": "application/x-subrip", "vtt": "text/vtt",
    "html": "text/html; charset=utf-8", "css": "text/css; charset=utf-8", "json": "application/json", "geojson": "application/geo+json",
    "csv": "text/csv; charset=utf-8", "tsv": "text/tab-separated-values; charset=utf-8", "url": "text/uri-list; charset=utf-8",
    "pdf": "application/pdf", "ics": "text/calendar; charset=utf-8", "vcf": "text/vcard; charset=utf-8", "svg": "image/svg+xml",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "epub": "application/epub+zip",
    "stl": "model/stl", "3mf": "model/3mf", "glb": "model/gltf-binary", "gltf": "model/gltf+json", "obj": "model/obj",
    "ply": "application/octet-stream", "gcode": "text/x.gcode", "zip": "application/zip", "mp3": "audio/mpeg", "wav": "audio/wav",
    "m4a": "audio/mp4", "ogg": "audio/ogg", "flac": "audio/flac", "opus": "audio/ogg", "mp4": "video/mp4", "mov": "video/quicktime",
    "png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif", "avif": "image/avif",
}
_SUFFIX = {"plain": "txt", "markdown": "md", "text": "txt", "jpeg": "jpg", "url": "url"}
TIMES = ("seconds", "minutes", "hours")
QUALITIES = ("exact", "good", "guess")
NEEDS = ("model", "gpu", "internet")
BLOCKS = ("image", "gallery", "text", "code", "table", "audio", "video", "mesh", "document", "colors", "facts", "link", "place")
MAX_TEXT, MAX_ROWS, MAX_IMAGES, MAX_PEAKS, MAX_FACTS = 6000, 50, 24, 400, 12
MAX_THINGS, DEFAULT_THINGS = 500, 100
MAX_ALL = 20_000                  # ``all=1``: the search index of the Hub asks once a day for everything there is

#: The vocabulary as the Node twin and the pages read it (``js/hoard-commons/family-materials.json``, generated).
VOCABULARY_JSON = json.dumps({
    "v": VERSION, "types": {k: {"es": v[0], "en": v[1], "formats": list(v[2])} for k, v in TYPES.items()},
    "pivots": sorted(PIVOTS), "kin": {k: list(v) for k, v in KIN.items()}, "extensions": EXTENSIONS, "mime": _MIME, "suffix": _SUFFIX,
    "times": list(TIMES), "qualities": list(QUALITIES), "needs": list(NEEDS), "blocks": list(BLOCKS),
}, ensure_ascii=False, indent=1) + "\n"


def split_type(value: Any) -> tuple[str, str]:
    """``("mesh", "stl")`` of ``"mesh/stl"``, ``("mesh", "")`` of ``"mesh"``; ValueError when it is not in the
    vocabulary (an unknown format of a known type is kept: formats grow, types do not)."""
    return _split_type(str(value or ""))


@functools.lru_cache(maxsize=4096)
def _split_type(value: str) -> tuple[str, str]:
    text = value.strip().lower()
    kind, _, fmt = text.partition("/")
    if kind not in TYPES or not re.fullmatch(r"[a-z0-9][a-z0-9+._-]{0,30}|", fmt):
        raise ValueError(f"unknown material: {value!r}")
    return kind, {"jpg": "jpeg", "stp": "step"}.get(fmt, fmt)


def is_type(value: Any) -> bool:
    try:
        split_type(value)
        return True
    except (ValueError, TypeError):
        return False


@functools.lru_cache(maxsize=16384)
def fits(have: str, want: str) -> bool:
    """Whether a material ``have`` can go where ``want`` is asked, as it is or by kinship (``deck/pdf`` where
    ``document/pdf`` is asked). ``mesh`` takes any mesh; a ``have`` with no format only fits a ``want`` with none."""
    if _same(have, want):
        return True
    ways = KIN.get(have, ())
    if "/" in have and not have.endswith("/zip"):                        # a folder of code is not a text
        ways = (*ways, *(w for w in KIN.get(have.partition("/")[0], ())))
    return any(_same(w, want) for w in ways)


def _same(have: str, want: str) -> bool:
    a, b = split_type(have), split_type(want)
    return a[0] == b[0] and (not b[1] or a[1] == b[1])


def type_of_file(path: Any) -> str:
    """The material a file is by its extension (``data`` when unknown)."""
    return EXTENSIONS.get(Path(str(path)).suffix.lower().lstrip("."), "data")


def mime_of(type_: str) -> str:
    fmt = split_type(type_)[1]
    return _MIME.get(fmt) or mimetypes.guess_type("x." + fmt)[0] or "application/octet-stream"


def suffix_of(type_: str) -> str:
    fmt = split_type(type_)[1]
    return _SUFFIX.get(fmt, fmt or "bin")


def label_of(type_: str) -> dict[str, str]:
    kind, fmt = split_type(type_)
    es, en, _ = TYPES[kind]
    tail = f" ({fmt.upper()})" if fmt and fmt not in ("json", "plain", "url", "text") else ""
    return {"es": es + tail, "en": en + tail}


def is_textual(type_: str) -> bool:
    kind, fmt = split_type(type_)
    return fmt in ("plain", "markdown", "html", "srt", "vtt", "csv", "tsv", "css", "md", "txt", "svg", "ics", "vcf", "gcode") or \
        (kind in ("text", "code") and fmt in ("", "text", "json"))


# ---------------------------------------------------------------------------------------------------------------------
# the marks of ``args`` and the paths of ``gives``
# ---------------------------------------------------------------------------------------------------------------------
CONTENT_MARKS = frozenset({"path", "text", "url", "json"})
THING_MARKS = frozenset({"uri", "origin"})
#: Where a material that was on a web page comes from; unknown for one that comes out of an app.
WEB_MARKS = frozenset({"source", "source_url", "author", "license"})
MARKS = CONTENT_MARKS | THING_MARKS | WEB_MARKS | {"id", "revision", "title", "name", "type", "format", "into", "project", "lang", "folder", "job"}
_WHOLE = re.compile(r"^\$([a-z_]+)(\?)?$")
_INSIDE = re.compile(r"\$\{([a-z_]+)\}")
_DROP = object()


def marks_in(value: Any) -> set[str]:
    """The names of the marks anywhere in ``value`` (without ``$``; optional ones included)."""
    if isinstance(value, str):
        whole = _WHOLE.match(value)
        return {whole.group(1)} if whole else set(_INSIDE.findall(value))
    if isinstance(value, dict):
        return set().union(set(), *(marks_in(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(set(), *(marks_in(v) for v in value))
    return set()


def fill(value: Any, known: dict[str, Any]) -> Any:
    """``value`` with its marks replaced from ``known``. An optional mark (``$title?``) that is not known takes its
    argument away; a missing one that is not optional raises ``KeyError(name)``."""
    out = _fill(value, known)
    return None if out is _DROP else out


def _fill(value: Any, known: dict[str, Any]) -> Any:
    if isinstance(value, str):
        whole = _WHOLE.match(value)
        if whole:
            got = known.get(whole.group(1))
            if got in (None, ""):
                if whole.group(2):
                    return _DROP
                raise KeyError(whole.group(1))
            return got
        return _INSIDE.sub(lambda m: str(known.get(m.group(1)) or ""), value)
    if isinstance(value, dict):
        out = {k: _fill(v, known) for k, v in value.items()}
        return {k: v for k, v in out.items() if v is not _DROP}
    if isinstance(value, list):
        return [v for v in (_fill(v, known) for v in value) if v is not _DROP]
    return value


def pick(answer: Any, path: Any) -> Any:
    """The value at ``path`` (``a.b.0.c``) of a tool's answer; a list of paths is «the first one that is there»."""
    if isinstance(path, (list, tuple)):
        for one in path:
            got = pick(answer, one)
            if got not in (None, ""):
                return got
        return None
    node = answer
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(node, dict):
            node = node.get(part)
        elif isinstance(node, list) and re.fullmatch(r"-?\d+", part) and -len(node) <= int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


# ---------------------------------------------------------------------------------------------------------------------
# the manifest
# ---------------------------------------------------------------------------------------------------------------------
_KIND = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_NOT_IN_NAMES = re.compile(r'[<>:|?*/\\\\\"\x00-\x1f]+')                # what a file name cannot hold
_KINDS_ENTRY = re.compile(r"^[a-z0-9][a-z0-9_-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_PLACES = ("path", "text", "url", "json", "uri", "id")


def _both(value: Any) -> Optional[dict[str, str]]:
    if isinstance(value, dict) and all(isinstance(value.get(k), str) and value[k].strip() for k in ("es", "en")):
        return {"es": " ".join(value["es"].split())[:200], "en": " ".join(value["en"].split())[:200]}
    return None


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def read_declaration(family: Any, *, app: str = "") -> dict[str, Any]:
    """``x-family.materials`` checked and in one shape: ``{things, accepts, delivers, errors, warnings, declared}``.
    ``family`` is the ``x-family`` block (or a whole manifest). An entry with an error is left out and named in
    ``errors``; the others stay. Entries carry ``id`` (unique in the app), ``types`` / ``from``, ``gives`` as a list."""
    if isinstance(family, dict) and ("x-family" in family or "x_family" in family):
        app = app or str(family.get("id") or "")
        family = family.get("x-family") or family.get("x_family")
    family = family if isinstance(family, dict) else {}
    raw = family.get("materials")
    errors: list[str] = []
    warnings: list[str] = []
    out: dict[str, Any] = {"app": app, "declared": isinstance(raw, dict), "things": [], "accepts": [], "delivers": [],
                           "errors": errors, "warnings": warnings}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        errors.append("materials: an object {v, things, accepts, delivers}")
        return out
    for key in raw:
        if key not in ("v", "things", "accepts", "delivers"):
            warnings.append(f"materials.{key}: unknown key")
    opened = {str(p.get("uri") or "").split("/")[3] for p in _list(family.get("open")) if isinstance(p, dict) and str(p.get("uri") or "").count("/") >= 4}

    kinds: dict[str, dict[str, Any]] = {}
    for i, row in enumerate(_list(raw.get("things"))):
        at = f"things[{i}]"
        if not isinstance(row, dict) or not _KIND.match(str(row.get("kind") or "")):
            errors.append(f"{at}: kind is required (as in hoard://<app>/<kind>/<id>)")
            continue
        at = f"things[{i}] ({row['kind']})"
        if not is_type(row.get("type")):
            errors.append(f"{at}: type {row.get('type')!r} is not in the vocabulary")
            continue
        label = _both(row.get("label"))
        if label is None:
            errors.append(f"{at}: label needs es and en")
            continue
        bad = [f for f in _list(row.get("formats")) if not is_type(f) or "/" not in str(f)]
        if bad:
            errors.append(f"{at}: formats {bad} must be type/format")
            continue
        if row["kind"] in kinds:
            errors.append(f"{at}: declared twice")
            continue
        if opened and row["kind"] not in opened:
            warnings.append(f"{at}: no x-family.open entry, so it cannot be opened by its address")
        kinds[row["kind"]] = {"kind": row["kind"], "type": "/".join(p for p in split_type(row["type"]) if p), "label": label,
                              "formats": ["/".join(split_type(f)) for f in _list(row.get("formats"))]}
    out["things"] = list(kinds.values())

    seen: set[str] = set()
    for side in ("accepts", "delivers"):
        for i, row in enumerate(_list(raw.get(side))):
            at = f"{side}[{i}]" + (f" ({row.get('tool')})" if isinstance(row, dict) and row.get("tool") else "")
            entry, problems = _entry(row, side, kinds)
            errors.extend(f"{at}: {p}" for p in problems)
            if entry is None:
                continue
            base = str(entry["id"] or entry["tool"])
            name, n = base, 2
            while name in seen:
                tail = (entry["gives"][0].get("type") or entry["gives"][0].get("kind") or "") if entry["gives"] else ""
                name = f"{base}~{str(tail).replace('/', '.')}" if n == 2 and tail and f"{base}~{str(tail).replace('/', '.')}" not in seen else f"{base}~{n}"
                n += 1
            seen.add(name)
            entry["id"] = name
            out[side].append(entry)
    return out


def _entry(row: Any, side: str, kinds: dict[str, dict[str, Any]]) -> tuple[Optional[dict[str, Any]], list[str]]:
    if not isinstance(row, dict):
        return None, ["an object"]
    bad: list[str] = []
    tool = str(row.get("tool") or "").strip()
    if not tool:
        bad.append("tool is required")
    entry: dict[str, Any] = {"id": str(row.get("id") or ""), "tool": tool, "side": side, "types": [], "kinds": [], "from": []}
    if side == "accepts":
        for t in _list(row.get("type")):
            if is_type(t):
                entry["types"].append("/".join(p for p in split_type(t) if p))
            else:
                bad.append(f"type {t!r} is not in the vocabulary")
        for k in _list(row.get("kinds")):
            if isinstance(k, str) and _KINDS_ENTRY.match(k):
                entry["kinds"].append(k)
            else:
                bad.append(f"kinds {k!r} must be app/kind")
        if not entry["types"] and not entry["kinds"] and not bad:
            bad.append("type (or kinds) is required")
    else:
        for k in _list(row.get("kind")):
            if k in kinds:
                entry["from"].append(k)
            else:
                bad.append(f"kind {k!r} is not one of things")
        if not entry["from"] and not bad:
            bad.append("kind is required")
    into = row.get("into")
    if into is not None and into not in kinds:
        bad.append(f"into {into!r} is not one of things")
    entry["into"] = into
    args = row.get("args") if row.get("args") is not None else {}
    if not isinstance(args, dict):
        bad.append("args must be an object")
        args = {}
    entry["args"] = args
    marks = marks_in(args)
    unknown = marks - MARKS
    if unknown:
        bad.append(f"args: unknown marks {sorted('$' + m for m in unknown)}")
    if side == "accepts" and not marks & (CONTENT_MARKS | THING_MARKS | ({"id"} if entry["kinds"] else set())):
        bad.append("args: the material goes in no argument ($path, $text, $url, $json, $uri or $origin)")
    if side == "delivers" and not marks & {"id", "uri", "origin"}:
        bad.append("args: the thing goes in no argument ($id, $uri or $origin)")
    if into is not None and "into" not in marks:
        bad.append("args: $into is missing")
    if into is None and "into" in marks:
        bad.append("args: $into needs into")
    gives = []
    for g in _list(row.get("gives")):
        one, why = _give(g, kinds)
        if one is None:
            bad.append(why)
        else:
            gives.append(one)
    if not gives and row.get("gives") is None:
        if into is not None:
            gives = [{"kind": into, "into": True}]
        else:
            bad.append("gives is required")
    entry["gives"] = gives
    does = _both(row.get("does"))
    if does is None:
        bad.append("does needs es and en")
    entry["does"] = does
    entry["time"] = row.get("time") or "seconds"
    if entry["time"] not in TIMES:
        bad.append(f"time must be one of {', '.join(TIMES)}")
    entry["quality"] = row.get("quality") or "exact"
    if entry["quality"] not in QUALITIES:
        bad.append(f"quality must be one of {', '.join(QUALITIES)}")
    entry["needs"] = [n for n in _list(row.get("needs")) if isinstance(n, str)]
    if set(entry["needs"]) - set(NEEDS):
        bad.append(f"needs can hold {', '.join(NEEDS)}")
    entry["outside"] = row.get("outside") is True
    entry["reads"] = [p for p in _list(row.get("reads")) if isinstance(p, str)]      # parts of a character it shows (fam_world)
    if isinstance(row.get("says"), str) and row["says"].strip():
        entry["says"] = row["says"].strip()                              # the argument that takes the person's own words
    entry["uses"] = [str(u) for u in _list(row.get("uses")) if isinstance(u, str) and u]
    entry["asks"] = []
    for a in _list(row.get("asks")):
        label = _both(a.get("label")) if isinstance(a, dict) else None
        if label is None or not isinstance(a.get("arg"), str) or not a["arg"]:
            bad.append("asks: [{arg, label: {es, en}, required}]")
            continue
        entry["asks"].append({"arg": a["arg"], "label": label, "required": a.get("required") is True,
                              **({"options": a["options"]} if isinstance(a.get("options"), list) else {}),
                              **({"default": a["default"]} if a.get("default") is not None else {})})
    wait = row.get("wait")
    if wait is not None:
        if not isinstance(wait, dict) or not all(wait.get(k) for k in ("job", "tool", "state", "done")) or not isinstance(wait.get("args"), dict):
            bad.append("wait: {job, tool, args, state, done, failed?, every_s?}")
        else:
            entry["wait"] = {"job": wait["job"], "tool": str(wait["tool"]), "args": wait["args"], "state": wait["state"],
                             "done": [str(s) for s in _list(wait["done"])], "failed": [str(s) for s in _list(wait.get("failed"))] or ["failed", "error", "cancelled"],
                             "every_s": max(1.0, min(60.0, float(wait.get("every_s") or 3)))}
    return (None if bad else entry), bad


def _give(raw: Any, kinds: dict[str, dict[str, Any]]) -> tuple[Optional[dict[str, Any]], str]:
    if not isinstance(raw, dict):
        return None, "gives: {kind, id|uri} or {type, path|text|url|json}"
    out: dict[str, Any] = {k: raw[k] for k in ("title", "revision", "name") if raw.get(k)}
    places = [p for p in _PLACES if raw.get(p)]
    if raw.get("kind"):
        if raw["kind"] not in kinds:
            return None, f"gives: kind {raw['kind']!r} is not one of things"
        if not set(places) & {"id", "uri"}:
            return None, "gives: a thing needs id or uri (where they are in the answer)"
        out["kind"] = raw["kind"]
        if raw.get("formats"):                                           # when it does not come in all the formats of its kind
            if not all(is_type(f) and "/" in str(f) for f in _list(raw["formats"])):
                return None, "gives: formats is a list of type/format"
            out["formats"] = ["/".join(split_type(f)) for f in _list(raw["formats"])]
    elif raw.get("type"):
        if not is_type(raw["type"]) or "/" not in str(raw["type"]):
            return None, f"gives: type {raw.get('type')!r} must be type/format"
        if not set(places) & {"path", "text", "url", "json"}:
            return None, "gives: a material needs path, text, url or json (where it is in the answer)"
        out["type"] = "/".join(split_type(raw["type"]))
    else:
        return None, "gives: kind or type is required"
    out.update({p: raw[p] for p in places})
    return out, ""


def check_tools(declaration: dict[str, Any], tools: Iterable[dict[str, Any]]) -> list[str]:
    """What a declaration says against the app's live catalogue (``GET /api/agent/tools``): tools that are not there,
    arguments the tool does not take, required ones nobody fills."""
    by_name = {t.get("name"): t for t in tools if isinstance(t, dict)}
    bad = []
    for entry in [*declaration["accepts"], *declaration["delivers"]]:
        for name, args in [(entry["tool"], entry["args"])] + ([(entry["wait"]["tool"], entry["wait"]["args"])] if entry.get("wait") else []):
            tool = by_name.get(name)
            if tool is None:
                bad.append(f"{entry['side']} {entry['id']}: the app has no tool {name}")
                continue
            schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {}
            props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
            asked = {a["arg"].split(".")[0] for a in entry["asks"]} if name == entry["tool"] else set()
            for key in [*args, *asked, *([entry["says"]] if entry.get("says") and name == entry["tool"] else [])]:
                if props and key not in props:
                    bad.append(f"{entry['side']} {entry['id']}: {name} takes no argument {key}")
            for key in schema.get("required") or []:
                if key not in args and key not in asked and key not in ("reason", "request_id", "flow_id", "v"):
                    bad.append(f"{entry['side']} {entry['id']}: {name} needs {key} and nothing fills it")
    return bad


# ---------------------------------------------------------------------------------------------------------------------
# what the app's functions return
# ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Query:
    """What ``things(q)`` is asked. ``kinds`` is None for all; ``id`` is set when one thing is asked by its address."""
    text: str = ""
    since: Optional[datetime] = None
    limit: int = DEFAULT_THINGS
    kinds: Optional[list[str]] = None
    id: Optional[str] = None

    @property
    def since_iso(self) -> str:
        return iso(self.since) if self.since else ""

    def wants(self, kind: str) -> bool:
        return self.kinds is None or kind in self.kinds


@dataclass
class Ref:
    app: str
    kind: str
    id: str
    locator: Optional[str] = None
    address: str = ""                 # as it was written

    @property
    def uri(self) -> str:
        return self.address or uri_of(self.app, self.kind, self.id)

    def forms(self) -> list[str]:
        """The ways this address may be written: as given, with the id encoded (:func:`uri_of`) and with its bars plain."""
        plain = f"hoard://{quote(self.app, safe='')}/{quote(self.kind, safe='')}/{quote(self.id, safe='/')}"
        return list(dict.fromkeys((self.uri, uri_of(self.app, self.kind, self.id), plain)))


def uri_of(app: str, kind: str, id: Any) -> str:
    """The address of a thing, with its id encoded whole. An app whose addresses keep the bars of the id
    (``hoard://app/kind/a/b``) gives them itself (``thing(..., uri=...)``): both forms name the same thing."""
    return f"hoard://{quote(app, safe='')}/{quote(kind, safe='')}/{quote(str(id), safe='')}"


def same_thing(a: Any, b: Any) -> bool:
    """Whether two addresses name the same thing, however their id is written."""
    one, two = parse_uri(a), parse_uri(b)
    return one is not None and two is not None and (one.app, one.kind, one.id) == (two.app, two.kind, two.id)


_URI = re.compile(r"^hoard://([^/?#\s]+)/([^/?#\s]+)/([^?#\s]+)(?:#(.*))?$")


def parse_uri(uri: Any) -> Optional[Ref]:
    text_ = str(uri or "").strip()
    match = _URI.match(text_)
    if not match:
        return None
    return Ref(unquote(match.group(1)), unquote(match.group(2)), unquote(match.group(3)), unquote(match.group(4)) if match.group(4) else None,
               text_.partition("#")[0])


def iso(value: Any) -> Optional[str]:
    """Any date an app keeps (ISO text, SQLite text, epoch seconds or milliseconds, datetime) as ISO in UTC. A date with
    no zone is read as UTC, as SQLite writes it."""
    if value in (None, "", 0):
        return None
    try:
        if isinstance(value, datetime):
            when = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        elif isinstance(value, date):
            when = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        elif isinstance(value, (int, float)) or re.fullmatch(r"\d{9,16}(\.\d+)?", str(value).strip()):
            number = float(value)
            when = datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc)
        else:
            when = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError, OSError):
        return None


def thing(kind: str, id: Any, title: Any, *, updated: Any = None, created: Any = None, revision: Any = None, summary: Any = "",
          project: Any = None, type: Optional[str] = None, uri: Optional[str] = None, **extra: Any) -> dict[str, Any]:
    """One row of ``things``. ``type`` and the formats come from the manifest unless given; ``project`` is
    ``{uri, title}`` (or a ``hoard://`` address); ``extra`` is kept as it is. ``touched`` in it: when somebody last did
    something with the thing, for an app that rewrites its things by itself (reads them again, migrates them)."""
    return {**extra, "kind": kind, "id": str(id), "title": title, "updated": updated, "created": created, "revision": revision,
            "summary": summary, "project": project, **({"type": type} if type else {}), **({"uri": uri} if uri else {})}


def _src(source: Any) -> dict[str, Any]:
    if isinstance(source, dict):
        return source
    text = str(source)
    if isinstance(source, str) and re.match(r"^(https?://|/api/|data:)", text):
        return {"src": text}
    return {"file": os.path.abspath(text)}


def image(source: Any, alt: str = "", *, width: Optional[int] = None, height: Optional[int] = None) -> dict[str, Any]:
    """A picture: a local file, or an address the app already serves (``/api/...``)."""
    return {"as": "image", **_src(source), "alt": str(alt or ""), **({"width": int(width), "height": int(height)} if width and height else {})}


def gallery(images: Iterable[Any], *, total: Optional[int] = None) -> dict[str, Any]:
    rows = [i if isinstance(i, dict) else image(i) for i in images if i]
    rows = [{k: v for k, v in r.items() if k != "as"} for r in rows]
    return {"as": "gallery", "images": rows[:MAX_IMAGES], "total": total if total is not None else len(rows), **_rest("images", rows, MAX_IMAGES)}


def text(value: Any, *, format: str = "plain") -> dict[str, Any]:
    body = str(value or "")
    return {"as": "text", "text": body[:MAX_TEXT], "format": "markdown" if format == "markdown" else "plain", "truncated": len(body) > MAX_TEXT, **_rest("text", body, MAX_TEXT)}


def code(value: Any, language: str = "") -> dict[str, Any]:
    body = str(value or "")
    return {"as": "code", "text": body[:MAX_TEXT], "language": language, "truncated": len(body) > MAX_TEXT, **_rest("text", body, MAX_TEXT)}


def table(columns: Iterable[Any], rows: Iterable[Iterable[Any]], *, total: Optional[int] = None) -> dict[str, Any]:
    body = [[_cell(c) for c in row] for row in rows]
    return {"as": "table", "columns": [str(c) for c in columns], "rows": body[:MAX_ROWS], "total": total if total is not None else len(body), **_rest("rows", body, MAX_ROWS)}


def _rest(key: str, body: Any, limit: int) -> dict[str, Any]:
    """What a cut block leaves out, kept beside it for whoever asks for it whole (:func:`_whole`). It never leaves the app otherwise."""
    return {"_whole": {key: body[:2_000_000 if key == "text" else 20_000]}} if len(body) > limit else {}


def _whole(block: dict[str, Any], full: bool) -> dict[str, Any]:
    if "_whole" not in block:
        return block
    rest = {k: v for k, v in block.items() if k != "_whole"}
    return {**rest, **block["_whole"], **({"truncated": False} if "truncated" in rest else {})} if full else rest


def _cell(value: Any) -> Any:
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:300]


def table_file(path: Any) -> dict[str, Any]:
    """The first rows of a CSV or TSV file."""
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as fh:
        head = fh.read(8192)
        fh.seek(0)
        try:
            dialect: Any = csv.Sniffer().sniff(head, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel_tab if str(path).lower().endswith(".tsv") else csv.excel
        rows, total = [], -1
        for row in csv.reader(fh, dialect):
            total += 1
            if len(rows) <= MAX_ROWS:
                rows.append(row)
    return table(rows[0] if rows else [], rows[1:], total=max(0, total))


def audio(source: Any, *, seconds: Optional[float] = None, peaks: Optional[list[float]] = None) -> dict[str, Any]:
    """Sound: the waveform and the length are worked out from a local file when they are not given."""
    out = {"as": "audio", **_src(source)}
    if "file" in out and (seconds is None or peaks is None):
        found_seconds, found_peaks = waveform(out["file"])
        seconds, peaks = seconds if seconds is not None else found_seconds, peaks if peaks is not None else found_peaks
    out.update(seconds=round(float(seconds), 2) if seconds else None, peaks=[round(max(0.0, min(1.0, float(p))), 3) for p in (peaks or [])][:MAX_PEAKS])
    return out


def video(source: Any, *, poster: Any = None, seconds: Optional[float] = None) -> dict[str, Any]:
    out = {"as": "video", **_src(source), "seconds": round(float(seconds), 2) if seconds else None}
    if poster:
        out["poster"] = _src(poster)
    return out


def mesh(source: Any, *, size_mm: Optional[Iterable[float]] = None, image: Any = None, light: bool = True) -> dict[str, Any]:
    """A 3D model: ``glb`` or ``stl``. A large STL is served in a light copy when numpy is there."""
    out = {"as": "mesh", **_src(source)}
    if "file" in out:
        path = out["file"]
        if path.lower().endswith(".stl"):
            size_mm = size_mm if size_mm is not None else stl_size(path)
            if light:
                out["file"] = light_stl(path)
        out["format"] = Path(path).suffix.lower().lstrip(".")
    else:
        out["format"] = "stl" if ".stl" in out["src"].lower() else "glb"
    if size_mm is not None:
        out["size_mm"] = [round(float(v), 2) for v in size_mm][:3]
    if image:
        out["image"] = _src(image)
    return out


def document(source: Any, *, pages: Optional[int] = None, image: Any = None) -> dict[str, Any]:
    return {"as": "document", **_src(source), "pages": pages, **({"image": _src(image)} if image else {})}


def colors(items: Any) -> dict[str, Any]:
    rows = items.items() if isinstance(items, dict) else [(i.get("name", ""), i.get("value")) if isinstance(i, dict) else ("", i) for i in items]
    return {"as": "colors", "items": [{"name": str(n), "value": str(v)} for n, v in rows if v][:48]}


def facts(items: Any) -> dict[str, Any]:
    """``[(label, value)]`` or ``[{label, value}]``; a label is ``{es, en}`` or a pair ``("Importe", "Amount")``."""
    out = []
    for item in items:
        label, value = (item.get("label", ""), item.get("value")) if isinstance(item, dict) else item
        if value in (None, ""):
            continue
        names = label if isinstance(label, dict) else {"es": label[0], "en": label[1]} if isinstance(label, (tuple, list)) else {"es": str(label), "en": str(label)}
        out.append({"label": names, "value": str(value)[:300]})
    return {"as": "facts", "items": out[:MAX_FACTS]}


def link(url: str, title: str = "", *, site: str = "", image: Any = None) -> dict[str, Any]:
    return {"as": "link", "url": str(url), "title": str(title or url), **({"site": site} if site else {}), **({"image": _src(image)} if image else {})}


def place(lat: float, lon: float, label: str = "", *, image: Any = None) -> dict[str, Any]:
    return {"as": "place", "lat": float(lat), "lon": float(lon), "label": str(label or ""), **({"image": _src(image)} if image else {})}


def file(path: Any, type: Optional[str] = None, *, name: Optional[str] = None, title: Optional[str] = None) -> dict[str, Any]:
    """A material that is a local file."""
    full = os.path.abspath(str(path))
    return {"path": full, "type": type, "name": name or os.path.basename(full), "title": title}


def content(value: Any, type: Optional[str] = None, *, title: Optional[str] = None) -> dict[str, Any]:
    return {"text": str(value if value is not None else ""), "type": type, "title": title}


def url(value: Any, *, title: Optional[str] = None) -> dict[str, Any]:
    return {"url": str(value), "type": "link/url", "title": title}


def data(value: Any, type: Optional[str] = None, *, title: Optional[str] = None) -> dict[str, Any]:
    return {"json": value, "type": type, "title": title}


# ---- files looked at -------------------------------------------------------------------------------------------------
_looked: "OrderedDict[tuple, Any]" = OrderedDict()
_look_lock = threading.Lock()


def _once(name: str, path: str, work: Callable[[], Any]) -> Any:
    """``work()`` once per version of the file."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    key = (name, path, info.st_mtime_ns, info.st_size)
    with _look_lock:
        if key in _looked:
            _looked.move_to_end(key)
            return _looked[key]
    try:
        got = work()
    except Exception:  # noqa: BLE001 - a preview goes on without the extra
        got = None
    with _look_lock:
        _looked[key] = got
        while len(_looked) > 256:
            _looked.popitem(last=False)
    return got


def waveform(path: str, buckets: int = 240) -> tuple[Optional[float], list[float]]:
    """``(seconds, peaks)`` of a sound file: WAV by itself, anything else through ffmpeg when it is installed."""
    got = _once("wave", path, lambda: _wav_peaks(path, buckets) or _ffmpeg_peaks(path, buckets))
    return got or (None, [])


def _peaks(samples: Any, buckets: int, top: float) -> list[float]:
    count = len(samples)
    buckets = min(buckets, count)
    out = []
    for i in range(buckets):
        part = samples[i * count // buckets:(i + 1) * count // buckets]
        part = part[::max(1, len(part) // 400)]
        out.append(max((abs(v) for v in part), default=0) / top)
    highest = max(out, default=0) or 1
    return [min(1.0, p / highest) for p in out]


def _wav_peaks(path: str, buckets: int) -> Optional[tuple[float, list[float]]]:
    import array
    import wave
    try:
        with wave.open(path, "rb") as fh:
            width, channels, rate, frames = fh.getsampwidth(), fh.getnchannels(), fh.getframerate(), fh.getnframes()
            if width != 2 or not frames or frames * channels > 120_000_000:
                return None
            samples = array.array("h")
            samples.frombytes(fh.readframes(frames))
    except (wave.Error, EOFError, OSError):
        return None
    if sys.byteorder == "big":
        samples.byteswap()
    return frames / rate, _peaks(samples[::channels], buckets, 32768.0)


def _ffmpeg_peaks(path: str, buckets: int) -> Optional[tuple[float, list[float]]]:
    import array
    import shutil
    import subprocess
    try:
        from .media import bins
        found = bins.find("ffmpeg")
        command = found.command() if found else None
    except Exception:  # noqa: BLE001
        command = None
    exe = shutil.which("ffmpeg")
    command = command or ([exe] if exe else None)
    if not command:
        return None
    from ._process import run_hidden
    done = run_hidden([*command, "-v", "error", "-i", path, "-ac", "1", "-ar", "2000", "-f", "s16le", "-"], stdin=subprocess.DEVNULL,
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    samples = array.array("h")
    samples.frombytes(done.stdout[:len(done.stdout) // 2 * 2])
    return (len(samples) / 2000.0, _peaks(samples, buckets, 32768.0)) if samples else None


def _numpy() -> Any:
    try:
        import numpy
        return numpy
    except Exception:  # noqa: BLE001
        return None


def _stl_triangles(path: str) -> int:
    """The triangles of a binary STL, or 0 when it is not one."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(84)
    count = struct.unpack("<I", head[80:84])[0] if len(head) == 84 else 0
    return count if count and size == 84 + count * 50 else 0


def stl_size(path: str) -> Optional[list[float]]:
    """``[x, y, z]`` of an STL in its own units (millimetres, by custom); None when it cannot be read cheaply."""
    def work() -> Optional[list[float]]:
        count = _stl_triangles(path)
        np = _numpy()
        if count and np is not None:
            raw = np.fromfile(path, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]), offset=84, count=count)
            points = raw["v"].reshape(-1, 3)
            return [float(v) for v in points.max(axis=0) - points.min(axis=0)]
        if count > 400_000:
            return None
        if count:
            with open(path, "rb") as fh:
                fh.seek(84)
                values = [row[3:12] for row in struct.iter_unpack("<12fH", fh.read(count * 50))]
            axes = [[r[i + a] for r in values for i in (0, 3, 6)] for a in range(3)]
        elif os.path.getsize(path) < 30_000_000:
            with open(path, encoding="ascii", errors="ignore") as fh:
                points = [line.split()[1:4] for line in fh if line.lstrip().startswith("vertex")]
            axes = [[float(p[a]) for p in points] for a in range(3)]
        else:
            return None
        return [max(a) - min(a) for a in axes] if axes[0] else None
    return _once("stl_size", path, work)


def light_stl(path: str, max_bytes: int = 6_000_000) -> str:
    """The file itself when it is small; else a copy with fewer triangles (vertices snapped to a grid) in the temporary
    folder. Without numpy, the file itself."""
    np = _numpy()
    if np is None or not os.path.isfile(path) or os.path.getsize(path) <= max_bytes:
        return path

    def work() -> str:
        import tempfile
        count = _stl_triangles(path)
        if not count:
            return path
        kind = np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
        points = np.fromfile(path, dtype=kind, offset=84, count=count)["v"].astype("f4")
        low = points.reshape(-1, 3).min(axis=0)
        span = float((points.reshape(-1, 3).max(axis=0) - low).max()) or 1.0
        kept = points
        for cells in (320, 224, 160, 112, 80, 56, 40):
            grid = np.rint((points - low) / span * cells).astype("i4")
            keys = grid[..., 0].astype("i8") * 1_000_003 + grid[..., 1] * 1009 + grid[..., 2]
            solid = (keys[:, 0] != keys[:, 1]) & (keys[:, 1] != keys[:, 2]) & (keys[:, 0] != keys[:, 2])
            _, first = np.unique(np.sort(keys[solid], axis=1), axis=0, return_index=True)
            kept = (grid[solid][first].astype("f4") / cells * span + low).astype("f4")
            if len(kept) * 50 + 84 <= max_bytes:
                break
        out = np.zeros(len(kept), dtype=kind)
        out["v"] = kept
        normal = np.cross(kept[:, 1] - kept[:, 0], kept[:, 2] - kept[:, 0])
        length = np.linalg.norm(normal, axis=1, keepdims=True)
        out["n"] = np.divide(normal, length, out=np.zeros_like(normal), where=length > 0)
        info = os.stat(path)
        name = hashlib.sha1(f"{path}|{info.st_mtime_ns}|{info.st_size}".encode()).hexdigest()[:20] + ".stl"
        folder = os.path.join(tempfile.gettempdir(), "hoard-previews")
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, name)
        with open(target + ".part", "wb") as fh:
            fh.write(b"light copy".ljust(80, b" ") + struct.pack("<I", len(out)) + out.tobytes())
        try:
            os.replace(target + ".part", target)
        except PermissionError:                 # Windows: somebody is reading the same copy, made by another process
            os.remove(target + ".part")
        return target
    got = _once("light", path, work)
    return got if got and os.path.isfile(got) else path


# ---------------------------------------------------------------------------------------------------------------------
# the three routes
# ---------------------------------------------------------------------------------------------------------------------
def _fold(value: Any) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(value or "").lower()) if not unicodedata.combining(c))


def find_manifest(start: Any = None) -> Optional[str]:
    """The app's ``faustus-plugin.json``: the nearest one above this (vendored) copy, or above ``start``."""
    here = Path(start or __file__).resolve()
    for folder in [here, *here.parents][:7]:
        candidate = folder / "faustus-plugin.json"
        if candidate.is_file():
            return str(candidate)
    return None


@dataclass
class Provider:
    """The app's three functions behind the contract; :meth:`things`, :meth:`preview`, :meth:`material` and
    :meth:`asset` answer ``(status, body)`` for any web framework (``body`` may be ``{"file": path, "type": ...}``)."""
    app: str
    things_fn: Callable[[Query], Any]
    preview_fn: Optional[Callable[[Ref], Any]] = None
    material_fn: Optional[Callable[[Ref, str], Any]] = None
    manifest: Optional[str] = None
    past_fn: Optional[Callable[[Ref, str, str], Any]] = None
    _kinds: dict[str, Any] = field(default_factory=dict)
    _read_at: float = 0.0
    _assets: "OrderedDict[tuple[str, str], str]" = field(default_factory=OrderedDict)

    def kinds(self) -> dict[str, dict[str, Any]]:
        """``{kind: {type, label, formats}}`` of the manifest, read again when the file changes."""
        path = self.manifest = self.manifest or find_manifest()
        if not path:
            return self._kinds
        try:
            when = os.stat(path).st_mtime
            if when != self._read_at:
                with open(path, encoding="utf-8-sig") as fh:
                    self._kinds = {t["kind"]: t for t in read_declaration(json.load(fh))["things"]}
                self._read_at = when
        except (OSError, ValueError):
            pass
        return self._kinds

    @staticmethod
    async def _run(fn: Callable[..., Any], *args: Any) -> Any:
        import asyncio
        if inspect.iscoroutinefunction(fn):
            return await fn(*args)
        got = await asyncio.to_thread(fn, *args)
        return await got if inspect.isawaitable(got) else got

    def _row(self, raw: Any) -> Optional[dict[str, Any]]:
        if not isinstance(raw, dict) or not raw.get("kind") or raw.get("id") in (None, ""):
            return None
        known = self.kinds().get(raw["kind"], {})
        kind = raw.get("type") or known.get("type") or "data"
        updated = iso(raw.get("updated")) or iso(raw.get("created"))
        title = " ".join(str(raw.get("title") or "").split())[:300]
        revision = str(raw.get("revision") or "") or "r-" + hashlib.sha1(f"{raw.get('updated')}|{title}".encode()).hexdigest()[:16]
        project = raw.get("project")
        if isinstance(project, str):
            project = {"uri": project, "title": ""}
        rest = {k: v for k, v in raw.items() if k not in ("id", "file")}
        return {**rest, "uri": raw.get("uri") or uri_of(self.app, raw["kind"], raw["id"]), "type": kind, "title": title or str(raw["id"]),
                "updated": updated, "created": iso(raw.get("created")), "revision": revision,
                **({"touched": iso(raw["touched"])} if raw.get("touched") else {}),
                "summary": " ".join(str(raw.get("summary") or "").split())[:160], "project": project if isinstance(project, dict) else None,
                "formats": list(known.get("formats") or []) if raw.get("formats") is None else [f for f in _list(raw["formats"]) if is_type(f)]}

    async def _rows(self, query: Query) -> list[dict[str, Any]]:
        got = await self._run(self.things_fn, query)
        return [r for r in (self._row(raw) for raw in (got or [])) if r]

    async def one(self, ref: Ref) -> Optional[dict[str, Any]]:
        rows = await self._rows(Query(limit=MAX_THINGS, kinds=[ref.kind], id=ref.id))
        return next((r for r in rows if same_thing(r["uri"], ref.uri)), None)

    async def things(self, params: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            limit = max(1, min(MAX_ALL if params.get("all") == "1" else MAX_THINGS, int(params.get("limit") or DEFAULT_THINGS)))
        except ValueError:
            limit = DEFAULT_THINGS
        head = {"ok": True, "v": VERSION, "app": self.app}
        if params.get("uri"):
            ref = parse_uri(params["uri"])
            if ref is None or ref.app != self.app:
                return 400, {"ok": False, "reason": "bad_uri"}
            row = await self.one(ref)
            return (200, {**head, "things": [row], "more": False}) if row else (404, {"ok": False, "reason": "not_found"})
        since = iso(params.get("since"))
        kinds = [k for k in (params.get("kind") or "").split(",") if k] or None
        types = [t for t in (params.get("type") or "").split(",") if is_type(t)]
        text_ = (params.get("q") or "").strip()[:200]
        when = datetime.fromisoformat(since.replace("Z", "+00:00")) if since else None
        if types:                                                          # a row may say another type than its kind: those are looked at too
            named = [k for k in self.kinds() if kinds is None or k in kinds]
            of_type = [k for k in named if any(_same(self.kinds()[k]["type"], t) for t in types)]
            rows = []
            for some, most in ((of_type, limit + 1), ([k for k in named if k not in of_type], MAX_THINGS)):
                rows += await self._rows(Query(text=text_, since=when, limit=most, kinds=some)) if some else []
            rows = [r for r in rows if any(_same(r["type"], t) for t in types)]
        else:
            rows = await self._rows(Query(text=text_, since=when, limit=limit + 1, kinds=kinds))
        words = _fold(text_).split()
        rows = [r for r in rows if (kinds is None or r["kind"] in kinds) and (not since or (r["updated"] or "") >= since)]
        if words:
            named = [r for r in rows if all(w in _fold(f"{r['title']} {r['summary']}") for w in words)]
            rows = named or ([] if len(rows) > limit else [r for r in rows if r.get("matched")])
        rows.sort(key=lambda r: r["updated"] or "", reverse=True)
        return 200, {**head, "things": rows[:limit], "more": len(rows) > limit}

    async def preview(self, uri: str, revision: str = "", at: str = "", full: bool = False) -> tuple[int, dict[str, Any]]:
        """What the thing looks like; with ``revision`` or ``at`` (a date), what it looked like then, if the app keeps it.
        ``full``: texts and tables whole, to compare them."""
        ref = parse_uri(uri)
        if ref is None or ref.app != self.app:
            return 400, {"ok": False, "reason": "bad_uri"}
        if revision and not at and str((await self.one(ref) or {}).get("revision") or "") == revision:
            revision = ""                                                   # the one of now
        old = revision or at
        got = (await self._run(self.past_fn, ref, revision, at) if self.past_fn else None) if old else await self._run(self.preview_fn, ref) if self.preview_fn else None
        if got is None or got is False:
            return 404, {"ok": False, "reason": "no_version" if old else "not_found"}
        extra = got if isinstance(got, dict) and "blocks" in got else {}
        blocks = extra.get("blocks") if extra else ([got] if isinstance(got, dict) else list(got))
        row = await self.one(ref) or {}
        uri = row.get("uri") or ref.uri
        head = {"revision": row.get("revision"), "summary": row.get("summary") or "", "updated": row.get("updated")}
        if old:                                                             # its files have their own addresses: today's are others
            head = {"revision": str(extra.get("revision") or revision), "summary": str(extra.get("summary") or ""), "updated": iso(extra.get("updated")), "asked": old}
        mark = (f"r~{revision}!" if revision else f"a~{at}!") if old else ""
        return 200, {"ok": True, "v": VERSION, "uri": uri, "title": extra.get("title") or row.get("title") or ref.id,
                     "type": row.get("type") or self.kinds().get(ref.kind, {}).get("type") or "data", **head,
                     "blocks": [self._served(_whole(b, full), uri, f"{mark}{i}") for i, b in enumerate(b for b in blocks or [] if isinstance(b, dict) and b.get("as") in BLOCKS)]}

    def _served(self, node: Any, uri: str, at: str) -> Any:
        """A block with every ``file`` in it replaced by the address that serves it."""
        if isinstance(node, list):
            return [self._served(v, uri, f"{at}.{i}") for i, v in enumerate(node)]
        if not isinstance(node, dict):
            return node
        out = {}
        for key, value in node.items():
            if key == "file":
                self._assets[(uri, at)] = str(value)
                self._assets.move_to_end((uri, at))
                while len(self._assets) > 4000:
                    self._assets.popitem(last=False)
                out["src"] = f"{ASSET_PATH}?uri={quote(uri, safe='')}&n={quote(at, safe='')}"
            elif key in ("poster", "image") and isinstance(value, dict):
                out[key] = self._served(value, uri, f"{at}.{key}").get("src")
            else:
                out[key] = self._served(value, uri, at) if isinstance(value, (dict, list)) and key == "images" else value
        return out

    async def asset(self, uri: str, at: str) -> tuple[int, dict[str, Any]]:
        ref = parse_uri(uri)
        if ref is None:
            return 400, {"ok": False, "reason": "bad_uri"}
        key = (ref.uri, str(at or "0"))
        path = self._assets.get(key)
        if not path or not os.path.isfile(path):
            old = key[1].rpartition("!")[0]                                  # «r~<revision>!0» or «a~<date>!0»: a file of an earlier version
            await self.preview(uri, old[2:] if old.startswith("r~") else "", old[2:] if old.startswith("a~") else "")
            path = self._assets.get(key)
        return (200, {"file": path}) if path and os.path.isfile(path) else (404, {"ok": False, "reason": "not_found"})

    async def material(self, uri: str, wanted: str = "", raw: bool = False) -> tuple[int, dict[str, Any]]:
        ref = parse_uri(uri)
        if ref is None or ref.app != self.app:
            return 400, {"ok": False, "reason": "bad_uri"}
        row = await self.one(ref) or {}                                    # what this very thing comes in, when its row says it
        formats = row["formats"] if row else self.kinds().get(ref.kind, {}).get("formats") or []
        asked = [t for t in (wanted or "").split(",") if is_type(t)]
        if wanted and not asked:
            return 400, {"ok": False, "reason": "bad_type", "formats": formats}
        chosen = next((f for t in asked for f in formats if _same(f, t)), None) or next((f for t in asked for f in formats if fits(f, t)), None) \
            if asked else (formats[0] if formats else None)
        if chosen is None:
            return 406, {"ok": False, "reason": "no_format", "formats": formats}
        got = await self._run(self.material_fn, ref, chosen) if self.material_fn else None
        if got is None or got is False:
            return 404, {"ok": False, "reason": "not_found"}
        if isinstance(got, Path):
            got = file(got)
        elif isinstance(got, str):
            got = url(got) if chosen == "link/url" else content(got)
        title = got.get("title") or row.get("title") or ref.id
        type_ = got.get("type") or chosen
        stem = _NOT_IN_NAMES.sub(" ", str(title)).strip()[:120] or "material"
        name = got.get("name") or f"{stem}.{suffix_of(type_)}"
        out = {"ok": True, "v": VERSION, "uri": ref.uri, "revision": got.get("revision") or row.get("revision"), "type": type_, "title": title,
               "name": name, "src": f"{MATERIAL_PATH}?uri={quote(ref.uri, safe='')}&type={quote(chosen, safe='')}&raw=1"}
        if got.get("path"):
            if not os.path.isfile(got["path"]):
                return 404, {"ok": False, "reason": "not_found", "error": "the exported file is not there"}
            out.update(path=got["path"], bytes=os.path.getsize(got["path"]))
        else:
            out.update({k: got[k] for k in ("text", "url", "json") if got.get(k) is not None})
            body = raw_bytes(out)
            out["bytes"] = len(body)
        return 200, out


def raw_bytes(described: dict[str, Any]) -> bytes:
    """The bytes of a material that is not a file."""
    if described.get("text") is not None:
        return str(described["text"]).encode("utf-8")
    if described.get("url") is not None:
        return str(described["url"]).encode("utf-8")
    return json.dumps(described.get("json"), ensure_ascii=False, default=str).encode("utf-8")


def install_fastapi(app: Any, app_id: str = "", *, things: Callable[[Query], Any], preview: Optional[Callable[[Ref], Any]] = None,
                    material: Optional[Callable[[Ref, str], Any]] = None, manifest: Optional[str] = None,
                    past: Optional[Callable[[Ref, str, str], Any]] = None) -> Provider:
    """Add the routes of the contract to a FastAPI/Starlette app, ahead of any catch-all it registered and behind its
    guard. ``app_id`` defaults to the one given to ``family.configure``. The functions may be plain or ``async``; plain
    ones run in a thread. ``past(ref, revision, at)`` is for an app that keeps earlier versions: what ``preview`` would have
    said at that revision (or at that date; the other one is ""), or None. ``<hoard-compare>`` asks for it."""
    import logging
    from starlette.responses import FileResponse, JSONResponse, Response
    if not app_id:
        from . import family
        app_id = str(family.status().get("app") or "")
    if not app_id:
        raise ValueError("install_fastapi(app, app_id, ...): the app id is required")
    provider = Provider(app_id, things, preview, material, manifest, past)
    log = logging.getLogger("hoard_link.fam_materials")
    headers = {"Cache-Control": "no-store"}

    def guarded(fn: Callable[[Any], Any]) -> Callable[[Any], Any]:
        async def route(request: Any) -> Any:
            try:
                return await fn(request)
            except Exception as exc:  # noqa: BLE001 - one answer for any failure of the app's functions
                log.exception("%s failed", request.url.path)
                return JSONResponse({"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"[:300]}, status_code=500, headers=headers)
        return route

    async def things_route(request: Any) -> Any:
        status, body = await provider.things(dict(request.query_params))
        return JSONResponse(body, status_code=status, headers=headers)

    async def preview_route(request: Any) -> Any:
        q = request.query_params
        status, body = await provider.preview(q.get("uri") or "", q.get("revision") or "", q.get("at") or "", q.get("full") == "1")
        return JSONResponse(body, status_code=status, headers=headers)

    async def asset_route(request: Any) -> Any:
        status, body = await provider.asset(request.query_params.get("uri") or "", request.query_params.get("n") or "0")
        if "file" not in body:
            return JSONResponse(body, status_code=status, headers=headers)
        return FileResponse(body["file"], media_type=mime_of(type_of_file(body["file"])), headers={"Cache-Control": "private, max-age=60"})

    async def material_route(request: Any) -> Any:
        q = request.query_params
        raw = q.get("raw") in ("1", "true")
        status, body = await provider.material(q.get("uri") or "", q.get("type") or "", raw)
        if not raw or not body.get("ok"):
            return JSONResponse(body, status_code=status, headers=headers)
        extra = {**headers, "X-Material-Type": body["type"], "X-Material-Revision": quote(str(body.get("revision") or ""), safe=":-._")}
        if body.get("path"):
            return FileResponse(body["path"], media_type=mime_of(body["type"]), filename=body["name"], headers=extra)
        extra["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(body['name'])}"
        return Response(raw_bytes(body), media_type=mime_of(body["type"]), headers=extra)

    routes = getattr(getattr(app, "router", None), "routes", None)
    before = len(routes) if isinstance(routes, list) else 0
    for path, fn in ((THINGS_PATH, things_route), (PREVIEW_PATH, preview_route), (ASSET_PATH, asset_route), (MATERIAL_PATH, material_route)):
        app.add_route(path, guarded(fn), methods=["GET"], include_in_schema=False)
    if isinstance(routes, list) and len(routes) > before:
        ours = routes[before:]
        del routes[before:]
        routes[0:0] = ours
    return provider


# ---------------------------------------------------------------------------------------------------------------------
# the checker
# ---------------------------------------------------------------------------------------------------------------------
def _fetch(base: str, path: str, token: str, raw: bool = False) -> tuple[Optional[int], Any, float]:
    import urllib.error
    import urllib.request
    request = urllib.request.Request(base.rstrip("/") + path, headers={"Accept": "application/json", **({"Authorization": "Bearer " + token} if token else {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.monotonic()
    try:
        with opener.open(request, timeout=120) as answer:
            status, body = answer.status, answer.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except OSError as exc:
        return None, str(exc), time.monotonic() - started
    took = time.monotonic() - started
    if raw:
        return status, body, took
    try:
        return status, json.loads(body), took
    except ValueError:
        return status, body[:200].decode("utf-8", "replace"), took


def probe(base: str, token: str = "", declaration: Optional[dict[str, Any]] = None, say: Callable[[str], None] = print) -> list[str]:
    """Ask a running app the three routes and return what is wrong. With ``declaration`` its tools are compared too, and
    every declared kind that has a thing is previewed and exported in each of its formats."""
    bad: list[str] = []
    if declaration is not None:
        status, body, _ = _fetch(base, "/api/agent/tools", token)
        tools = body.get("tools") if isinstance(body, dict) else body if isinstance(body, list) else None
        bad += check_tools(declaration, tools) if isinstance(tools, list) else [f"/api/agent/tools answered {status}"]
    status, body, took = _fetch(base, THINGS_PATH + "?limit=200", token)
    if status != 200 or not isinstance(body, dict) or not body.get("ok"):
        return bad + [f"{THINGS_PATH} answered {status}: {str(body)[:200]}"]
    rows = body.get("things") or []
    say(f"things: {len(rows)} in {took * 1000:.0f} ms")
    if took > 0.4:
        bad.append(f"{THINGS_PATH} took {took * 1000:.0f} ms (200 at most)")
    by_kind: dict[str, dict[str, Any]] = {}
    for row in rows:
        ref = parse_uri(row.get("uri"))
        for key in ("uri", "kind", "type", "title", "revision"):
            if not row.get(key):
                bad.append(f"a thing without {key}: {str(row)[:160]}")
        if not is_type(row.get("type")):
            bad.append(f"{row.get('uri')}: type {row.get('type')!r} is not in the vocabulary")
        if ref is None or ref.kind != row.get("kind"):
            bad.append(f"{row.get('uri')}: the address and the kind do not match")
        if not row.get("updated"):
            bad.append(f"{row.get('uri')}: no date")
        by_kind.setdefault(str(row.get("kind")), row)
    if declaration is not None:
        for known in declaration["things"]:
            if known["kind"] not in by_kind:
                status, body, _ = _fetch(base, f"{THINGS_PATH}?limit=1&kind={quote(known['kind'])}", token)
                found = body.get("things") if isinstance(body, dict) else None
                if found:
                    by_kind[known["kind"]] = found[0]
                else:
                    say(f"  {known['kind']}: nothing to look at")
        for kind in set(by_kind) - {t["kind"] for t in declaration["things"]}:
            bad.append(f"{kind}: the app lists it and the manifest does not declare it")
    for kind, row in by_kind.items():
        where = quote(row["uri"], safe="")
        status, one, _ = _fetch(base, f"{THINGS_PATH}?uri={where}", token)
        if status != 200 or not isinstance(one, dict) or one["things"][0].get("revision") != row.get("revision"):
            bad.append(f"{row['uri']}: asked by its address it answers {status} or another revision")
        status, view, took = _fetch(base, f"{PREVIEW_PATH}?uri={where}", token)
        blocks = view.get("blocks") if isinstance(view, dict) else None
        if status != 200 or not blocks:
            bad.append(f"{row['uri']}: preview answered {status} with no blocks")
        for block in blocks or []:
            sources = [block.get("src"), block.get("image"), block.get("poster"), *(i.get("src") for i in block.get("images") or [])]
            for src in [s for s in sources if isinstance(s, str) and s.startswith("/")][:3]:
                got, content_, _ = _fetch(base, src, token, raw=True)
                if got != 200 or not content_:
                    bad.append(f"{row['uri']}: {src} answered {got}")
        say(f"  {kind}: preview {'+'.join(b['as'] for b in blocks or []) or '-'} in {took * 1000:.0f} ms")
        for fmt in row.get("formats") or []:
            status, made, took = _fetch(base, f"{MATERIAL_PATH}?uri={where}&type={quote(fmt, safe='')}", token)
            fine = status == 200 and isinstance(made, dict) and made.get("ok") and any(made.get(k) is not None for k in ("path", "text", "url", "json"))
            say(f"    {fmt}: {'ok, ' + str(made.get('bytes')) + ' bytes' if fine else status} in {took * 1000:.0f} ms")
            if not fine:
                bad.append(f"{row['uri']}: material {fmt} answered {status}: {str(made)[:200]}")
    return bad


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="fam_materials", description="Check a materials declaration, or a running app against it.")
    parser.add_argument("action", choices=("check", "probe"))
    parser.add_argument("target", help="faustus-plugin.json, or the app's address")
    parser.add_argument("--manifest", help="with probe: the manifest to compare (default: the nearest one)")
    parser.add_argument("--token", default="", help="with probe: the token, or the file that holds it")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    manifest = args.target if args.action == "check" else args.manifest or find_manifest(os.getcwd()) or find_manifest()
    declaration = None
    if manifest:
        with open(manifest, encoding="utf-8-sig") as fh:
            declaration = read_declaration(json.load(fh))
        print(f"{manifest}: {len(declaration['things'])} things, {len(declaration['accepts'])} accepts, {len(declaration['delivers'])} delivers")
    bad = list(declaration["errors"]) if declaration else []
    if declaration is not None and not declaration["declared"]:
        bad.append("x-family.materials is missing")
    for warning in (declaration or {}).get("warnings", []):
        print("warning:", warning)
    if args.action == "probe":
        token = args.token
        if token and os.path.isfile(token):
            with open(token, encoding="utf-8-sig") as fh:
                token = fh.read().strip()
        bad += probe(args.target, token, declaration if declaration and declaration["declared"] else None)
    for line in bad:
        print("error:", line)
    print("ok" if not bad else f"{len(bad)} to fix")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
