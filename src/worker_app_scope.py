"""App arguments and receipts for a dedicated production worker."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

_SUPPORTED = {
    "nightingale": {"data_ingest", "data_export", "data_export_undo", "data_undo"},
    "writer": {"wh_document_new", "wh_document_save", "wh_document_save_new",
               "wh_document_open", "wh_document_text", "wh_document_close", "wh_document_save_undo"},
}
_INVALID = "Use an app and tool declared for this task, with scoped arguments. / Usa una aplicación y una herramienta declaradas para la tarea, con argumentos dentro del ámbito."


@dataclass
class WorkerApps:
    tools: dict[str, frozenset[str]]
    namespace: str
    documents: set[str] = field(default_factory=set)
    export_undo: set[str] = field(default_factory=set)
    document_undo: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_launch(cls, raw, workspace):
        if (not isinstance(raw, dict) or any(
                app not in _SUPPORTED or not isinstance(tools, list) or not tools
                or any(not isinstance(tool, str) or tool not in _SUPPORTED[app] for tool in tools)
                for app, tools in raw.items())):
            raise ValueError(_INVALID)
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
            raise ValueError(_INVALID)
        path = Path(scope.resolve(raw, write=write))
        if path.suffix.lower() not in suffixes or (path.is_dir() if write else not path.is_file()):
            raise ValueError(_INVALID)
        return str(path)

    def _dataset(self, value):
        if not isinstance(value, str):
            raise ValueError(_INVALID)
        alias = value.removeprefix(self.namespace)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", alias) or "__" in alias or alias.endswith("_"):
            raise ValueError(_INVALID)
        return self.namespace + alias

    def arguments(self, scope, fields):
        app, tool, args = (fields.get(key) for key in ("app", "tool", "arguments"))
        reason = fields.get("reason", "")
        if (fields.keys() - {"app", "tool", "arguments", "reason"} or not isinstance(app, str)
                or not isinstance(tool, str) or tool not in self.tools.get(app, ())
                or not isinstance(args, dict) or not isinstance(reason, str)):
            raise ValueError(_INVALID)
        if app == "nightingale":
            prepared = self._table(scope, tool, args)
        else:
            prepared = self._document(scope, tool, args)
        space, task, _, agent = scope.production
        attribution = f"Agora {space} #{task}: {agent} / Ágora {space} #{task}: {agent}"
        return {"app": app, "tool": tool, "arguments": prepared,
                "reason": (attribution + (" - " + reason.strip() if reason.strip() else ""))[:300]}

    def _table(self, scope, tool, args):
        if tool == "data_ingest":
            if (args.keys() - {"action", "kind", "path", "name"} or args.get("action", "ingest") != "ingest"
                    or args.get("kind", "file") != "file"):
                raise ValueError(_INVALID)
            return {"kind": "file", "path": self._file(scope, args.get("path"), {".csv", ".tsv"}),
                    "name": self._dataset(args.get("name"))}
        if tool == "data_export":
            fmt = args.get("format", "xlsx")
            if (args.keys() - {"dataset", "format", "path", "mode"} or args.get("mode", "flat") != "flat"
                    or fmt not in ("xlsx", "csv", "parquet", "json")):
                raise ValueError(_INVALID)
            return {"dataset": self._dataset(args.get("dataset")), "format": fmt, "mode": "flat",
                    "path": self._file(scope, args.get("path"), {"." + fmt}, write=True)}
        if tool == "data_undo" and args.keys() == {"dataset"}:
            return {"dataset": self._dataset(args["dataset"])}
        if tool == "data_export_undo" and args.keys() == {"token"}:
            if isinstance(args["token"], str) and args["token"] in self.export_undo:
                return args
        raise ValueError(_INVALID)

    def _document(self, scope, tool, args):
        if tool == "wh_document_new" and args.keys() == {"text"} and isinstance(args["text"], str):
            return args
        if tool == "wh_document_open" and args.keys() == {"path"}:
            return {"path": self._file(scope, args["path"], {".docx"})}
        if tool == "wh_document_save_undo" and args.keys() == {"token"}:
            token = args["token"]
            path = self.document_undo.get(token) if isinstance(token, str) else None
            if path is not None and self._file(scope, path, {".docx"}, write=True) == path:
                return args
            raise ValueError(_INVALID)
        session = args.get("sessionId")
        if not isinstance(session, str) or session not in self.documents:
            raise ValueError(_INVALID)
        if tool in ("wh_document_text", "wh_document_close") and args.keys() == {"sessionId"}:
            return args
        if tool in ("wh_document_save", "wh_document_save_new") and args.keys() == {"sessionId", "path"}:
            path = self._file(scope, args["path"], {".docx"}, write=True)
            if not Path(path).exists():
                return {**args, "path": path}
        raise ValueError(_INVALID)

    def observe(self, call, result):
        """Only grant identifiers returned by a successful native app call."""
        if result.get("exit_code") != 0:
            return
        data = result.get("structured_content")
        if data is None:
            try:
                data = json.loads(result.get("stdout", ""))
            except (TypeError, ValueError):
                return
        while isinstance(data, dict) and any(key in data for key in ("reply", "result")):
            if data.get("ok") is False:
                return
            data = data.get("reply", data.get("result"))
        if not isinstance(data, dict) or data.get("ok") is False:
            return
        tool = call["tool"]
        if tool in ("wh_document_new", "wh_document_open") and isinstance(session := data.get("sessionId"), str):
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
