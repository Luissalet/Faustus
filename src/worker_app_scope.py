"""App arguments and receipts for a dedicated production worker."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from src.worker_vitruvius_scope import WorkerVitruvius

# Keep this a literal: the Hub reads the catalog without importing the application.
_SUPPORTED = {
    "nightingale": {
        "data_ingest": ({"path", "name"}, {"action", "kind"}),
        "data_query": ({"dataset", "sql"}, {"limit"}),
        "data_export": ({"dataset", "path"}, {"format", "mode", "sheet_name", "totals", "extra_sheets", "lang"}),
        "data_export_undo": ({"token"}, set()),
        "data_undo": ({"dataset"}, set()),
    },
    "writer": {
        "wh_document_new": ({"text"}, set()),
        "wh_document_open": ({"path"}, set()),
        "wh_document_import": ({"html"}, {"sessionId"}),
        "wh_document_text": ({"sessionId"}, set()),
        "wh_document_close": ({"sessionId"}, set()),
        "wh_document_save": ({"sessionId", "path"}, set()),
        "wh_document_save_new": ({"sessionId", "path"}, set()),
        "wh_document_save_undo": ({"token"}, set()),
    },
    "vitruvius": {
        "app_project_create": ({"name"},
                               {"template", "description", "accent", "fields", "items", "lang", "description_es", "files",
                                "include_files"}),
        "app_project_get": ({"id"}, {"revision", "include_files"}),
        "app_project_update": ({"id", "files", "expected_revision"}, set()),
        "app_project_edit_source": ({"id", "vsrc", "tag", "expected_revision", "change"},
                                    {"lang", "target", "include_files"}),
        "app_project_canvas_edit": ({"id", "vsrc", "tag", "expected_revision", "change"},
                                    {"path", "operation", "expected_count", "root_font_px", "lang"}),
        "app_project_preview": ({"id"}, {"revision", "operation"}),
        "app_project_selection": ({"id"}, {"revision", "clips"}),
        "app_project_canvas_view": ({"id"}, {"scope", "max_chars"}),
        "app_project_canvas_act": ({"id", "action"}, {"args", "target"}),
        "app_project_comments": ({"id"}, {"status"}),
        "app_project_undo": ({"id", "expected_revision", "expected_updated_ts"}, {"revision"}),
        "app_project_render": ({"id"}, {"revision", "widths", "detail"}),
        "page_check": ({"render_id"}, {"timeout_s", "label", "criteria", "before", "kept", "snapshot_only"}),
        "app_project_archive": ({"id", "expected_revision", "confirm"}, {"expected_updated_ts", "operation", "lang"}),
        "design_brief": ({"subject"}, {"vibe", "product_type", "platform", "mode", "knobs", "use_model"}),
        "tokens_get": ({"id"}, {"format"}),
        "design_lint": ({"render_id"}, {"tokens_id", "packs", "engines"}),
        "design_critique": ({"render_id"}, {"focus", "use_vision", "tokens_id", "waivers", "clean_review"}),
    },
}
# Markup a worker may give its own document: structure and emphasis, no media, scripts, styles or file references.
_HTML_TAGS = {
    "h1", "h2", "h3", "h4", "h5", "h6", "p", "br", "hr", "ul", "ol", "li", "blockquote", "pre", "code",
    "strong", "b", "em", "i", "u", "s", "sub", "sup", "a", "table", "caption", "thead", "tbody", "tfoot",
    "tr", "th", "td",
}
_HTML_ATTRIBUTES = {"th": {"colspan", "rowspan"}, "td": {"colspan", "rowspan"}, "ol": {"start"}, "a": {"href"}}
# Numbers a table cell or a list may ask for, and the size of the whole fragment: a worker cannot ask Writer for a
# table or a list of any size.
_HTML_LIMITS = {"colspan": (1, 50), "rowspan": (1, 50), "start": (0, 10_000)}
_HTML_MAX_BYTES = 512 * 1024
_DOCUMENT_SESSION_DENIAL = ('Use an active document session belonging to this worker in "sessionId". '
                            '/ Indica en "sessionId" una sesión de documento activa de este trabajador.')
_QUERY_DATASET_DENIAL = ('Use a dataset you ingested in this task in "dataset". '
                         '/ Indica en "dataset" un conjunto de datos que hayas ingerido en esta tarea.')


def check_argument_keys(fields, required, optional=frozenset()):
    unexpected = fields.keys() - required - optional
    missing = required - fields.keys()
    errors = []
    if unexpected:
        names = ", ".join(json.dumps(key, ensure_ascii=False) for key in sorted(unexpected))
        en, es = ("Unexpected argument", "Sobra el argumento") if len(unexpected) == 1 else (
            "Unexpected arguments", "Sobran los argumentos")
        errors.append(f"{en} {names}. / {es} {names}.")
    if missing:
        names = ", ".join(json.dumps(key, ensure_ascii=False) for key in sorted(missing))
        en, es = ("Missing argument", "Falta el argumento") if len(missing) == 1 else (
            "Missing arguments", "Faltan los argumentos")
        errors.append(f"{en} {names}. / {es} {names}.")
    if errors:
        raise ValueError(" ".join(errors))


class _Markup(HTMLParser):
    """Collects what an HTML fragment uses outside the allowed tags and attributes."""

    def __init__(self):
        super().__init__()
        self.refused = []
        self.out_of_range = []

    def handle_starttag(self, tag, attrs):
        if tag not in _HTML_TAGS:
            self.refused.append(f"<{tag}>")
            return
        for name, value in attrs:
            value = (value or "").strip()
            allowed = name in _HTML_ATTRIBUTES.get(tag, ())
            if allowed and name == "href":
                allowed = bool(re.fullmatch(r"(https?://|mailto:|#)[^\s\x00-\x1f]*", value, re.I))
            elif allowed:
                allowed = value.isascii() and value.isdigit()
                if allowed:
                    low, high = _HTML_LIMITS[name]
                    if len(value) > 12 or not low <= int(value) <= high:
                        self.out_of_range.append(f"<{tag} {name}> ({low}-{high})")
                        continue
            if not allowed:
                self.refused.append(f"<{tag} {name}>")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_decl(self, decl):
        self.refused.append("<!" + decl.split(None, 1)[0] + ">" if decl.split() else "<!>")

    def unknown_decl(self, data):
        self.refused.append("<![…]]>")

    def handle_pi(self, data):
        self.refused.append("<?" + data.split(None, 1)[0] + ">" if data.split() else "<?>")


@dataclass
class WorkerApps:
    tools: dict[str, frozenset[str]]
    namespace: str
    documents: set[str] = field(default_factory=set)
    export_undo: set[str] = field(default_factory=set)
    document_undo: dict[str, str] = field(default_factory=dict)
    ingested_datasets: dict[str, int] = field(default_factory=dict)
    vitruvius: WorkerVitruvius = field(default_factory=WorkerVitruvius)

    @classmethod
    def from_launch(cls, raw, workspace):
        if not isinstance(raw, dict):
            raise ValueError('Declare app tools as an object in "apps". '
                             '/ Declara en "apps" un objeto con las herramientas por aplicación.')
        for app, tools in raw.items():
            if app not in _SUPPORTED:
                supported = ", ".join(sorted(_SUPPORTED))
                raise ValueError(
                    f"Unsupported app {app!r} with tools {tools!r}. Supported apps: {supported}. / "
                    f"Aplicación {app!r} no admitida con las herramientas {tools!r}. "
                    f"Aplicaciones admitidas: {supported}."
                )
            supported = ", ".join(sorted(_SUPPORTED[app]))
            if not isinstance(tools, list) or not tools:
                raise ValueError(
                    f"Declare a non-empty list of tools for {app!r}. Supported tools: {supported}. / "
                    f"Declara una lista de herramientas no vacía para {app!r}. Herramientas admitidas: {supported}."
                )
            rejected = ", ".join(repr(tool) for tool in tools if not isinstance(tool, str) or tool not in _SUPPORTED[app])
            if rejected:
                raise ValueError(
                    f"Unsupported tools for {app!r}: {rejected}. Supported tools: {supported}. / "
                    f"Herramientas no admitidas para {app!r}: {rejected}. Herramientas admitidas: {supported}."
                )
        namespace = "job_" + hashlib.sha256(str(workspace).encode()).hexdigest()[:16] + "_"
        return cls({app: frozenset(tools) for app, tools in raw.items()}, namespace)

    def __bool__(self):
        return bool(self.tools)

    @staticmethod
    def _file(scope, raw, suffixes, *, write=False):
        # Some app tools expand pasted environment variables. Forward only
        # literal canonical paths with no syntax another process may reinterpret.
        if (not isinstance(raw, str) or raw.strip() != raw or any(char in raw for char in "$%")
                or not Path(raw).is_absolute()):
            raise ValueError('Use an absolute file path in "path" without environment variables or surrounding spaces. '
                             '/ Indica en "path" una ruta absoluta sin variables de entorno ni espacios en los extremos.')
        try:
            path = Path(scope.resolve(raw, write=write))
        except ValueError as exc:
            reason = str(exc).replace(' / ', ' / "path": ', 1)
            raise ValueError(f'"path": {reason}') from exc
        if path.suffix.lower() not in suffixes:
            extensions = ", ".join(sorted(suffixes))
            raise ValueError(f'Use one of these file extensions in "path": {extensions}. '
                             f'/ Usa en "path" una de estas extensiones: {extensions}.')
        if write and path.is_dir():
            raise ValueError('"path" points to a directory. Use a file path. '
                             '/ "path" apunta a una carpeta. Indica la ruta de un fichero.')
        if not write and not path.is_file():
            raise ValueError('"path" must point to an existing file. / "path" debe apuntar a un fichero existente.')
        return str(path)

    def _dataset(self, value, argument="dataset"):
        if not isinstance(value, str):
            raise ValueError(f'Use a dataset name in "{argument}". / Indica un nombre de conjunto de datos en "{argument}".')
        alias = value.removeprefix(self.namespace)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", alias) or "__" in alias or alias.endswith("_"):
            raise ValueError(f'Use a valid dataset name in "{argument}", such as "my_data". '
                             f'/ Indica un nombre de conjunto de datos válido en "{argument}", como "mis_datos".')
        return self.namespace + alias

    def arguments(self, scope, fields, *, dispatch=False):
        check_argument_keys(fields, {"app", "tool", "arguments"}, {"reason"})
        app, tool, args = (fields[key] for key in ("app", "tool", "arguments"))
        reason = fields.get("reason", "")
        if not isinstance(app, str) or app not in self.tools:
            raise ValueError('Use a declared "app". / Usa una aplicación declarada en "app".')
        if not isinstance(tool, str) or tool not in self.tools[app]:
            raise ValueError('Use a declared "tool" for this app. / Usa una herramienta declarada en "tool" para esta aplicación.')
        if not isinstance(args, dict) or not isinstance(reason, str):
            raise ValueError('Give an object in "arguments" and optional text in "reason". '
                             '/ Indica un objeto en "arguments" y, si procede, texto en "reason".')
        check_argument_keys(args, *_SUPPORTED[app][tool])
        space, task, _, agent = scope.production
        if app == "nightingale":
            prepared = self._table(scope, tool, args)
        elif app == "writer":
            prepared = self._document(scope, tool, args)
        else:
            prepared = self.vitruvius.prepare(tool, args, agent, dispatch=dispatch)
        attribution = f"Agora {space} #{task}: {agent} / Ágora {space} #{task}: {agent}"
        return {"app": app, "tool": tool, "arguments": prepared,
                "reason": (attribution + (" - " + reason.strip() if reason.strip() else ""))[:300]}

    def _table(self, scope, tool, args):
        if tool == "data_ingest":
            if args.get("action", "ingest") != "ingest" or args.get("kind", "file") != "file":
                raise ValueError('Use "action": "ingest" and "kind": "file". '
                                 '/ Usa "ingest" en "action" y "file" en "kind".')
            return {"kind": "file", "path": self._file(scope, args["path"], {".csv", ".tsv"}),
                    "name": self._dataset(args["name"], "name")}
        if tool == "data_query":
            return self._query(args)
        if tool == "data_export":
            fmt, mode = args.get("format", "xlsx"), args.get("mode", "flat")
            if mode not in ("flat", "sheets") or fmt not in ("xlsx", "csv", "parquet", "json"):
                raise ValueError('Use "mode": "flat" or "sheets" and a "format" of xlsx, csv, parquet or json. '
                                 '/ Usa "flat" o "sheets" en "mode" y xlsx, csv, parquet o json en "format".')
            prepared = {"dataset": self._dataset(args["dataset"]), "format": fmt, "mode": mode,
                        "path": self._file(scope, args["path"], {"." + fmt}, write=True)}
            if "lang" in args:
                if args["lang"] not in ("es", "en"):
                    raise ValueError('Use "es" or "en" in "lang". / Usa "es" o "en" en "lang".')
                prepared["lang"] = args["lang"]
            sheet_keys = args.keys() & {"sheet_name", "totals", "extra_sheets"}
            if mode == "flat":
                if sheet_keys:
                    names = ", ".join(json.dumps(key) for key in sorted(sheet_keys))
                    raise ValueError(f'{names} need "mode": "sheets". / {names} requieren "sheets" en "mode".')
                return prepared
            if fmt != "xlsx":
                raise ValueError('"mode": "sheets" writes a new workbook: use "format": "xlsx". '
                                 '/ "sheets" escribe un libro nuevo: usa "xlsx" en "format".')
            return {**prepared, **self._sheets(args)}
        if tool == "data_undo":
            return {"dataset": self._dataset(args["dataset"])}
        if isinstance(args["token"], str) and args["token"] in self.export_undo:
            return args
        raise ValueError('Use the undo "token" returned to this worker by the data export. '
                         '/ Indica en "token" el identificador de deshacer que recibió este trabajador al exportar.')

    def _query(self, args):
        dataset, sql = args["dataset"], args["sql"]
        if type(dataset) not in (str, int):
            raise ValueError(_QUERY_DATASET_DENIAL)
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError('Give a SQL statement in "sql". / Indica una consulta SQL en "sql".')
        limit = args.get("limit", 200)
        if type(limit) is not int or not 1 <= limit <= 5000:
            raise ValueError('Use a whole number from 1 to 5000 in "limit". '
                             '/ Usa un número entero del 1 al 5000 en "limit".')
        for name, dataset_id in self.ingested_datasets.items():
            selectors = (name, name.removeprefix(self.namespace), str(dataset_id))
            if str(dataset) in selectors:
                # An older app expects a string and rejects the object. The
                # worker's SQL must never reach the app in unscoped form.
                return {"sql": {"dataset_id": dataset_id, "name": name, "statement": sql}, "limit": limit}
        raise ValueError(_QUERY_DATASET_DENIAL)

    def _sheets(self, args):
        """The sheet options of a "sheets" export; every dataset is one of this worker's own."""
        out = {}
        if "sheet_name" in args:
            out["sheet_name"] = self._sheet_text(args["sheet_name"], "sheet_name")
        if "totals" in args:
            out["totals"] = self._flag(args["totals"], "totals")
        if "extra_sheets" in args:
            items = args["extra_sheets"]
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ValueError('Give a list of objects in "extra_sheets". '
                                 '/ Indica una lista de objetos en "extra_sheets".')
            extra = []
            for item in items:
                check_argument_keys(item, {"dataset"}, {"version", "sheet_name", "totals"})
                entry = {"dataset": self._dataset(item["dataset"])}
                if "version" in item:
                    version = item["version"]
                    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
                        raise ValueError('Use a whole number from 0 in "version". '
                                         '/ Usa un número entero desde 0 en "version".')
                    entry["version"] = version
                if "sheet_name" in item:
                    entry["sheet_name"] = self._sheet_text(item["sheet_name"], "sheet_name")
                if "totals" in item:
                    entry["totals"] = self._flag(item["totals"], "totals")
                extra.append(entry)
            out["extra_sheets"] = extra
        return out

    @staticmethod
    def _sheet_text(value, key):
        if not isinstance(value, str):
            raise ValueError(f'Use text in "{key}". / Usa texto en "{key}".')
        return value

    @staticmethod
    def _flag(value, key):
        if not isinstance(value, bool):
            raise ValueError(f'Use true or false in "{key}". / Usa true o false en "{key}".')
        return value

    def _import(self, args):
        html = args["html"]
        if not isinstance(html, str) or not html.strip():
            raise ValueError('Use HTML text in "html". / Usa texto HTML en "html".')
        if "sessionId" in args and (not isinstance(args["sessionId"], str) or args["sessionId"] not in self.documents):
            raise ValueError(_DOCUMENT_SESSION_DENIAL)
        if len(html.encode("utf-8", "replace")) > _HTML_MAX_BYTES:
            raise ValueError(f'The "html" is over the limit of {_HTML_MAX_BYTES // 1024} KB. '
                             f'/ El "html" supera el límite de {_HTML_MAX_BYTES // 1024} KB.')
        markup = _Markup()
        markup.feed(html)
        markup.close()
        if markup.refused:
            names = ", ".join(dict.fromkeys(markup.refused))
            raise ValueError(f'The "html" uses {names}, which a worker cannot give its document. Use headings, '
                             f'paragraphs, lists, tables, emphasis and http(s) links only. / El "html" usa {names}, '
                             f'que un trabajador no puede dar a su documento. Usa solo títulos, párrafos, listas, '
                             f'tablas, énfasis y enlaces http(s).')
        if markup.out_of_range:
            names = ", ".join(dict.fromkeys(markup.out_of_range))
            raise ValueError(f'The "html" has a value outside the allowed range: {names}. '
                             f'/ El "html" tiene un valor fuera del rango permitido: {names}.')
        return args

    def _document(self, scope, tool, args):
        if tool == "wh_document_new":
            if not isinstance(args["text"], str):
                raise ValueError('Use a string in "text". / Usa texto en "text".')
            return args
        if tool == "wh_document_open":
            return {"path": self._file(scope, args["path"], {".docx"})}
        if tool == "wh_document_import":
            return self._import(args)
        if tool == "wh_document_save_undo":
            token = args["token"]
            path = self.document_undo.get(token) if isinstance(token, str) else None
            if path is not None and self._file(scope, path, {".docx"}, write=True) == path:
                return args
            raise ValueError('Use the undo "token" returned to this worker when it saved a new document. '
                             '/ Indica en "token" el identificador de deshacer que recibió al guardar un documento nuevo.')
        session = args["sessionId"]
        if not isinstance(session, str) or session not in self.documents:
            raise ValueError(_DOCUMENT_SESSION_DENIAL)
        if tool in ("wh_document_text", "wh_document_close"):
            return args
        path = self._file(scope, args["path"], {".docx"}, write=True)
        if Path(path).exists():
            raise ValueError('The file in "path" already exists. Use a different filename. '
                             '/ El fichero de "path" ya existe. Usa otro nombre.')
        return {**args, "path": path}

    def observe(self, call, result) -> bool:
        """Update app scope and report a successful native reply."""
        exit_code = result.get("exit_code")
        if exit_code != 0:
            if exit_code == 1 and call.get("app") == "vitruvius" and call.get("tool") == "app_project_create":
                self._observe_project_create_error(result)
            return False
        data = result.get("structured_content")
        if data is None:
            try:
                data = json.loads(result.get("stdout", ""))
            except (TypeError, ValueError):
                return False
        while isinstance(data, dict) and any(key in data for key in ("reply", "result")):
            if data.get("ok") is False:
                return False
            data = data.get("reply", data.get("result"))
        if not isinstance(data, dict) or data.get("ok") is False:
            return False
        tool = call["tool"]
        if call.get("app") == "vitruvius":
            self.vitruvius.observe(tool, call["arguments"], data)
            return True
        if tool == "data_ingest":
            name = call["arguments"]["name"]
            dataset_id = data.get("id")
            if data.get("name") == name and type(dataset_id) is int and dataset_id > 0:
                self.ingested_datasets[name] = dataset_id
        if tool in ("wh_document_new", "wh_document_open", "wh_document_import") and isinstance(session := data.get("sessionId"), str):
            self.documents.add(session)
        if tool == "wh_document_close":
            self.documents.discard(call["arguments"]["sessionId"])
        if tool == "wh_document_save_new" and isinstance(undo := data.get("undo"), dict):
            if undo.get("tool") == "wh_document_save_undo" and isinstance(undo.get("arguments"), dict):
                if isinstance(token := undo["arguments"].get("token"), str):
                    self.document_undo[token] = call["arguments"]["path"]
        if tool == "wh_document_save_undo" and data.get("undone") is True:
            self.document_undo.pop(call["arguments"]["token"], None)
        if tool == "data_export" and isinstance(undo := data.get("undo"), dict):
            if undo.get("tool") == "data_export_undo" and isinstance(undo.get("arguments"), dict):
                if isinstance(token := undo["arguments"].get("token"), str):
                    self.export_undo.add(token)
        if tool == "data_export_undo":
            self.export_undo.discard(call["arguments"]["token"])
        return True

    def _observe_project_create_error(self, result):
        if result.get("outcome_unknown") or result.get("submission_unknown"):
            return
        data = result.get("structured_content")
        if data is None:
            try:
                data = json.loads(result.get("stderr", ""))
            except (TypeError, ValueError):
                return
        if isinstance(data, dict) and "reply" in data:
            if data.get("outcome_unknown") or data.get("submission_unknown"):
                return
            data = data["reply"]
        if isinstance(data, dict):
            self.vitruvius.observe_create_error(data)
