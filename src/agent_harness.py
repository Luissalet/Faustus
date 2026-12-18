"""agent_harness.py — reliability harness for the Agent loop.

The model's prose is a *claim*; the tool trace is the *evidence*. A turn only
counts as verified when the two agree. This module is the single place that
knows how to:

  * keep a per-turn ledger of tool executions (what ran, whether it succeeded,
    which paths it touched, which paths it *observed* in outputs);
  * detect mutation claims ("I've added…", "he modificado…") in a text-only
    round and check them against the ledger;
  * detect paths the model mentions that exist neither on disk nor in any tool
    output this turn (fabricated filesystem);
  * detect "I will now do X" announcements that end the turn without a call
    (multilingual — the built-in supervisor regex only knew English);
  * build the structured error a file tool returns for an unknown path (root +
    real suggestions) so the model recovers by discovering instead of guessing;
  * summarize the *real* working-tree change (git status/diff) at the end;
  * produce the compact tool-use policy injected for local models.

Everything here is dependency-free (stdlib only) and defensive: a harness
failure must never break a chat turn, so callers wrap it in try/except and the
helpers themselves swallow filesystem/git errors.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import os
from collections import OrderedDict
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.research_citations import detect_language as _detect_language
from src.process_hidden import run_hidden

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tool classification
# ---------------------------------------------------------------------------

# Tools whose success IS evidence that files changed on disk.
FILE_MUTATION_TOOLS = frozenset({"write_file", "edit_file", "apply_patch"})
_APPROVAL_WAIT_FLAGS = ("approval_required", "requires_approval", "needs_approval")
_NONEXECUTION_FLAGS = ("blocked", "refused") + _APPROVAL_WAIT_FLAGS
# A path whose edit is only provable by looking at it: markup and styles
# anywhere, scripts only where they are served to a browser. `src/editor/x.py`
# is not UI; `static/editor/viewport2d.js` is.
UI_PATH_RE = re.compile(
    r"(?:\.(?:html?|css|s?css|less|jsx|tsx|vue|svelte)$)"
    r"|(?:(?:^|/)(?:static|templates|public|assets)/.*\.(?:m?js|ts|svg)$)"
    r"|(?:^\.faustus/ui_smoke\.json$)",
    re.I,
)
# The user is talking about what the page LOOKS like. Word-bounded on purpose:
# "visualize the data" and "Visual Studio" are not layout work.
UI_INTENT_RE = re.compile(
    r"\b(?:browser|navegador|viewport|canvas|thumbnails?|miniaturas?|drag|arrastr\w*|"
    r"visualmente|layout|maquetaci[oó]n|editor\s*2d|capas?|css|estilos?)\b",
    re.I,
)
UI_VERIFY_TODO_RE = re.compile(
    r"verif|browser|screenshot|navegador|captura",
    re.I,
)
# Tools whose success means somebody LOOKED at the page. Navigating alone is
# not looking — the model must snapshot, screenshot or evaluate after it.
BROWSER_EVIDENCE_MARKERS = (
    "browser_snapshot",
    "browser_take_screenshot",
    "browser_screenshot",
    "browser_evaluate",
)
# Shell tools: only evidence when the command itself looks mutating (see below).
SHELL_TOOLS = frozenset({"bash", "python", "powershell"})
# A file a shell command can run as a check (TurnLedger.edited_verifiers).
_VERIFIER_SCRIPT_RE = re.compile(r"\.(?:py|js|mjs|cjs|ts|sh|ps1|bat|cmd|rb)$")
# Non-file side effects (documents, notes, mail…) — evidence for "I did X" claims
# that are not about repo files.
OTHER_EFFECT_TOOLS = frozenset({
    "create_document", "update_document", "edit_document", "manage_documents",
    "manage_notes", "manage_calendar", "manage_tasks", "manage_memory",
    "send_email", "reply_to_email", "delete_email", "archive_email",
    "mark_email_read", "unsubscribe_email", "bulk_email",
    "mcp__email__send_email", "mcp__email__reply_to_email",
    "mcp__email__delete_email", "mcp__email__archive_email",
    "generate_image", "edit_image", "manage_session", "create_session",
    "manage_endpoints", "manage_mcp", "manage_webhooks", "manage_tokens",
    "manage_settings", "manage_skills", "manage_contact",
    # Typed project mutations are effects too.  Without these entries the
    # harness could reject a truthful "added to project objectives" receipt as
    # unsupported even though the dedicated tool had succeeded.
    "project_objectives", "manage_project_context",
    # The screen: a theme, a panel, a toggle, the model. Live (01-10): after
    # a successful `set_theme forest` the reply «He puesto el tema forest»
    # was rejected as claims_without_mutation.
    "ui_control",
    "coordination_heartbeat", "coordination_add", "coordination_claim",
    "coordination_checkpoint", "coordination_post", "coordination_submit",
    "coordination_review", "coordination_done", "coordination_lock", "coordination_unlock",
    # The whiteboard and the spreadsheet beside the chat: a successful call changes what the person sees.
    "pizarra_create", "pizarra_edit", "pizarra_arrange", "sheet_create", "sheet_write",
})
# MCP tools (plugins, connectors) are only known here by name, so the verb in
# the tool's own name decides whether a successful call is evidence for an
# "I added / saved / created X" answer. Seen live: a turn whose only tool calls
# were `models_add_root` + `models_stats` on a plugin ended with "la carpeta
# está añadida" and was rejected twice as claims_without_mutation — two extra
# rounds of the 27B to re-say a true sentence. Read-only names (`*_search`,
# `*_stats`, `get_*`, `list_*`…) stay "read" so a fabricated claim after a
# lookup is still caught.
MCP_EFFECT_VERBS = frozenset({
    "add", "create", "set", "upsert", "update", "delete", "remove", "save", "tag", "untag",
    "send", "write", "put", "post", "patch", "insert", "move", "rename", "archive", "restore",
    "reply", "register", "assign", "schedule", "cancel", "clear", "reset", "enable", "disable",
    "apply", "run", "execute", "submit", "publish", "sync", "connect", "disconnect", "install",
    "uninstall", "import", "export", "index", "reindex", "rescan", "scan", "record", "start",
    "stop", "log", "mark", "toggle", "note", "capture", "transcribe", "generate", "build",
    "edit", "append", "attach", "detach", "merge", "split", "convert", "watch", "unwatch",
    "review", "grade", "rate", "complete", "finish", "resolve", "pause", "resume", "suspend",
    "unsuspend", "pin", "unpin", "favorite", "unfavorite", "read_mark",
})


#: Tools whose arguments carry text written into a file or document.
_TEXT_WRITING_TOOLS = frozenset({
    "write_file", "edit_file", "apply_patch", "create_document", "update_document", "edit_document",
})
_WRITTEN_TEXT_CAP = 200_000


def mcp_tool_looks_mutating(tool: str) -> bool:
    """`mcp__<server>__<name>` whose <name> carries a mutating verb."""
    parts = str(tool or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp":
        return False
    words = set(re.split(r"[^a-z0-9]+", parts[2].lower()))
    return bool(words & MCP_EFFECT_VERBS)


# Tools whose OUTPUT grounds paths: anything they print exists (or existed).
DISCOVERY_TOOLS = frozenset({
    "ls", "glob", "grep", "read_file", "get_workspace", "project_context",
    "bash", "python", "powershell",
    "coordination_poll", "coordination_detail", "coordination_task", "coordination_board",
})

# Shell commands that plausibly change the filesystem/repo.
_MUTATING_SHELL_RE = re.compile(
    r"(?:^|[\s;&|(])(?:rm|mv|cp|mkdir|rmdir|touch|tee|sed\s+-i|perl\s+-p?i|"
    r"git\s+(?:add|commit|checkout|switch|restore|reset|rm|mv|apply|am|merge|rebase|stash(?!\s+(?:list|show)\b)|cherry-pick|revert|clean)|"
    r"npm\s+(?:install|i|ci|uninstall|update|run)|pnpm|yarn|pip3?\s+(?:install|uninstall)|"
    r"python3?\s+(?:-m\s+pip|setup\.py)|make\b|cargo\s+(?:build|add|install)|go\s+(?:build|mod|install)|"
    r"chmod|chown|ln\s|patch\b|truncate|dd\s|"
    r"Set-Content|Add-Content|Out-File|New-Item|Remove-Item|Move-Item|Copy-Item|Rename-Item)"
    # A redirection, but never the `>` of an arrow: `grep -rn "old -> new" x.py`
    # and `rg "foo=>bar"` are read-only (and quoted text is stripped below).
    r"|(?:(?<![-=])>>?\s*(?!/dev/null\b)[\w./\\~-]+)",
    re.IGNORECASE,
)


def _strip_quoted(command: str) -> str:
    """Blank out single/double-quoted runs so text *inside an argument* cannot
    look like a redirection or a mutating verb (`grep -rn "rm -rf" docs/`).
    Backslash escapes are honoured inside double quotes only (POSIX), and never
    outside them — a bare backslash is a Windows path separator, not an escape."""
    out: List[str] = []
    quote = ""
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# A sentence that offers or asks, rather than reports: "¿quieres que guarde
# X?", "dime si quieres que cree X", "si quieres, puedo exportarlo a X",
# "want me to save it as X?", "I can write X if you like".
_OFFER_SENTENCE_RE = re.compile(
    r"\b(?:si\s+(?:quieres|lo\s+deseas|prefieres|te\s+(?:parece|viene\s+bien|sirve))|dime\s+si|"
    r"(?:quieres|prefieres|te\s+parece)\s+que|puedo|podr[ií]a(?:mos)?|podemos|te\s+(?:lo\s+|la\s+)?"
    r"(?:guardo|genero|creo|preparo|exporto)|want\s+me\s+to|if\s+you\s+(?:want|like|prefer|need)|"
    r"I\s+(?:can|could)|shall\s+I|should\s+I|let\s+me\s+know\s+if|would\s+you\s+like)\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?¿¡])\s+|\n+")


def _only_offered(body: str, path: str) -> bool:
    """Every sentence that names `path` offers or asks about it."""
    name = str(path or "").replace("\\", "/").rsplit("/", 1)[-1]
    if not name:
        return False
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(body or "") if name in s.replace("\\", "/")]
    return bool(sentences) and all(_OFFER_SENTENCE_RE.search(s) for s in sentences)


# `make test`, `npm run lint`, `yarn check`: a project's own test-like targets
# run checks, they do not change the tree (`make` alone, `make install` and
# `npm run build` still count).
_TEST_TARGET_RE = re.compile(
    r"(?:^|(?<=[\s;&|(]))(?:make|npm\s+run|pnpm(?:\s+run)?|yarn(?:\s+run)?)\s+"
    r"(?:test|tests|check|lint|verify)\b[\w:.-]*",
    re.IGNORECASE,
)


def shell_command_looks_mutating(command: str) -> bool:
    stripped = _TEST_TARGET_RE.sub(" ", _strip_quoted(command or ""))
    return bool(_MUTATING_SHELL_RE.search(stripped))


def split_shell_parts(command: str, pipes: bool = False) -> Optional[List[str]]:
    """The parts of a command line chained with `&&`, `||`, `;` or a new line
    (and `|` when `pipes`), cut only where the operator stands outside quotes
    and is not escaped. None when the quoting does not close: the line cannot
    be told apart, and the caller keeps to what it knows about the whole."""
    text = command or ""
    parts: List[str] = []
    start = index = 0
    quote = ""
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char == "\\" and index + 1 < len(text):
            index += 2
            continue
        elif char in "\"'":
            quote = char
        else:
            width = 0
            if text.startswith("&&", index) or text.startswith("||", index):
                width = 2
            elif char in ";\n" or (pipes and char == "|"):
                width = 1
            if width:
                parts.append(text[start:index])
                index += width
                start = index
                continue
        index += 1
    if quote:
        return None
    parts.append(text[start:])
    return [p for p in parts if p.strip()]


def mutating_shell_parts(command: str) -> Optional[List[str]]:
    """The parts of a chained command that change something, when it has
    several parts and they can be told apart; None otherwise (the whole
    command is then all that is known). A file one part only reads is not
    changed because another part of the same line removes a cache."""
    parts = split_shell_parts(command)
    if parts is None or len(parts) < 2:
        return None
    hot = [p for p in parts if shell_command_looks_mutating(p)]
    return hot or None


# The `python` tool runs Python, not a shell line: `if u > 100:` is a
# comparison, not a redirection into a file named "100". Seen live: a data
# analysis that only read ventas.csv was recorded as having mutated it (the
# comparison matched the redirection pattern and every path the code named
# became a "mutated" path), while the chart it really saved was not. Python
# code is read with `ast` instead: a write is a call that writes a file.
# Methods that write their first argument (or `path=`/`fname=`…) on any object.
_PY_DATA_WRITES = frozenset({
    "to_csv", "to_excel", "to_json", "to_parquet", "to_feather", "to_html", "to_markdown",
    "to_pickle", "to_latex", "to_xml", "to_stata", "to_hdf", "savefig", "imsave", "savetxt",
    "savez", "savez_compressed", "save",
})
# os./shutil. functions: the destination is the last argument for the two-path
# ones, the first for the rest. `"a".replace(...)` and `lst.remove(x)` are not
# file operations, so the receiver must be the module.
_PY_FS_TWO_PATH = frozenset({"rename", "replace", "copy", "copyfile", "copy2", "copytree", "move"})
_PY_FS_ONE_PATH = frozenset({"remove", "unlink", "makedirs", "mkdir", "rmdir", "rmtree", "removedirs"})
# pathlib: Path("x").write_text(...) — the path is the receiver.
_PY_PATH_WRITES = frozenset({"write_text", "write_bytes", "touch"})
_PY_PATH_OPS = frozenset({"unlink", "mkdir", "rmdir", "rename", "replace"})
_PY_WRITE_MODE = re.compile(r"[wax+]")


def _python_code_of(content: str) -> str:
    raw = (content or "").strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return raw
        if isinstance(data, dict):
            for key in ("code", "command", "script", "source"):
                if isinstance(data.get(key), str):
                    return data[key]
    return raw


def python_written_paths(content: str) -> Optional[Tuple[bool, List[str]]]:
    """(writes_something, literal paths written) for python tool code, or None
    when the code does not parse. A write whose target is not a literal (a
    variable bound more than once, an f-string) counts as a write with no
    path: the ledger cannot say which file it was."""
    import ast

    try:
        tree = ast.parse(_python_code_of(content))
    except (SyntaxError, ValueError):
        return None
    stores: Dict[str, int] = {}
    literals: Dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            stores[node.id] = stores.get(node.id, 0) + 1
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
                and stores.get(node.targets[0].id) == 1):
            literals[node.targets[0].id] = node.value.value

    def literal(arg: Any) -> Optional[str]:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.Name):
            return literals.get(arg.id)
        return None

    writes, paths = False, []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
        target: Any = None
        if name == "open":
            mode = node.args[1] if len(node.args) > 1 else next(
                (k.value for k in node.keywords if k.arg == "mode"), None)
            mode_text = literal(mode) if mode is not None else "r"
            if mode_text is not None and not _PY_WRITE_MODE.search(mode_text):
                continue
            target = node.args[0] if node.args else None
        elif name in _PY_DATA_WRITES and isinstance(func, ast.Attribute):
            target = node.args[0] if node.args else next(
                (k.value for k in node.keywords
                 if k.arg in ("path", "fname", "path_or_buf", "excel_writer", "file", "filename")), None)
            if target is None:
                continue
        elif (name in _PY_FS_TWO_PATH | _PY_FS_ONE_PATH and isinstance(func, ast.Attribute)
              and isinstance(func.value, ast.Name) and func.value.id in ("os", "shutil")):
            if not node.args:
                continue
            target = node.args[-1] if name in _PY_FS_TWO_PATH else node.args[0]
        elif name in _PY_PATH_WRITES | _PY_PATH_OPS and isinstance(func, ast.Attribute):
            recv = func.value
            is_path = (isinstance(recv, ast.Call) and isinstance(recv.func, (ast.Name, ast.Attribute))
                       and (getattr(recv.func, "id", None) or getattr(recv.func, "attr", None)) in ("Path", "PurePath"))
            if name in _PY_PATH_OPS and not is_path:
                continue
            if name in ("rename", "replace"):
                target = node.args[0] if node.args else None
            else:
                target = recv.args[0] if is_path and recv.args else None
        else:
            continue
        writes = True
        text = literal(target) if target is not None else None
        if text and text not in paths:
            paths.append(text)
    return writes, paths


def tool_looks_mutating(tool: str, content: str) -> bool:
    """Whether a shell-like tool call plausibly changes files."""
    if tool == "python":
        found = python_written_paths(content)
        if found is not None:
            return found[0]
    return shell_command_looks_mutating(content)


# Written-file hints _MUTATING_SHELL_RE cannot see: a script body that opens a
# file for writing. Used only to STAY SILENT about a path, never to claim one
# was changed — `kind` stays "shell", so this is not mutation evidence.
_SHELL_WRITE_HINT_RE = re.compile(
    r"(?:\bopen\s*\(|\.write(?:lines|_text|_bytes)?\s*\(|\bwriteFile|\bfs\.write|"
    r"\bshutil\.|\bjson\.dump|\byaml\.(?:dump|safe_dump)|\bto_csv|\bto_excel|\bsavefig|"
    r"\bPath\s*\([^)]*\)\s*\.write|\bcreate_file|\bmakedirs|\bmkdir\s*\()",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Claim detection (Spanish + English)
# ---------------------------------------------------------------------------

_ES_PP = (
    r"(?:cread[oa]s?|añadid[oa]s?|agregad[oa]s?|modificad[oa]s?|actualizad[oa]s?|"
    r"implementad[oa]s?|eliminad[oa]s?|borrad[oa]s?|cambiad[oa]s?|editad[oa]s?|"
    r"escrit[oa]s?|corregid[oa]s?|arreglad[oa]s?|aplicad[oa]s?|movid[oa]s?|"
    r"renombrad[oa]s?|refactorizad[oa]s?|integrad[oa]s?|completad[oa]s?|"
    r"terminad[oa]s?|finalizad[oa]s?|solucionad[oa]s?|reparad[oa]s?|"
    r"configurad[oa]s?|instalad[oa]s?|guardad[oa]s?|list[oa]s?)"
)
_EN_PP = (
    r"(?:created|added|modified|updated|implemented|removed|deleted|changed|"
    r"edited|written|wrote|fixed|applied|moved|renamed|refactored|integrated|"
    r"completed|finished|resolved|repaired|configured|installed|saved|patched|"
    r"inserted|replaced|adjusted|extended|wired(?:\s+up)?|hooked(?:\s+up)?)"
)

# A reply that is nothing but "Done." / "Hecho." — a completion claim with no
# content. Counted as a mutation claim only when the model did *nothing* this
# turn (see TurnLedger.check_completion): after real tool work it is a report.
_BARE_DONE_ES = re.compile(r"^\s*(?:hecho|listo|completado|terminado)[.!]?\s*$", re.IGNORECASE | re.MULTILINE)
_BARE_DONE_EN = re.compile(r"^\s*(?:done|all\s+set|completed|finished)[.!]?\s*$", re.IGNORECASE | re.MULTILINE)
BARE_DONE_PATTERNS = (_BARE_DONE_ES, _BARE_DONE_EN)

# "está escrito / queda guardado" states what something IS. It is a claim of
# work only when the thing is the subject of the sentence ("el fichero está
# modificado"), not inside a relative or conditional clause about something
# else: "responder sobre lo que de verdad está escrito" (the user's
# manuscript) was rejected twice as a fabricated edit, live, and cost the
# turn two extra rounds and a minute.
_ES_STATE_CLAIM_RE = re.compile(
    r"\b(?:ya\s+)?(?:está|están|queda|quedan|ha\s+quedado|han\s+quedado)\s+(?:ya\s+)?(?:completamente\s+|totalmente\s+)?" + _ES_PP,
    re.IGNORECASE,
)
_ES_PASSIVE_CLAIM_RE = re.compile(r"\bse\s+(?:ha|han)\s+" + _ES_PP, re.IGNORECASE)
_RELATIVE_OR_CONDITIONAL_BEFORE_RE = re.compile(
    r"\b(?:lo\s+que|que|donde|cuando|si|aunque|mientras)\s+(?:[\wáéíóúñ]+\s+){0,3}$",
    re.IGNORECASE,
)

# "Todo está listo" / "the task is now ready": a bare readiness claim that
# names no specific action (contrast "he creado utils.py"). Grouped with the
# other _GENERIC_READY patterns below so a verification-only turn (nothing
# mutated, on purpose) can be told apart from a fabricated "I changed X".
_ES_GENERIC_READY_RE = re.compile(
    r"\b(?:todo|la\s+funcionalidad|la\s+implementación|el\s+código|la\s+tarea)\s+(?:ya\s+)?(?:está|queda)\s+"
    r"(?:completamente\s+|totalmente\s+)?(?:list[oa]|implementad[oa]|integrad[oa]|hech[oa]|completad[oa]|terminad[oa])",
    re.IGNORECASE,
)
_EN_STATE_READY_RE = re.compile(
    r"\b(?:is|are)\s+now\s+(?:fully\s+|completely\s+)?(?:implemented|complete|done|ready|in\s+place|integrated|working|fixed|updated)\b",
    re.IGNORECASE,
)
_EN_GENERIC_READY_RE = re.compile(
    r"\b(?:the\s+)?(?:implementation|feature|changes?|fix|task|work)\s+(?:is|are)\s+(?:now\s+)?(?:complete|done|ready|finished|in\s+place)\b",
    re.IGNORECASE,
)

MUTATION_CLAIM_PATTERNS: List[re.Pattern] = [
    # Spanish — perfect / preterite / passive / "está listo"
    re.compile(r"\b(?:he|hemos)\s+" + _ES_PP, re.IGNORECASE),
    _ES_STATE_CLAIM_RE,
    _ES_PASSIVE_CLAIM_RE,
    re.compile(r"\b(?:creé|añadí|agregué|modifiqué|actualicé|implementé|eliminé|borré|cambié|edité|escribí|corregí|arreglé|apliqué|moví|renombré|refactoricé|integré|completé|terminé|finalicé|solucioné|reparé|configuré|instalé|guardé)\b", re.IGNORECASE),
    re.compile(r"\b(?:los\s+)?cambios\s+(?:han\s+sido\s+|fueron\s+|están\s+)?" + _ES_PP, re.IGNORECASE),
    _ES_GENERIC_READY_RE,
    _BARE_DONE_ES,
    # Record-keeping claims a plugin turn makes in the present or perfect:
    # "te la marco como otra vez", "la he marcado como difícil", "le he
    # puesto nota de bien", "lo apunto". Seen live: a model quizzing the
    # user said "te la marco como otra vez" and called no tool at all. The
    # object clitic is required so "el marco de 226 mm" (a frame) and a
    # person called Marco stay out.
    # Present tense only with "como/en/con" after it ("te la marco como otra
    # vez", "lo apunto en tu mazo"): "contesta cuando quieras y la califico"
    # is a promise, not a claim — seen live as a false rejection.
    re.compile(r"\b(?:te\s+)?(?:la|lo|las|los)\s+(?:marco|marcamos|apunto|apuntamos|anoto|anotamos|registro|registramos)\s+(?:como|en|con)\b", re.IGNORECASE),
    re.compile(r"\b(?:te\s+)?(?:la|lo|las|los|le|les)\s+(?:he|hemos)\s+(?:marcad[oa]s?|apuntad[oa]s?|anotad[oa]s?|registrad[oa]s?|calificad[oa]s?)\b", re.IGNORECASE),
    re.compile(r"\b(?:le\s+|les\s+)?(?:he\s+|hemos\s+)?(?:puesto|pongo|ponemos)\s+(?:una\s+|la\s+)?nota\b", re.IGNORECASE),
    re.compile(r"\bI(?:'ve|\s+have)?\s+(?:just\s+|now\s+)?(?:marked|graded|logged|recorded|noted)\s+(?:it|that|this|the\s+card|the\s+answer)\b", re.IGNORECASE),
    # English
    re.compile(r"\bI(?:'ve|\s+have)\s+(?:now\s+|also\s+|successfully\s+|just\s+)?" + _EN_PP, re.IGNORECASE),
    re.compile(r"\bI\s+(?:then\s+|also\s+|now\s+)?" + r"(?:created|added|modified|updated|implemented|removed|deleted|changed|edited|wrote|fixed|applied|moved|renamed|refactored|integrated|completed|finished|patched|inserted|replaced|saved|exported|generated|stored)\b", re.IGNORECASE),
    re.compile(r"\b(?:has|have)\s+been\s+(?:successfully\s+)?" + _EN_PP, re.IGNORECASE),
    _EN_STATE_READY_RE,
    _EN_GENERIC_READY_RE,
    _BARE_DONE_EN,
    re.compile(r"^\s*(?:[-*•]\s*)?(?:✅|✓|☑|\[x\])\s+\S", re.MULTILINE),
    re.compile(r"^\s*(?:[-*•]\s*)?(?:Added|Created|Modified|Updated|Implemented|Removed|Deleted|Fixed|Wired|Hooked)\b", re.MULTILINE),
    re.compile(r"^\s*(?:[-*•]\s*)?(?:Añadid[oa]|Cread[oa]|Modificad[oa]|Actualizad[oa]|Implementad[oa]|Eliminad[oa]|Corregid[oa]|Añadí|Creé|Modifiqué|Actualicé|Implementé|Eliminé)\b", re.MULTILINE),
]

# The subset of MUTATION_CLAIM_PATTERNS above that assert a bare state of
# readiness ("está listo", "is now complete") without naming any specific
# creation/change — as opposed to "he creado X" / "I have added X", which
# name what was supposedly done and stay rejected regardless of the tracker.
# check_completion() lets THESE through on a turn with zero mutations when
# the plan tracker or this turn's own test run already backs "no changes
# needed" — see TurnLedger._no_change_verified.
_GENERIC_READY_CLAIM_PATTERNS = frozenset({
    _ES_STATE_CLAIM_RE, _ES_GENERIC_READY_RE, _EN_STATE_READY_RE, _EN_GENERIC_READY_RE,
})
_ACTION_CLAIM_PATTERNS: List[re.Pattern] = [
    p for p in MUTATION_CLAIM_PATTERNS
    if p not in _GENERIC_READY_CLAIM_PATTERNS and p not in BARE_DONE_PATTERNS
]

# Phrases that announce an action the model then never performs. Matched
# against the END of a text-only round (the classic "I'll start by editing
# X:" stall). English + Spanish.
INTENT_PATTERNS: List[re.Pattern] = [
    re.compile(
        r"\b(?:let\s+me|i(?:'ll|\s+will|\s+am\s+going\s+to|'m\s+going\s+to)|"
        r"i\s+(?:need|should|must|have)\s+to|we\s+(?:need|should|must)\s+to|"
        r"(?:first|next|now|then),?\s+i(?:'ll|\s+will)|let'?s\s+(?:start|begin|first|now)|"
        r"going\s+to|i\s+will\s+now)\s+"
        r"(?:start|begin|check|investigate|look|see|read|open|fetch|inspect|verify|"
        r"diagnose|examine|debug|run|call|create|write|edit|modify|update|add|remove|"
        r"delete|implement|fix|change|apply|patch|search|find|list|locate|explore|"
        r"review|test|install|build|refactor|proceed|continue|make|use|generate|"
        r"tail|grab|pull|view|query|try)\b[^\n]{0,200}",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:voy\s+a|vamos\s+a|procedo\s+a|paso\s+a|empiezo\s+(?:a|por|con)|"
        r"comienzo\s+(?:a|por|con)|comenzaré|empezaré|comencemos|empecemos|"
        r"(?:primero|ahora|luego|después|a\s+continuación|seguidamente),?\s+"
        r"(?:voy|vamos|procedo|paso|empiezo|comienzo|necesito|debo|tengo\s+que|hay\s+que|"
        r"crearé|modificaré|actualizaré|añadiré|agregaré|revisaré|leeré|buscaré|"
        r"implementaré|editaré|ejecutaré|comprobaré|verificaré)|"
        r"necesito\s+(?:revisar|leer|ver|buscar|comprobar|verificar|modificar|crear|"
        r"editar|actualizar|ejecutar|examinar|inspeccionar|localizar|encontrar|abrir|añadir|agregar|implementar)|"
        r"debo\s+(?:revisar|leer|ver|buscar|comprobar|modificar|crear|editar|actualizar|ejecutar)|"
        r"tengo\s+que\s+(?:revisar|leer|ver|buscar|comprobar|modificar|crear|editar|actualizar|ejecutar)|"
        r"déjame|permíteme|dejadme)\b[^\n]{0,200}",
        re.IGNORECASE,
    ),
    # An action claimed to be IN PROGRESS at the end of a text-only round —
    # "el comando se está ejecutando, esperaré a que termine", "the tests are
    # running now, I'll wait" — is an announcement too: nothing was started.
    # Seen live (ronda 6) on a worker told to run a 120 s command: 0 tools,
    # "done", and the coordinator repeated the fiction to the user.
    re.compile(
        r"\b(?:se\s+(?:está|están)\s+(?:ejecutando|corriendo|procesando|instalando|compilando|generando)|"
        r"(?:estoy|estamos)\s+(?:ejecutando|corriendo|lanzando|creando|escribiendo|editando|modificando|"
        r"instalando|compilando|generando|procesando|leyendo|buscando|comprobando|verificando)|"
        r"(?:está|están|queda|quedan)\s+en\s+(?:marcha|ejecución|curso|proceso)|"
        r"(?:esperaré|espero|esperamos|aguardo|aguardaré)\s+(?:a\s+)?(?:que\s+)?(?:termine|acabe|finalice|complete|se\s+complete)|"
        r"esperando\s+(?:a\s+)?(?:que\s+)?(?:termine|acabe|finalice)|"
        r"(?:is|are)\s+(?:now\s+|currently\s+|still\s+)?(?:running|executing|being\s+executed|in\s+progress|underway)|"
        r"i(?:'m|\s+am)\s+(?:now\s+|currently\s+)?(?:running|executing|launching|creating|writing|editing|"
        r"modifying|installing|compiling|generating|processing|reading|checking|verifying)|"
        r"(?:i(?:'ll|\s+will)\s+)?wait(?:ing)?\s+for\s+(?:it|the\s+\w+)\s+to\s+(?:finish|complete|end))\b[^\n]{0,200}",
        re.IGNORECASE,
    ),
]

# Question to the user → the turn legitimately ends without tools.
# A permission-to-continue question is NOT this: that is a stall, see
# find_permission_stall(). The `$` is end-of-string (no MULTILINE).
_QUESTION_TAIL_RE = re.compile(r"[?¿][\s*_`\"')\]]*$")

# Asking the user for a green light instead of doing the next work. Seen
# live: a coding turn that had already been told to Continue ended with
# "Say the word and I'll continue" / "the question is still open" about a
# pre-existing test, and the harness let it because `_QUESTION_TAIL_RE`
# treats a trailing `?` as a legitimate stop. ask_user is the only valid
# way to stop for a decision; a rhetorical question in prose is not.
_PERMISSION_STALL_RES: Tuple[re.Pattern, ...] = (
    re.compile(r"\bsay the word\b", re.IGNORECASE),
    re.compile(r"\bwhenever you want(?:\s+it)?\b", re.IGNORECASE),
    re.compile(r"\bwaiting on your (?:call|go-ahead|green light|ok|okay|word)\b", re.IGNORECASE),
    re.compile(
        r"\b(?:should I|shall I|do you want me to)\s+"
        r"(?:continue|proceed|keep going|start|go on)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bready for (?:task|step|the next)\b.{0,60}\bwhenever\b", re.IGNORECASE),
    re.compile(r"\blet me know (?:if|when) you want\b", re.IGNORECASE),
    re.compile(
        r"\bthe question (?:you should be asking|is still (?:open|worth asking)|still worth asking)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bdime y (?:contin[uú]o|sigo)\b", re.IGNORECASE),
    re.compile(r"\bav[ií]same y (?:contin[uú]o|sigo)\b", re.IGNORECASE),
    # Seen live after lookup_tools exposed list_links: the model asked whether
    # it should consult the library the user had explicitly asked it to read.
    re.compile(r"\bte gustar[ií]a hacer eso\b", re.IGNORECASE),
    re.compile(r"\b(?:quieres|te gustar[ií]a) que (?:lo |la )?(?:consulte|busque|revise|lea|mire)\b", re.IGNORECASE),
    re.compile(r"\bla pregunta (?:sigue abierta|sigue mereciendo|que deber[ií]as)\b", re.IGNORECASE),
)

# "No puedo saber en cuántas GPUs estoy corriendo", "I can't tell how many
# GPUs I'm running on", "no sé si estoy ejecutando la versión buena": the
# progressive is inside a negation or an indirect question about STATE, not
# an action announced and never taken. Seen live (ronda 6): a one-line
# answer cost a second round at 0.7 tok/s because "estoy corriendo" matched.
_NEGATED_LEAD_RE = re.compile(
    r"(?:\b(?:no|nunca|jamás|tampoco|ni)\s+(?:\w+\s+){0,3}$)|"
    r"(?:\b(?:cu[aá]nt[oa]s?|d[oó]nde|qu[eé]|cu[aá]l(?:es)?|si|por\s+qu[eé])\s+(?:\w+\s+){0,4}$)|"
    r"(?:\b(?:can'?t|cannot|can\s+not|don'?t|doesn'?t|won'?t|not|never|unable\s+to|no\s+way\s+to)\s+(?:\w+\s+){0,4}$)|"
    r"(?:\b(?:how\s+many|how\s+much|where|whether|which|what|why|if)\s+(?:\w+\s+){0,4}$)",
    re.IGNORECASE,
)


def _negated_or_indirect(text: str, at: int) -> bool:
    """True when the phrase starting at `at` sits inside a negation or an
    indirect question in the same sentence ("no puedo saber en cuántas GPUs
    estoy corriendo") — a statement about state, not an announced action."""
    sentence_start = max(
        (text.rfind(ch, 0, at) + 1 for ch in ".;!?\n"), default=0,
    )
    lead = text[sentence_start:at]
    return bool(_NEGATED_LEAD_RE.search(lead))

# Path-like tokens. Requires a known source/config extension so prose like
# "v1.2" or "e.g." is not treated as a file. Directory prefixes optional.
_PATH_EXTS = (
    "vue|jsx?|tsx?|mjs|cjs|py|pyi|css|scss|sass|less|html?|json|jsonc|md|mdx|"
    r"ya?ml|toml|ini|cfg|conf|env|txt|rst|go|rs|java|kt|kts|swift|cs|cpp|cc|c|h|hpp|"
    r"rb|php|sh|bash|zsh|ps1|psm1|bat|cmd|sql|graphql|gql|proto|xml|svg|lock|"
    r"dockerfile|makefile|gradle|properties|csv|ipynb|dart|lua|r|m|mm|ex|exs|erl|"
    r"hs|scala|clj|cljs|elm|vim|tf|tfvars|hcl|nix|zig|v|sol|wasm|"
    r"pdf|docx?|pptx?|xlsx?|odt|ods|odp|png|jpe?g|gif|webp|bmp|tiff?|"
    r"mp3|wav|mp4|mov|webm|zip|bin"
)
PATH_TOKEN_RE = re.compile(
    r"(?<![\w@:/\\.-])"                                   # not glued to a URL/word
    r"((?:\.{0,2}[\w@.-]+[/\\])*"                          # optional dir segments
    # Choose the first letter/underscore once. Two overlapping greedy runs
    # tried every possible letter split when a long token had no extension.
    r"(?:(?![A-Za-z_])[\w@.-])*[A-Za-z_][\w@.-]*\.(?:" + _PATH_EXTS + r")(?!\w))"
    r"(?![\w/\\.-]*(?:://|@))",
    re.IGNORECASE,
)
_PATH_STOPWORDS = {
    "e.g.", "i.e.", "etc.", "vs.", "node.js", "next.js", "vue.js", "react.js",
    "express.js", "three.js", "d3.js", "chart.js", "socket.io", "asp.net", "nuxt.js",
}
_IGNORED_DIRS = {
    ".git", "node_modules", "venv", ".venv", "env", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", ".next", ".nuxt", "target",
    ".idea", ".vscode", "coverage", ".tox", ".cache", "site-packages",
    ".faustus", ".odysseus",
}
_INDEX_MAX_FILES = 60000
_INDEX_TTL_S = 20.0


# Letters that settle Spanish on their own. Kept in front of the shared
# detector below, which weighs ñ/¿/¡ but not the five accented vowels: a note
# in the reader's language is worth more here than a tie-break is to a score.
_SPANISH_LETTERS = ("¿", "¡", "ñ", "á", "é", "í", "ó", "ú")


def detect_language(text: str) -> str:
    """Which of ES/EN to word a user-facing harness note in.

    The same question ``research_citations`` answers for a report, done there
    over six languages and weighted by how much each stopword actually settles;
    the ones this module does not write notes in collapse to English.
    """
    if any(ch in (text or "").lower() for ch in _SPANISH_LETTERS):
        return "es"
    return "es" if _detect_language(text) == "es" else "en"


# A mutation claim only counts when it is about something technical: a
# file/path, code, a UI element, a command… "He creado un personaje" in a
# story, or "hemos terminado la reunión", must never trip the harness.
_TECH_CONTEXT_RE = re.compile(
    r"(?:`[^`\n]+`|"
    r"\b(?:file|files|path|folder|directory|repo|code|function|method|class|component|"
    r"button|route|endpoint|api|test|tests|suite|parser|regression|script|module|import|variable|config|schema|"
    r"migration|css|html|js|javascript|typescript|python|json|yaml|markdown|readme|"
    r"stylesheet|handler|listener|hook|template|query|database|table|column|commit|patch|diff|"
    r"implementation|feature|fix|bug|changes?|update|refactor|logic|frontend|backend|server|client|"
    r"page|view|menu|form|layout|style|styles|counter|element|dom|ui|"
    r"fichero|ficheros|archivo|archivos|ruta|rutas|carpeta|directorio|c[oó]digo|funci[oó]n|"
    r"funciones|m[eé]todo|clase|componente|bot[oó]n|botones|tarjeta|tarjetas|endpoint|"
    r"pruebas?|script|m[oó]dulo|variable|configuraci[oó]n|esquema|migraci[oó]n|estilos?|"
    r"plantilla|consulta|base\s+de\s+datos|tabla|columna|parche|cambios?|implementaci[oó]n|"
    r"l[oó]gica|interfaz|frontend|backend|servidor|cliente|p[aá]gina|vista|men[uú]|formulario|"
    # what the user's own apps (plugins) hold: a claim about these is a claim
    # about a record the assistant could only have changed through a tool
    r"mazos?|nota|otra\s+vez|dif[ií]cil|recordatorios?|enlaces?|gastos?|movimientos?|contactos?|"
    r"fichas?|repaso|calificaci[oó]n|deck|decks?|card|cards|reminders?|bookmarks?|expenses?|listing|"
    r"[aá]gora|coordination|checkpoint)\b)",
    re.IGNORECASE,
)


# "I have completed the review / He terminado el análisis": finishing an
# investigation is not a change. Applied to completion-type verbs only.
_COMPLETION_VERB_RE = re.compile(
    r"\b(?:completed|finished|resolved|done|complet[ae]d[oa]s?|terminad[oa]s?|finalizad[oa]s?|"
    r"complet[eé]|termin[eé]|finalic[eé]|list[oa]s?)\b",
    re.IGNORECASE,
)
_INVESTIGATION_OBJECT_RE = re.compile(
    r"\b(?:review(?:ing)?|analy[sz](?:is|ing|e)|investigat(?:ion|ing|e)|explor(?:ation|ing|e)|"
    r"inspect(?:ion|ing)|read(?:ing)?|search(?:ing)?|research|audit(?:ing)?|assessment|diagnos(?:is|ing)|"
    r"revisi[oó]n|revisar|an[aá]lisis|analizar|investigaci[oó]n|investigar|exploraci[oó]n|explorar|"
    r"inspecci[oó]n|inspeccionar|lectura|leer|b[uú]squeda|buscar|auditor[ií]a|auditar|diagn[oó]stico|"
    r"evaluaci[oó]n|evaluar|comprobaci[oó]n|comprobar|verificaci[oó]n|verificar)\b",
    re.IGNORECASE,
)


# "No he modificado nada" / "not modified" — a negated claim is the opposite of
# a claim. Checked on the few words right before a match.
_NEGATION_BEFORE_RE = re.compile(
    r"\b(?:no|nunca|jam[aá]s|tampoco|ni|nada|ning[uú]n[oa]?|nothing|not|never|neither|nor|without|sin|"
    r"haven't|hasn't|hadn't|didn't|don't|doesn't|wasn't|weren't|isn't|aren't)\s+(?:\w+\s+)?$",
    re.IGNORECASE,
)


def _negated_before(text: str, start: int) -> bool:
    return bool(_NEGATION_BEFORE_RE.search(text[max(0, start - 28):start]))


def _finishes_an_investigation(match_text: str, following: str) -> bool:
    """True for "completed the analysis"-style matches: a completion verb whose
    object (next ~50 chars) is an investigation, not a change."""
    if not _COMPLETION_VERB_RE.search(match_text):
        return False
    return bool(_INVESTIGATION_OBJECT_RE.search(following[:50]))


def _computed_list_claim_text(text: str) -> str:
    """Disambiguate adding an entry to a computed list, not saving a record.

    Used only after a successful packing-list result matches its requests.
    Other claims (saving the list, changing inventory, writing files) remain.
    """
    pattern = re.compile(
        r"\b(?P<verb>(?:he|hemos)\s+a[ñn]adido|i(?:'ve|\s+have)?\s+added)\b"
        r"[^.!?\n]{0,140}?\b(?:a|en|to)\s+"
        r"(?:la\s+(?:(?:misma|[úu]ltima|nueva)\s+)?lista|"
        r"(?:the\s+)?(?:(?:same|last|packing)\s+)?list)\b", re.IGNORECASE)

    def replace(match):
        if re.search(r"\b(?:inventario|inventory|archivo|file|database|datos|shopping|compra)\b",
                     match.group(0), re.IGNORECASE):
            return match.group(0)
        following = text[match.end():match.end() + 40]
        if re.match(r"\s+(?:(?:de|of)\s+(?:(?:la|las|el|los|the)\s+)?"
                    r"(?:compras?|inventario|tareas|shopping|groceries|inventory|tasks)|"
                    r"in\s+the\s+database)\b", following, re.IGNORECASE):
            return match.group(0)
        return "La lista incluye" + match.group(0)[len(match.group("verb")):]

    return pattern.sub(replace, text)


def _has_remote_source_result(tool: str, content: str, result: dict) -> bool:
    """A connector returned source text for the requested URL, not just a tool name."""
    if not tool.startswith("mcp__"):
        return False
    try:
        requested = json.loads(content).get("url")
        raw = _result_text(result)
        payload = json.loads(raw) if raw else result
        return bool(
            isinstance(requested, str) and requested.startswith(("https://", "http://"))
            and isinstance(payload, dict) and payload.get("url") == requested
            and payload.get("ok") is True
            and type(payload.get("status")) is int and 200 <= payload["status"] < 300
            and not payload.get("error") and not payload.get("blocked")
            and isinstance(payload.get("content"), str) and payload["content"].strip()
        )
    except (AttributeError, TypeError, ValueError):
        return False


def _has_computed_list_result(tool: str, content: str, result: dict) -> bool:
    """A HomeHoard check returned the requested rows; this is read evidence."""
    if not tool.startswith("mcp__") or tool.split("__")[-1] != "home_check_list":
        return False
    try:
        requests = json.loads(content)["requests"]
        if not isinstance(requests, list) or not 1 <= len(requests) <= 100:
            return False
        required = {}
        for row in requests:
            id, quantity = row["item_id"], row["quantity"]
            if not isinstance(id, str) or not id or type(quantity) is not int or quantity <= 0:
                return False
            required[id] = required.get(id, 0) + quantity
        raw = _result_text(result)
        payload = json.loads(raw) if raw else result
        rows = payload["items"]
        return (type(payload["inventory_version"]) is int
                and type(payload["ready"]) is bool and type(payload["totals_complete"]) is bool
                and len(rows) == len(required)
                and all(type(row["requested"]) is int for row in rows)
                and {row["item_id"]: row["requested"] for row in rows} == required)
    except (KeyError, TypeError, ValueError):
        return False


def find_mutation_claims(
    text: str, limit: int = 4, include_bare_done: bool = True,
    patterns: Optional[List[re.Pattern]] = None,
) -> List[str]:
    """Return up to `limit` distinct snippets that read as 'I changed X' *about
    something technical* (see _TECH_CONTEXT_RE). Narrative first person is
    ignored. With include_bare_done=False the content-free "Done." / "Hecho."
    lines are skipped (only claims that describe a change are returned).
    `patterns` restricts the scan to a subset of MUTATION_CLAIM_PATTERNS
    (e.g. _ACTION_CLAIM_PATTERNS, to see only claims that name a specific
    creation/change)."""
    out: List[str] = []
    seen: Set[str] = set()
    body = text or ""
    has_paths = bool(PATH_TOKEN_RE.search(body))
    # A bare "Done." / "Hecho." reply is a completion claim by itself.
    terse = len(body.strip()) < 200
    for pat in (patterns if patterns is not None else MUTATION_CLAIM_PATTERNS):
        if not include_bare_done and pat in BARE_DONE_PATTERNS:
            continue
        for m in pat.finditer(body):
            start = max(0, m.start() - 20)
            snippet = body[start:m.end() + 60].replace("\n", " ").strip()
            # Context window: the sentence-ish region around the match.
            ctx_start = max(0, m.start() - 160)
            ctx = body[ctx_start:m.end() + 160]
            standalone = pat.pattern.startswith("^")  # bare "Done." style lines
            if not (has_paths or (terse and standalone) or _TECH_CONTEXT_RE.search(ctx)):
                continue
            if _finishes_an_investigation(m.group(0), body[m.end():m.end() + 50]):
                continue
            if _negated_before(body, m.start()):
                continue
            if pat is _ES_STATE_CLAIM_RE and _RELATIVE_OR_CONDITIONAL_BEFORE_RE.search(
                    body[max(0, m.start() - 40):m.start()]):
                continue
            if pat is _ES_PASSIVE_CLAIM_RE:
                # "confirmar si ya se ha movido" asks about a possible change;
                # it does not report one. Keep a direct "se ha movido el archivo".
                clause = re.split(r"[.!?\n;]", body[max(0, m.start() - 160):m.start()])[-1]
                if re.search(r"(?:\bsi\b|¿)[^.!?\n;]*$", clause, re.IGNORECASE):
                    continue
            key = m.group(0).strip().lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(snippet[:140])
            if len(out) >= limit:
                return out
    return out


_REPORT_REQUEST_RE = re.compile(
    r"\b(?:resume|resumir|resumen|summari[sz]e|summary|report|informe)\b", re.I)
_CHANGE_REQUEST_RE = re.compile(
    r"\b(?:corrige|corregir|arregla|arreglar|modifica|modificar|implementa|implementar|crea|crear|"
    r"a[ñn]ade|a[ñn]adir|edita|editar|repara|reparar|rehaz|mejora|mejorar|actualiza|actualizar|"
    r"fix|modify|implement|create|add|edit|repair|change|rework|improve|update|delete)\b", re.I)
_ATTRIBUTED_REPORT_RE = re.compile(
    r"\b(?:seg[uú]n|according\s+to|el\s+autor|the\s+author|el\s+revisor|the\s+reviewer|"
    r"la\s+entrega|the\s+submission|el\s+commit|the\s+commit|hist[oó]ric\w*|previous\s+report)\b", re.I)
_OWN_CHANGE_RE = re.compile(
    r"\b(?:he|hemos)\s+" + _ES_PP + r"|\b(?:cre[eé]|a[ñn]ad[ií]|agregu[eé]|modifiqu[eé]|"
    r"actualic[eé]|implement[eé]|elimin[eé]|borr[eé]|cambi[eé]|edit[eé]|escrib[ií]|correg[ií]|"
    r"arregl[eé]|apliqu[eé]|mov[ií]|renombr[eé]|refactoric[eé]|integr[eé]|complet[eé]|"
    r"termin[eé]|finalic[eé]|solucion[eé]|repar[eé]|configur[eé]|instal[eé]|guard[eé])"
    + r"\b|\b(?:I|we)(?:'ve|\s+have)?\s+(?:now\s+|just\s+)?" + _EN_PP
    + r"|\b(?:mis|nuestros|nuestras|my|our)\s+(?:cambios|correcciones|changes|fixes|edits)\b"
    + r"|\b(?:en\s+est[ae]\s+(?:turno|sesi[oó]n)|in\s+this\s+(?:turn|session))\b", re.I)
_REPORT_STATE_RE = re.compile(r"\b(?:" + _ES_PP + "|" + _EN_PP + r")\b", re.I)
_REPORT_STOP_WORDS = frozenset({
    "segun", "according", "author", "autor", "reviewer", "revisor", "entrega", "submission",
    "esta", "estan", "estado", "been", "have", "with", "that", "this", "from", "para", "como",
    "solo", "only", "ahora", "already", "antes", "previo", "anterior", "previous", "primer",
    "the", "los", "las", "del", "por", "con", "que", "una", "el", "de", "and", "was",
})


def _report_words(text: str) -> Set[str]:
    normalized = "".join(c for c in unicodedata.normalize("NFKD", text.casefold())
                         if not unicodedata.combining(c))
    return {w for w in re.findall(r"[\w]+", normalized) if len(w) >= 4 and w not in _REPORT_STOP_WORDS}


def _report_fragments(text: str) -> List[str]:
    """Decode structured records before comparing prose; never execute source text."""
    try:
        value = json.loads(text)
    except (ValueError, TypeError):
        value = text
    strings: List[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, str):
            strings.extend(re.split(r"(?<=[.!?;])\s+|\n+", item))
        elif isinstance(item, dict):
            for val in item.values():
                visit(val)
        elif isinstance(item, list):
            for val in item:
                visit(val)

    visit(value)
    return [s[:1000] for s in strings if s.strip()]


def _historical_report_text(body: str, request: str, reports: List[str]) -> str:
    """Remove only grounded, attributed historical states from the edit-claim scan.

    This is not a permission exception: first-person edits and unsupported passive
    completion still need this turn's effects, including in read-only mode.
    """
    summary_requested = bool(_REPORT_REQUEST_RE.search(request) and not _CHANGE_REQUEST_RE.search(request))
    sources = [(_report_words(source), {_norm(p) for p in extract_path_tokens(source)},
                any(_negated_before(source, m.start()) for m in _REPORT_STATE_RE.finditer(source)))
               for source in reports]
    out: List[str] = []
    for sentence in re.split(r"(?<=[.!?;])\s+|\n+", body):
        states = list(_REPORT_STATE_RE.finditer(sentence))
        attributed = summary_requested or _ATTRIBUTED_REPORT_RE.search(sentence)
        if not states or not attributed or _OWN_CHANGE_RE.search(sentence):
            out.append(sentence)
            continue
        state_words = set().union(*(_report_words(m.group()) for m in states))
        anchors = _report_words(sentence) - state_words
        paths = {_norm(p) for p in extract_path_tokens(sentence)}
        grounded = any(
            state_words <= words and len(anchors & words) >= 2 and paths <= source_paths and not negated
            for words, source_paths, negated in sources)
        out.append("" if grounded else sentence)
    return "\n".join(out)


_ES_IMAGE_VERBS = (r"(?:a[ñn]adido|aplicado|editado|generado|creado|cambiado|puesto|modificado|"
                   r"transformado|convertido|quitado|eliminado|retocado|dibujado|pintado)")
_EN_IMAGE_VERBS = r"(?:added|applied|edited|generated|created|changed|put|modified|transformed|converted|removed|drawn|painted)"
_IMAGE_RESULT_CLAIM_RES: List[re.Pattern] = [
    re.compile(r"\b(?:se\s+(?:le\s+)?(?:ha|han)|(?:le\s+)?(?:he|hemos))\s+" + _ES_IMAGE_VERBS + r"\b", re.IGNORECASE),
    re.compile(r"\baqu[ií]\s+(?:tienes|est[aá])\s+(?:la|tu)\s+(?:nueva\s+)?(?:imagen|foto)\b", re.IGNORECASE),
    re.compile(r"\b(?:imagen|foto)\s+(?:editada|generada|modificada|nueva|resultante)\b", re.IGNORECASE),
    re.compile(r"\b(?:i\s+(?:have|'ve)|i've|(?:has|have)\s+been)\s+" + _EN_IMAGE_VERBS + r"\b", re.IGNORECASE),
    re.compile(r"\bhere\s+is\s+(?:the|your)\s+(?:edited|new|generated|updated|modified)\s+(?:image|picture|photo)\b",
               re.IGNORECASE),
]
_IMAGE_CLAIM_NEGATION_RE = re.compile(
    r"(?:\bno\b|\bnot\b|n't\b|\bnunca\b|\bnever\b|\bsin\b|\bwithout\b|\bcould\b|\bpodr[ií]a\b|"
    r"\bpuedo\b|\bcan\b|\bsi\b|\bif\b)[^.!?\n]{0,24}$",
    re.IGNORECASE,
)


def find_image_result_claims(text: str, limit: int = 3) -> List[str]:
    """Sentences that present an image as already edited or created.

    Used only on image requests: the generic mutation claims are about files,
    and «Se ha añadido un bigote grande al hombre» — said by a 3B model that
    never called the edit tool — matched none of them. Negated or conditional
    phrasing («no he podido…», «si quieres, he…») is not a claim.
    """
    body = text or ""
    found: List[str] = []
    for pattern in _IMAGE_RESULT_CLAIM_RES:
        for match in pattern.finditer(body):
            if _IMAGE_CLAIM_NEGATION_RE.search(body[max(0, match.start() - 40):match.start()]):
                continue
            start = max(body.rfind(".", 0, match.start()), body.rfind("\n", 0, match.start())) + 1
            end_candidates = [i for i in (body.find(".", match.end()), body.find("\n", match.end())) if i != -1]
            end = min(end_candidates) if end_candidates else len(body)
            sentence = body[start:end].strip()
            if sentence and sentence not in found:
                found.append(sentence[:200])
            if len(found) >= limit:
                return found
    return found


def find_permission_stall(text: str) -> Optional[str]:
    """Prose that asks the user for permission to keep going, instead of
    calling a tool or ask_user. None when the text is a real design question
    ("postgres or sqlite?") or empty."""
    body = text or ""
    for pat in _PERMISSION_STALL_RES:
        m = pat.search(body)
        if m:
            start = max(0, m.start() - 20)
            return body[start:m.end() + 40].replace("\n", " ").strip()[:140]
    return None


def find_intent_announcement(text: str, tail_chars: int = 600) -> Optional[str]:
    """If the END of `text` announces an action (EN/ES) — or ends with a colon
    introducing content that never came — return the offending phrase."""
    body = (text or "").rstrip()
    if not body:
        return None
    # A trailing `?` is a legitimate stop only when it is not a go-ahead
    # request in disguise ("do you want me to continue?").
    if _QUESTION_TAIL_RE.search(body) and not find_permission_stall(body):
        return None
    tail = body[-tail_chars:]
    # Only the last paragraph matters: earlier announcements may have been
    # followed by real calls in the same round.
    last_para = re.split(r"\n\s*\n", tail.strip())[-1]
    for pat in INTENT_PATTERNS:
        matches = [m for m in pat.finditer(last_para) if not _negated_or_indirect(last_para, m.start())]
        if matches:
            return matches[-1].group(0).strip()
    stripped = last_para.rstrip(" \t*_`")
    if stripped.endswith(":"):
        return stripped.splitlines()[-1].strip()[-160:]
    return None


_MISSING_ACK_RE = re.compile(
    r"(no existe|no exist[ií]a|no (?:lo |la )?(?:he )?encontr|no se encontr|not exist|doesn'?t exist|does not exist|"
    r"did not exist|not found|couldn'?t find|could not find|no such file|en su lugar|en vez de|instead)",
    re.I,
)


def _is_vendor_frame(path: str) -> bool:
    """Dependency / stdlib / frozen frame (src/code_refs.py owns the pattern)."""
    try:
        from src.code_refs import is_vendor_frame
        return bool(is_vendor_frame(path))
    except Exception:                                     # pragma: no cover
        return False


# Upload ids look like `ec096bce31424b00969963a9b508d9c6.md`. They are storage
# names, not files the user asked to edit. Counted as missing, they fire
# check_target_substitution (Silhouettes d20e933f round 85).
_ATTACHMENT_ID_NAME_RE = re.compile(r"^[0-9a-f]{16,}\.[A-Za-z0-9]+$", re.I)
# `build_user_content` appends `=== File: … ===` / `=== ZIP archive: … ===`
# bodies after the typed request. Paths inside that dump are context.
_INLINED_ATTACHMENT_RE = re.compile(r"\n=== (?:File|ZIP archive): ")


def user_authored_text(text: str) -> str:
    """The words the user typed, without inlined attachment / ZIP bodies."""
    body = text or ""
    m = _INLINED_ATTACHMENT_RE.search(body)
    if m:
        return body[:m.start()].rstrip()
    return body


_ATTACHMENT_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$", re.M)
_ATTACHMENT_TITLE_RE = re.compile(r"=== (?:File|ZIP archive): (.+?) ===")


def attachment_budgeted_text(text: str, max_chars: int = 4000) -> str:
    """Keep the typed request, attachment titles and heading TOC — drop the body.

    `user_authored_text` already strips inlined files so path-token extraction
    does not treat the spec as destinations. This is the same cut for the
    prompt the model sees: a 170 k plan becomes headings plus a pointer.
    """
    body = text or ""
    m = _INLINED_ATTACHMENT_RE.search(body)
    if not m:
        return body
    prefix = body[: m.start()].rstrip()
    rest = body[m.start() :]
    titles = _ATTACHMENT_TITLE_RE.findall(rest)
    title = (titles[0] or "").strip() if titles else "attachment"
    cap = max(0, int(max_chars or 0))
    toc: List[str] = []
    used = 0
    for hm in _ATTACHMENT_HEADING_RE.finditer(rest):
        line = f"{hm.group(1)} {hm.group(2).strip()}"
        extra = len(line) + 1
        if cap and used + extra > cap:
            break
        toc.append(line)
        used += extra
    kind = "ZIP archive" if rest.lstrip().startswith("=== ZIP archive:") else "File"
    parts: List[str] = []
    if prefix:
        parts.append(prefix)
    parts.append(f"=== {kind}: {title} ===")
    if toc:
        parts.append("\n".join(toc))
    parts.append("Full text is in the workspace / attachment; read the section you need.")
    return "\n".join(parts)


def extract_path_tokens(text: str) -> List[str]:
    """Path-like tokens mentioned in prose (de-duplicated, order kept)."""
    out: List[str] = []
    seen: Set[str] = set()
    for m in PATH_TOKEN_RE.finditer(text or ""):
        tok = m.group(1).strip().strip(".,;:()[]{}<>\"'`")
        # A leading "@" is the composer's file-mention sigil (src/file_mentions.py),
        # not part of the path. Left on, "@src/app.py" never matches the workspace
        # index and every mention would look like a user-named missing file — the
        # exact false positive that fires check_target_substitution.
        if tok.startswith("@") and len(tok) > 1:
            tok = tok.lstrip("@")
        low = tok.lower()
        if not tok or low in _PATH_STOPWORDS or low in seen:
            continue
        # skip bare version-ish or numeric names like 1.0.json? keep — rare.
        if re.fullmatch(r"[\d.]+\.\w+", tok):
            continue
        base = tok.replace("\\", "/").rsplit("/", 1)[-1]
        if _ATTACHMENT_ID_NAME_RE.fullmatch(base):
            continue
        seen.add(low)
        out.append(tok)
    return out


# ---------------------------------------------------------------------------
# Path-scoped write claims ("I added the test to tests/test_cart.py")
# ---------------------------------------------------------------------------
#
# find_mutation_claims() above answers "does the model say it changed
# *something*?". That is only half the question. The failure mode a small model
# falls into far more often is finishing HALF the job and narrating all of it:
# one real edit_file on cart.py, then "I added the function to cart.py AND the
# test to tests/test_cart.py". There *is* an effect, so the ledger's
# claims-without-mutation gate opens and the second, invented half rides
# through as verified work.
#
# So this block answers the sharper question: "did the file you NAME appear in
# the set that was actually mutated?". The bar for accusing is deliberately
# high — a false accusation costs a whole extra round of a 20 tok/s local model
# and, worse, teaches the user to distrust the card, which is the only thing
# that makes the harness worth anything. When in doubt, stay quiet.
#
# Counts as a claim (the sentence asserts authorship of the file's contents):
#     "He añadido la función a cart.py"        "I've added the test to x.py"
#     "creé tests/test_cart.py"                "I added helpers to utils.py"
#     "se ha modificado cart.py"               "cart.py has been updated"
#     "cart.py fue actualizado"                "- Updated: cart.py"
#     "- Añadido el test en tests/test_cart.py"
#     "He añadido:" + "- **En tests/test_cart.py**: el test…"   (list header)
#
# Does NOT count (the sentence merely mentions the file):
#     "leí cart.py"                            "I read cart.py"
#     "cart.py ya tenía subtotal"              "cart.py already had subtotal"
#     "no hizo falta tocar utils.py"           "utils.py needed no changes"
#     "el test está en tests/test_cart.py"     "the test lives in tests/x.py"
#     "habría que añadir un test en x.py"      "a test should be added to x.py"
#     "ejecuta pytest tests/test_cart.py"      "run pytest tests/test_cart.py"
#     "usa subtotal de cart.py"                "uses subtotal from cart.py"

# Past-tense verbs that assert the CONTENTS OF A FILE changed. Deliberately
# narrower than _ES_PP/_EN_PP: "completado", "terminado", "listo",
# "configurado", "instalado", "revisado" report that something finished or was
# looked at, not that a named file was written — a path standing next to one of
# those must never be read as an unfulfilled promise.
_WRITE_PP_ES = (
    r"(?:cread[oa]s?|añadid[oa]s?|agregad[oa]s?|modificad[oa]s?|actualizad[oa]s?|"
    r"escrit[oa]s?|editad[oa]s?|implementad[oa]s?|eliminad[oa]s?|borrad[oa]s?|"
    r"cambiad[oa]s?|corregid[oa]s?|arreglad[oa]s?|reescrit[oa]s?|movid[oa]s?|"
    r"renombrad[oa]s?|refactorizad[oa]s?|ampliad[oa]s?|extendid[oa]s?|insertad[oa]s?|"
    r"sustituid[oa]s?|reemplazad[oa]s?|aplicad[oa]s?|parchead[oa]s?|generad[oa]s?|"
    r"guardad[oa]s?|incluid[oa]s?|dividid[oa]s?)"
)
_WRITE_PRET_ES = (
    r"(?:cre[eé]|añad[ií]|agregu[eé]|modifiqu[eé]|actualic[eé]|escrib[ií]|edit[eé]|"
    r"implement[eé]|elimin[eé]|borr[eé]|cambi[eé]|correg[ií]|arregl[eé]|reescrib[ií]|"
    r"mov[ií]|renombr[eé]|refactoric[eé]|ampli[eé]|extend[ií]|insert[eé]|sustitu[ií]|"
    r"reemplac[eé]|apliqu[eé]|parche[eé]|gener[eé]|guard[eé]|inclu[ií])"
)
_WRITE_PP_EN = (
    r"(?:created|added|modified|updated|written|wrote|edited|implemented|removed|"
    r"deleted|changed|fixed|rewritten|rewrote|moved|renamed|refactored|extended|"
    r"inserted|replaced|applied|patched|generated|saved|appended|introduced|split)"
)

# The grammatical frames in which one of those verbs asserts authorship. A bare
# participle is never enough: "el test debería estar añadido en x.py" and "a
# test should be added to x.py" must not match, and they do not, because no
# frame accepts a participle without a first/third-person auxiliary or a
# line-initial bullet position.
_LINE_LEAD = r"^\s*(?:[-*•+]\s+|\d+[.)]\s+|[✅✓☑]\s*|\[[xX]\]\s+)?(?:\*\*|__)?\s*"
WRITE_CLAIM_FRAMES: List[re.Pattern] = [
    # Spanish
    re.compile(r"\b(?:he|hemos|ha|han)\s+(?:ya\s+|tambi[eé]n\s+|adem[aá]s\s+|justo\s+)?" + _WRITE_PP_ES, re.IGNORECASE),
    re.compile(r"\bse\s+(?:ha|han)\s+(?:ya\s+)?" + _WRITE_PP_ES, re.IGNORECASE),
    re.compile(r"\b(?:ha|han)\s+sido\s+" + _WRITE_PP_ES, re.IGNORECASE),
    re.compile(r"\b(?:fue|fueron)\s+" + _WRITE_PP_ES, re.IGNORECASE),
    re.compile(r"\b" + _WRITE_PRET_ES + r"\b", re.IGNORECASE),
    re.compile(_LINE_LEAD + _WRITE_PP_ES + r"\b", re.IGNORECASE | re.MULTILINE),
    # English
    re.compile(r"\b(?:I|we)(?:'ve|\s+have)\s+(?:now\s+|also\s+|just\s+|then\s+|successfully\s+)?" + _WRITE_PP_EN, re.IGNORECASE),
    re.compile(r"\b(?:I|we)\s+(?:then\s+|also\s+|now\s+|just\s+)?" + _WRITE_PP_EN + r"\b", re.IGNORECASE),
    re.compile(r"\b(?:has|have)\s+been\s+(?:successfully\s+)?" + _WRITE_PP_EN, re.IGNORECASE),
    re.compile(_LINE_LEAD + _WRITE_PP_EN + r"\b", re.IGNORECASE | re.MULTILINE),
    # "- cart.py: added total_con_envio" / "- cart.py: añadida la función"
    re.compile(
        r"^\s*(?:[-*•+]|\d+[.)]|[✅✓☑]|\[[xX]\])\s+[^:\n]{0,80}:\s*(?:\*\*|__)?\s*"
        + r"(?:" + _WRITE_PP_ES + r"|" + _WRITE_PP_EN + r")\b",
        re.IGNORECASE | re.MULTILINE,
    ),
    # The headings a model puts above its file list. "Ficheros revisados:" is
    # deliberately absent — reviewing is not writing.
    re.compile(
        r"\b(?:"
        r"(?:he|hemos)\s+(?:hecho|realizado|aplicado|efectuado|introducido)\s+"
        r"(?:los?\s+|las?\s+|estos?\s+|estas?\s+)?(?:siguientes\s+)?(?:cambios|modificaciones|ediciones)|"
        r"(?:cambios|modificaciones|ficheros|archivos)\s+"
        r"(?:realizad|efectuad|aplicad|modificad|cambiad|cread|editad|actualizad|nuev|añadid|agregad|generad|escrit|toc)[oa]s|"
        r"resumen\s+de\s+(?:los\s+)?cambios|"
        r"(?:i|we)(?:'ve|\s+have)?\s+made\s+(?:the\s+)?(?:following\s+)?changes|"
        r"(?:files?|changes?)\s+(?:changed|modified|created|edited|updated|written|added|touched)|"
        r"changes\s+made|summary\s+of\s+(?:the\s+)?changes"
        r")",
        re.IGNORECASE,
    ),
]

# "✅ cart.py — test añadido": the participle trails the path in its own clause.
# Only trusted at the end of a SHORT, path-less tail of a list item.
_TAIL_PP_RE = re.compile(
    r"\b(?:" + _WRITE_PP_ES + r"|" + _WRITE_PP_EN + r")\s*[.!)\]]*$", re.IGNORECASE
)

# A modal in front turns the claim into a proposal: "should have been added",
# "podría haber creado", "habría que…". Checked on the few words before a match.
_HEDGE_BEFORE_RE = re.compile(
    r"\b(?:should|could|would|must|might|may|can|will|shall|need|needs|needed|"
    r"deber[íi]a(?:s|mos|n)?|podr[íi]a(?:s|mos|n)?|habr[íi]a|tendr[íi]a(?:s|mos|n)?|"
    r"har[íi]a|hay\s+que|falta|faltar[íi]a|queda|quedar[íi]a|recomiendo|sugiero|"
    r"conviene|ser[íi]a|puedes|puede|pod[eé]is|pueden)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)

# A reading verb earlier in the sentence owns the paths before the claim verb:
# "después de leer cart.py, he modificado utils.py" claims utils.py only.
_READ_VERB_RE = re.compile(
    r"\b(?:le[ií]d?[oa]?|leer|leyendo|revis(?:ad[oa]s?|[eé]|ar|ando)|"
    r"comprob(?:ad[oa]s?|[eé]|ar|ando)|verific(?:ad[oa]s?|u[eé]|ar|ando)|"
    r"inspeccion(?:ad[oa]s?|[eé]|ar|ando)|analiz(?:ad[oa]s?|[eé]|ar|ando)|"
    r"mir(?:ad[oa]s?|[eé]|ar|ando)|busc(?:ad[oa]s?|u[eé]|ar|ando)|"
    r"examin(?:ad[oa]s?|[eé]|ar|ando)|consult(?:ad[oa]s?|[eé]|ar|ando)|"
    r"abr(?:[ií]|ir|iendo)|vist[oa]|ver\b|"
    r"read(?:ing)?|review(?:ed|ing)?|check(?:ed|ing)?|inspect(?:ed|ing)?|"
    r"examin(?:ed|ing)|analy[sz](?:ed|ing)|look(?:ed|ing)?|search(?:ed|ing)?|"
    r"open(?:ed|ing)?|view(?:ed|ing)?|grep(?:ped)?|scann(?:ed|ing))\b",
    re.IGNORECASE,
)

# Everything from here on in the sentence is a reference to code the model
# *used*, not a file it wrote: "…en cart.py usando subtotal de utils.py".
# Also cuts input-data narration: "He creado informe.md, calculado sobre ventas.csv"
# (QA222 false claimed_paths_untouched when the CSV was only read).
_REFERENCE_CUE_RE = re.compile(
    r"\b(?:usando|utilizando|reutilizando|basad[oa]s?\s+en|seg[uú]n|"
    r"definid[oa]s?\s+en|declarad[oa]s?\s+en|ubicad[oa]s?\s+en|localizad[oa]s?\s+en|"
    r"import(?:a|ad[oa]s?|ando)\s+(?:de|desde)|"
    r"que\s+(?:usa|utiliza|importa|llama|lee|est[aá]|estaba|contiene|vive|reside|depende|hereda)|"
    r"calculad[oa]s?\s+sobre|calculat(?:ed|ing)\s+(?:from|over|on|against)|"
    r"comput(?:ad[oa]|ed|ing)\s+(?:sobre|from|over|on)|"
    r"sobre\s+(?:los\s+)?datos|"
    # "a partir de la línea 20" is an edit locus, not an input-data cue.
    r"a\s+partir\s+de\s+(?:(?:los\s+)?datos|(?:el\s+)?(?:fichero|archivo)|"
    r"(?:la\s+)?(?:gu[ií]a|fuente)|[`*_\"']*[\w@./\\-]+\.\w)|"
    r"partiendo\s+de\s+(?:(?:los\s+)?datos|(?:el\s+)?(?:fichero|archivo)|"
    r"(?:la\s+)?(?:gu[ií]a|fuente)|[`*_\"']*[\w@./\\-]+\.\w)|"
    r"from\s+(?:the\s+)?(?:real\s+)?(?:data|datos)(?:\s+(?:in|de|of))?|"
    r"(?:en|in)\s+(?:el|un|la|una|the|a)\s+(?:post|mensaje|comentario|message|comment|respuesta|answer)(?=\s*:)|"
    r"using|based\s+on|according\s+to|defined\s+in|declared\s+in|located\s+in|"
    r"imported\s+from|"
    r"which\s+(?:uses|imports|calls|reads|is|lives|contains|depends)|"
    r"that\s+(?:uses|imports|calls|reads|lives))\b",
    re.IGNORECASE,
)

# Closing markdown around a path token before the denial clause:
# "`ventas.csv` (que no he modificado)" — after the basename comes "`".
_MD_PATH_CLOSE_RE = re.compile(r"^(?:[`*_\"']+|\*\*|__)+")

# Same shape as PATH_TOKEN_RE's capture (dirs + basename.ext), for lookaheads.
_PATH_OBJECT_RE = (
    r"(?:[`*_\"']*)?(?:\.{0,2}[\w@.-]+[/\\])*[\w@.-]*[A-Za-z_][\w@.-]*\.\w"
)

# Path-local denial of authorship: "ventas.csv (que no he modificado)",
# "guia.txt, left untouched". Must not skip the whole sentence (that would
# drop the real deliverable named earlier in the same claim).
# "sin tocar setup.py" / "sin tocar config/setup.py" names the denied path as
# object — do not attach that denial to the previous token (tests.py).
_PATH_UNTOUCHED_AFTER_RE = re.compile(
    r"^(?:\)|,|;)?\s*(?:"
    r"\(?\s*que\s+no\s+(?:he|hemos)\s+(?:modificado|alterado|tocado|cambiado)\b|"
    r"\(?\s*sin\s+(?:modificar|alterar|tocar)(?:lo|la|los|las)\b|"
    r"\(?\s*sin\s+(?:modificar|alterar|tocar)\b(?!\s*" + _PATH_OBJECT_RE + r")|"
    r"\(?\s*(?:which\s+)?(?:i\s+)?(?:did\s+not|didn't)\s+(?:modify|change|touch|alter)"
    r"\b(?!\s*" + _PATH_OBJECT_RE + r")|"
    r"\(?\s*(?:left\s+)?untouched\b|"
    r"\(?\s*not\s+modified\b|"
    r"\(?\s*unchanged\b"
    r")",
    re.IGNORECASE,
)

# "…sin tocar setup.py" / "without modifying setup.py": the object is denied.
_PATH_DENIED_OBJECT_BEFORE_RE = re.compile(
    r"(?:sin\s+(?:tocar|modificar|alterar)|without\s+(?:touching|modifying|altering)|"
    r"leaving)\s+(?:[`*_\"']+|\*\*|__)*$",
    re.IGNORECASE,
)

# A path sitting in a command the user is told to run is not a claim:
# "ejecuta pytest tests/test_cart.py".
_RUNNER_BEFORE_RE = re.compile(
    r"(?:^|[\s`(\[])(?:pytest|py\.test|python3?|node|npm|npx|yarn|pnpm|deno|go|cargo|"
    r"ruby|php|dotnet|java|bash|sh|zsh|cat|less|head|tail|vim|nano|code|open|jest|"
    r"vitest|mocha|tsc|eslint|ruff|flake8|black|mypy|pylint|pytest-watch|grep|rg|ls|"
    r"wc|diff|git|make)\s+(?:-[\w-]+\s+|--[\w-]+(?:=\S+)?\s+|-m\s+[\w.]+\s+|run\s+|exec\s+)*$",
    re.IGNORECASE,
)

# "ya existía", "already had", "sin cambios": the line reports a pre-existing
# state. Never an authorship claim, even under a "He añadido:" header.
_PREEXISTING_RE = re.compile(
    r"(?:\bya\s+(?:estaba\s+|est[aá]\s+|lo\s+)?\w*(?:ad[oa]s?|id[oa]s?)\b|"
    r"\bya\s+(?:exist|ten[íi]|conten[íi]|estaba|hab[íi]a|inclu[íi]|lo\s+hac[íi]a)|"
    r"\balready\b|sin\s+cambios|no\s+(?:ha\s+)?(?:sido\s+)?(?:hizo|hac[íi]a|hac[eé]|fue|"
    r"requer|necesit|hac[ií]a\s+falta)|unchanged|untouched|no\s+changes?\b|not\s+modified|"
    r"no\s+hac[ií]a\s+falta|no\s+fue\s+necesario)",
    re.IGNORECASE,
)

_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*•+]|\d+[.)]|[✅✓☑]|\[[xX]\])\s*\S")
# A model that writes its report without markdown bullets still lists files one
# per line, usually as "En cart.py: …" / "In cart.py — …" / "cart.py: …".
_BARE_ITEM_RE = re.compile(r"^\s*(?:\*\*|__)?(?:en|in)\s+\S|^\s*(?:\*\*|__)?[\w@.-]*[A-Za-z_][\w@.-]*[/\\.]", re.IGNORECASE)
_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.;!?])\s+|\s+[—–]\s+")


def _hedged_before(text: str, start: int) -> bool:
    return bool(_HEDGE_BEFORE_RE.search(text[max(0, start - 30):start]))


# English coordination after a prior write claim: "I created a.md … and updated b.py".
_COORD_WRITE_EN_RE = re.compile(
    r"\b(?:and|,)\s+(?:then\s+|also\s+|now\s+|just\s+)?" + _WRITE_PP_EN + r"\b",
    re.IGNORECASE,
)


def _all_accepted_write_claims(segment: str) -> List[re.Match]:
    """Every non-negated, non-hedged write claim in `segment`, in order.

    Later claims after an input-data cue must still be seen: «…calculado sobre
    ventas.csv y he modificado precios.csv» keeps precios.csv.
    """
    found: List[re.Match] = []
    for pat in WRITE_CLAIM_FRAMES:
        for m in pat.finditer(segment):
            if _negated_before(segment, m.start()) or _hedged_before(segment, m.start()):
                continue
            found.append(m)
    found.sort(key=lambda m: (m.start(), m.end()))
    out: List[re.Match] = []
    last_end = -1
    for m in found:
        if m.start() < last_end:
            continue
        out.append(m)
        last_end = m.end()
    if out:
        for m in _COORD_WRITE_EN_RE.finditer(segment):
            if m.start() < out[0].end():
                continue
            if _negated_before(segment, m.start()) or _hedged_before(segment, m.start()):
                continue
            if any(m.start() < c.end() and m.end() > c.start() for c in out):
                continue
            out.append(m)
        out.sort(key=lambda m: (m.start(), m.end()))
    return out


def _accepted_write_claim(segment: str) -> Optional[re.Match]:
    """First write-claim match in `segment` that is neither negated ("no he
    modificado…") nor hedged ("should have been added")."""
    claims = _all_accepted_write_claims(segment)
    return claims[0] if claims else None


def _after_path_token(region: str, idx: int, tok: str) -> str:
    """Text after a path basename, with closing markdown wrappers stripped."""
    after = region[idx + len(tok):idx + len(tok) + 100]
    while True:
        m = _MD_PATH_CLOSE_RE.match(after)
        if not m:
            break
        after = after[m.end():]
    return after.lstrip()


def _paths_in_region(region: str) -> List[str]:
    """Path tokens in `region`, minus the ones that are arguments of a command
    the reader is told to run, and minus paths the prose explicitly denies
    having modified."""
    out: List[str] = []
    for tok in extract_path_tokens(region):
        idx = region.find(tok)
        if idx < 0:
            continue
        if idx > 0 and _RUNNER_BEFORE_RE.search(region[max(0, idx - 60):idx]):
            continue
        before = region[max(0, idx - 40):idx]
        if _PATH_DENIED_OBJECT_BEFORE_RE.search(before):
            continue
        after = _after_path_token(region, idx, tok)
        if _PATH_UNTOUCHED_AFTER_RE.search(after):
            continue
        out.append(tok)
    return out


def _claim_region(
    segment: str,
    m: re.Match,
    until: Optional[int] = None,
    *,
    after_prior_write: bool = False,
) -> str:
    """The slice of `segment` whose paths the claim is about: from the claim
    verb (or from the start, when nothing was read first) up to the first
    "…using X from Y" reference cue or the next write claim."""
    if after_prior_write:
        start = m.start()
    else:
        start = 0
        for r in _READ_VERB_RE.finditer(segment):
            if r.end() <= m.start():
                start = m.start()          # the earlier paths belong to the reading
                break
    end = len(segment) if until is None else until
    cue = _REFERENCE_CUE_RE.search(segment, m.end())
    if cue and cue.start() < end:
        end = cue.start()
    return segment[start:max(start, end)]


def _item_region(item: str) -> str:
    """The slice of a list item that names the file it is about. "En
    tests/test_cart.py: el test que compara con cart.py" is about the first
    path only — everything after the colon describes it."""
    body = item
    cue = _REFERENCE_CUE_RE.search(body)
    if cue:
        body = body[:cue.start()]
    colon = body.find(":")
    if colon > 0 and extract_path_tokens(body[:colon]):
        body = body[:colon]
    return body


_TEST_CONTEXT_RE = re.compile(r"\b(?:tests?|pytest|pruebas?|fixtures?|ejemplos?|examples?)\b(?!\.\w)", re.IGNORECASE)
_TEMP_DATA_RE = re.compile(r"\b(?:tmp_path|tmpdir|tempfile|TemporaryDirectory|temporal(?:es)?|temporary)\b", re.IGNORECASE)
_OUTPUT_REQUEST_RE = re.compile(r"\b(?:create|write|save|export|deliver|produce|crea|escribe|guarda|exporta|entrega|genera)\b", re.IGNORECASE)
_TEST_DATA_RE = re.compile(
    r"\b(?:tmp_path|tmpdir|tempfile|TemporaryDirectory|fixtures?|temporal(?:es)?|temporary|"
    r"crea(?:n)?|genera(?:n)?|creates?|generates?|hits?|coincidencias?|matching|glob|ejemplos?|examples?)\b",
    re.IGNORECASE,
)
_TEST_SOURCE_RE = re.compile(r"(?:^|[/\\])(?:tests?[/\\]|test_[^/\\]+\.[a-z]+$)|(?:_test|\.spec|\.test)\.[a-z]+$", re.IGNORECASE)


def contextual_path_text(text: str, expected_text: str = "", *, instruction: bool = False) -> Tuple[str, List[str]]:
    """Separate data in a described test/example from workspace deliverables.

    This classifies narration, not proof of a test run. Explicit user targets,
    test source files and a direct artifact claim before the test description
    remain checked. No filename or file format is exempted globally.
    """
    expected_body = user_authored_text(expected_text)
    if expected_body:
        expected_body = contextual_path_text(expected_body, instruction=True)[0]
    expected = {_norm(p) for p in extract_path_tokens(expected_body)}
    expected |= {p.rsplit("/", 1)[-1] for p in expected}
    context_paths: List[str] = []
    parts = re.split(r"(\n\s*\n)", text or "")
    for i, paragraph in enumerate(parts):
        cue = _TEST_CONTEXT_RE.search(paragraph)
        if not cue or not _TEST_DATA_RE.search(paragraph):
            continue
        if instruction and not _TEMP_DATA_RE.search(paragraph):
            continue # Ambiguous user-named files remain expected targets.
        prefix = paragraph[:cue.start()]
        protected = set(extract_path_tokens(prefix)) if (
            _accepted_write_claim(prefix) or (instruction and _OUTPUT_REQUEST_RE.search(prefix))) else set()
        for segment in _SENTENCE_SPLIT_RE.split(paragraph):
            write = _accepted_write_claim(segment)
            if instruction:
                write = write or _OUTPUT_REQUEST_RE.search(segment)
            test = _TEST_CONTEXT_RE.search(segment)
            if write and (not test or write.start() < test.start()):
                protected.update(extract_path_tokens(segment[:test.start()] if test else segment))
        for tok in extract_path_tokens(paragraph):
            norm = _norm(tok)
            if (norm in expected or norm.rsplit("/", 1)[-1] in expected
                    or tok in protected or _TEST_SOURCE_RE.search(norm)):
                continue
            if tok not in context_paths:
                context_paths.append(tok)
            # Replace the mention in this paragraph only. The same name in an
            # unrelated real-artifact claim still carries its normal evidence.
            paragraph = paragraph.replace(tok, "[test/example data]")
        parts[i] = paragraph
    return "".join(parts), context_paths


def completion_work_items(decision: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Keep requested work/real failures; proof-only proposals are diagnostics.

    Uses native candidate metadata, never titles or model-authored permission
    claims. Missing candidate metadata keeps the existing planner behaviour.
    """
    advisories: Set[str] = set()
    for item in decision.get("runnable") or []:
        if not isinstance(item, dict):
            continue
        source = item.get("source")
        refs = item.get("evidence_refs") or []
        proof_only = source in {"changeset", "proof"} or (
            source == "tests" and refs and all(
                str(ref).startswith(("tests:ran=false:", "tests:no_related_test:")) for ref in refs))
        if proof_only and isinstance(item.get("title"), str):
            advisories.add(item["title"])
    proposed = [str(title) for title in decision.get("continue_with") or []]
    return [title for title in proposed if title not in advisories], [title for title in proposed if title in advisories]


def find_claimed_paths(text: str, limit: int = 8, *, expected_text: str = "") -> List[str]:
    """Paths the answer asserts it CREATED OR MODIFIED, in order of appearance.

    Reuses extract_path_tokens()/PATH_TOKEN_RE for the path side; the verb side
    is the narrow write-verb vocabulary above. A mere mention ("leí cart.py",
    "el test está en tests/test_cart.py") is not a claim — see the block comment.
    """
    body = _FENCE_RE.sub("\n", contextual_path_text(text, expected_text)[0])
    out: List[str] = []
    seen: Set[str] = set()

    def _add(tokens: Iterable[str]) -> None:
        for tok in tokens:
            key = _norm(tok)
            if key in seen:
                continue
            seen.add(key)
            out.append(tok)

    carry = False                      # under a "He añadido:" / "Changes:" header
    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            carry = False
            continue
        bullet = bool(_LIST_ITEM_RE.match(line))
        is_item = bullet or bool(_BARE_ITEM_RE.match(line))
        found: List[str] = []
        header = False
        prefix = ""
        for seg in _SENTENCE_SPLIT_RE.split(line):
            if not seg.strip() or _PREEXISTING_RE.search(seg):
                prefix = (prefix + " " + seg).strip()
                continue
            claims = _all_accepted_write_claims(seg)
            if claims:
                for i, m in enumerate(claims):
                    until = claims[i + 1].start() if i + 1 < len(claims) else None
                    hits = _paths_in_region(
                        _claim_region(seg, m, until, after_prior_write=i > 0))
                    if hits:
                        found.extend(hits)
                    elif i == 0 and seg.rstrip(" \t*_`").endswith(":"):
                        # "He añadido:" — the files come in the list below.
                        header = True
            elif bullet and prefix and len(seg) <= 70 and not extract_path_tokens(seg):
                # "✅ cart.py — test añadido": the verb trails the file it is
                # about, in its own clause. Only inside a list item, only when
                # the tail names no file of its own.
                t = _TAIL_PP_RE.search(seg)
                if t and not _negated_before(seg, t.start()) and not _hedged_before(seg, t.start()):
                    found.extend(_paths_in_region(_item_region(prefix)))
            prefix = (prefix + " " + seg).strip()
        if found:
            _add(found)
        elif carry and is_item and not _PREEXISTING_RE.search(line) and not _READ_VERB_RE.search(line):
            _add(_paths_in_region(_item_region(line)))
        carry = header or (carry and is_item)
        if len(out) >= limit:
            break
    return out[:limit]

# ---------------------------------------------------------------------------
# Workspace file index (for path grounding + suggestions)
# ---------------------------------------------------------------------------

# Bounded LRU, not a plain dict. Each entry can hold up to _INDEX_MAX_FILES
# (60 000) relative paths — several MB — and the key is a directory the CLIENT
# names: /api/workspace/files is designed to fire on every keystroke of the `@`
# picker and will index whatever root it is handed. An unbounded dict therefore
# grows RSS for the life of the process, one root at a time, and the TTL does
# not help: an expired entry is overwritten, never dropped. 16 roots is far more
# than the handful anyone works in and keeps the worst case bounded.
_INDEX_CACHE_MAX = 16
_index_cache: "OrderedDict[str, Tuple[float, List[str]]]" = OrderedDict()


def _index_cache_touch(root: str) -> None:
    """Mark `root` as most-recently-used (no-op if the cache was swapped for a
    plain dict, as some tests do)."""
    try:
        _index_cache.move_to_end(root)
    except (AttributeError, KeyError):
        pass


def _index_cache_store(root: str, entry: Tuple[float, List[str]]) -> None:
    """Insert as most-recently-used and evict the least-recently-used roots."""
    _index_cache.pop(root, None)          # re-insert so it lands at the end
    _index_cache[root] = entry
    while len(_index_cache) > _INDEX_CACHE_MAX:
        try:
            _index_cache.popitem(last=False)      # OrderedDict: oldest first
        except TypeError:                         # a plain dict stand-in
            _index_cache.pop(next(iter(_index_cache)), None)
        except KeyError:                          # pragma: no cover - emptied
            break


def workspace_file_index(workspace: str, max_files: int = _INDEX_MAX_FILES) -> List[str]:
    """Relative paths (forward slashes) of files under `workspace`, cached for a
    few seconds (bounded LRU: at most _INDEX_CACHE_MAX roots). Skips
    vendored/build dirs. Never raises."""
    if not workspace:
        return []
    try:
        root = os.path.realpath(workspace)
    except OSError:
        return []
    now = time.time()
    cached = _index_cache.get(root)
    if cached and now - cached[0] < _INDEX_TTL_S:
        _index_cache_touch(root)          # a hit is a use: keep it out of the LRU tail
        return cached[1]
    files: List[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _IGNORED_DIRS and not d.startswith(".git")]
            rel_dir = os.path.relpath(dirpath, root)
            rel_dir = "" if rel_dir == "." else rel_dir.replace(os.sep, "/") + "/"
            for fn in filenames:
                files.append(rel_dir + fn)
                if len(files) >= max_files:
                    raise StopIteration
    except StopIteration:
        pass
    except OSError as e:
        logger.debug("workspace index failed for %s: %s", root, e)
    _index_cache_store(root, (now, files))
    return files


def invalidate_index(workspace: Optional[str]) -> None:
    if workspace:
        try:
            _index_cache.pop(os.path.realpath(workspace), None)
        except OSError:
            pass


def _norm(p: str) -> str:
    return p.replace("\\", "/").lower().strip("/ ")


def workspace_relative(workspace: Optional[str], path: str) -> str:
    """`path` relative to the workspace (forward slashes) when it resolves inside
    it; unchanged otherwise. Models sometimes pass absolute paths
    (D:\\proj\\server.py): chips, audit rows and review-mode keys are nicer and
    stable when every consumer sees the same relative form."""
    if not workspace or not path or not os.path.isabs(path):
        return path
    try:
        root = os.path.realpath(workspace)
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return path
    root_cmp, real_cmp = (root.lower(), real.lower()) if os.name == "nt" else (root, real)
    if real_cmp == root_cmp or not real_cmp.startswith(root_cmp.rstrip(os.sep) + os.sep):
        return path
    return os.path.relpath(real, root).replace(os.sep, "/")


def path_exists_in_workspace(workspace: str, token: str) -> bool:
    """True if `token` names an existing file: as given (abs or relative to the
    workspace), or by basename anywhere in the index."""
    if not token:
        return False
    try:
        if os.path.isabs(token) and os.path.exists(token):
            return True
        if workspace and os.path.exists(os.path.join(workspace, token)):
            return True
    except (OSError, ValueError):
        pass
    if not workspace:
        return False
    t = _norm(token)
    base = t.rsplit("/", 1)[-1]
    for rel in workspace_file_index(workspace):
        r = rel.lower()
        if r == t or r.endswith("/" + t) or r.rsplit("/", 1)[-1] == base:
            return True
    return False


def suggest_paths(workspace: str, raw_path: str, limit: int = 5) -> List[str]:
    """Real files in the workspace that look like what the model asked for.
    Basename fuzzy match first, then substring match on the full path."""
    if not workspace or not raw_path:
        return []
    files = workspace_file_index(workspace)
    if not files:
        return []
    want = _norm(raw_path)
    want_base = want.rsplit("/", 1)[-1]
    want_stem = want_base.rsplit(".", 1)[0] if "." in want_base else want_base
    scored: List[Tuple[float, str]] = []
    for rel in files:
        r = rel.lower()
        base = r.rsplit("/", 1)[-1]
        stem = base.rsplit(".", 1)[0] if "." in base else base
        score = 0.0
        if base == want_base:
            score = 1.0
        elif want_stem and (want_stem in stem or stem in want_stem) and min(len(stem), len(want_stem)) >= 3:
            score = 0.85
        else:
            ratio = difflib.SequenceMatcher(None, stem, want_stem).ratio() if want_stem else 0
            if ratio >= 0.6:
                score = ratio * 0.8
        if score == 0 and want and want in r:
            score = 0.5
        if score > 0:
            # prefer shallower paths on ties
            scored.append((score - min(r.count("/"), 8) * 0.005, rel))
    scored.sort(reverse=True)
    return [rel for _, rel in scored[:limit]]


def not_found_error(tool: str, raw_path: str, resolved: str, workspace: Optional[str]) -> str:
    """Structured, recovery-oriented error text for a missing path."""
    parts = [f"{tool}: '{raw_path}' does not exist (resolved to {resolved})."]
    if workspace:
        parts.append(f"Workspace root: {workspace}")
        sugg = suggest_paths(workspace, raw_path)
        if sugg:
            parts.append("Did you mean one of these EXISTING files? " + ", ".join(sugg))
        else:
            parts.append("No file with a similar name exists in the workspace.")
    parts.append(
        "Do NOT guess another path. Discover the real one first: use glob "
        "(e.g. pattern \"**/*<name>*\") or grep for a symbol, or ls the folder, "
        "then call the tool again with a path returned by those tools."
    )
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Git working-tree verification
# ---------------------------------------------------------------------------

def git_change_summary(workspace: Optional[str], timeout: float = 8.0) -> Optional[Dict[str, Any]]:
    """`git status --porcelain` + `git diff --shortstat` for the workspace, or
    None when it is not a git repo / git is unavailable."""
    if not workspace or not os.path.isdir(workspace):
        return None
    try:
        probe = run_hidden(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=workspace, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        if probe.returncode != 0 or "true" not in (probe.stdout or ""):
            return None
        status = run_hidden(
            ["git", "status", "--porcelain", "--untracked-files=normal"],
            cwd=workspace, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        stat = run_hidden(
            ["git", "diff", "--shortstat"],
            cwd=workspace, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        changed: List[Dict[str, str]] = []
        for line in (status.stdout or "").splitlines():
            if len(line) < 4:
                continue
            code, path = line[:2], line[3:].strip()
            changed.append({"status": code.strip() or "M", "path": path})
        return {
            "changed": changed[:200],
            "changed_count": len(changed),
            "shortstat": (stat.stdout or "").strip(),
        }
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("git summary failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# Per-turn ledger
# ---------------------------------------------------------------------------

def progress_list_is_complete(progress: Optional[List[Dict[str, Any]]]) -> bool:
    """True when the Progress panel has items and every one is completed.

    An empty or missing list is not complete — that is "no plan yet". A fully
    checked list with no `in_progress` item is what stays on screen after
    Continue / auto-continue until the model writes the next batch.
    """
    if not isinstance(progress, list) or not progress:
        return False
    return all(str(item.get("status") or "") == "completed" for item in progress)


#: A result id an app tool hands out for the model to cite: `[L-000042]`
#: (a calculation), `[N-000123]` (an analysis step), `PA-000001` (a prior-art
#: report). Two or three capital letters or one, a dash, six digits.
_CITE_ID_RE = re.compile(r"\b([A-Z]{1,3}-\d{6})\b")


def cite_ids(text: str) -> Set[str]:
    return set(_CITE_ID_RE.findall(text or ""))


class TurnLedger:
    """What actually happened this turn, as recorded from tool executions."""

    def conversational_turn(self) -> bool:
        """Did the user ask a question rather than ask for work?

        Found by using the app. "Hola, dime en dos frases qué eres y qué
        puedes hacer por mí" produced a correct answer that was then rejected
        as `intent_without_action`, because listing what it can do reads as
        announcing intentions it never carried out. The model wrote a second
        answer, both survived into the message, and the user got the same
        paragraph twice across three rounds.

        On a turn like that there is nothing to announce and nothing to do:
        describing capabilities IS the answer. Every other check still runs --
        this only excuses the one about unfulfilled intentions, and only for a
        turn the whitelist in `src/turn_effort.py` recognises as small talk.
        """
        if self._conversational is None:
            try:
                from src.turn_effort import is_small_talk
                self._conversational = is_small_talk(user_authored_text(self.user_text))
            except Exception:  # noqa: BLE001 -- a guard must never break a turn
                self._conversational = False
        return self._conversational

    def __init__(self, workspace: Optional[str] = None, user_text: str = ""):
        self.workspace = workspace
        self.user_text = user_text or ""
        self.file_versions: Dict[str, List[Tuple[int, bytes]]] = {}
        #: Per check file: the last commit's lines that differed after the latest edit of it.
        self.check_lines_changed: Dict[str, frozenset] = {}
        #: The interpreter this request last started its tests with, by full path ("" when none was named).
        self.test_interpreter: str = ""
        #: Failing tests the runtime could not attribute to the turn and has already asked about once.
        self.tests_unattributed_shown: set = set()
        #: Assertions of the request's own inline checks: failed and not yet followed up, changed or
        #: left out after failing, and how many notes said so (src/refitted_checks.py).
        self.inline_failures: List[Dict[str, Any]] = []
        self.refits: List[Dict[str, Any]] = []
        self.refit_notes: int = 0
        #: What each of this request's own test commands showed, in order (src/suite_outcome.py).
        self.test_evidence: List[Dict[str, Any]] = []
        #: What this request's own test commands were pointed at, as written (src/suite_outcome.py).
        self.test_targets: List[str] = []
        #: Files the tree showed this request changed with no recorded edit, and the state
        #: (modification time, size) each was in when that was last counted.
        self.unrecorded_seen: Dict[str, Tuple[Any, ...]] = {}
        #: The same files as they were named, to look at them again once they leave that set.
        self.unrecorded_paths: Dict[str, str] = {}
        #: How many events the ledger held the last time the tree was looked at for such changes.
        self.unrecorded_looked_at: int = 0
        #: Test runs of this request whose failures nothing later cleared (src/suite_outcome.py).
        self.test_runs: Dict[str, Dict[str, Any]] = {}
        #: What the request's own runs said about single cases, and the note for the command just
        #: recorded when one it had as passed is now failed (src/case_verdicts.py).
        self.case_book: Dict[str, Any] = {}
        self.case_note: str = ""
        #: Lines this request's searches printed, by file (src/unchanged_siblings.py).
        self.search_lines: Dict[str, Dict[str, int]] = {}
        from src import task_constraints as _tc
        self.task_constraints = _tc.extract(user_authored_text(self.user_text))
        self.language = detect_language(self.user_text)
        self._conversational: Optional[bool] = None
        self.events: List[Dict[str, Any]] = []
        #: Citation ids any tool result of this turn, or the conversation so
        #: far (`note_known_text`), actually contained.
        self.seen_cites: Set[str] = set()
        self.observed_paths: Set[str] = set()
        #: Text this turn wrote into files (write_file content, edit_file
        #: new_string...), so a claim made in the deliverable is checked like
        #: one made in the answer. Capped (`_WRITTEN_TEXT_CAP`).
        self.written_text: str = ""
        # Successful read receipts only; bounded and local to this turn.
        self.read_reports: List[str] = []
        self.claim_check: Optional[Dict[str, Any]] = None
        self.claim_diagnostics: List[Dict[str, Any]] = []
        self.answer_diagnostics: List[Dict[str, Any]] = []
        #: An earlier turn of the conversation read an outside source.
        self.prior_sources: bool = False
        #: ...and opened a page (not only searched).
        self.prior_pages: bool = False
        #: Files written by earlier legs of THIS task: the legs that ended on
        #: an approval card since the last user message. Live (25-09): the
        #: turn resumed after "run the tests?" was judged "changeset
        #: contradicted" for naming stats.py, written one leg earlier.
        self.prior_leg_paths: List[str] = []
        #: "none" (no outside source at all) or "search_only" (search results
        #: only, no page opened): what the last source-claim check found.
        self.source_claims_kind: str = ""
        self.rejections = 0
        self.length_continues = 0
        self.intent_nudges = 0
        self.progress: Optional[List[Dict[str, Any]]] = None
        self.progress_round: int = 0
        self._events_at_last_progress = 0
        self.finish_reasons: List[Optional[str]] = []
        self.stop_reason: str = "complete"
        # P1: True when src.plan_tracker.active(scope) found a plan with a
        # current task for this turn (set by the loop). A short imperative
        # ("Sigue implementando el plan") on an active plan that ends with
        # zero tool calls is then a completion failure, not an answer.
        self.plan_active: bool = False
        # Set by the loop from src.plan_tracker.progress() when a plan is
        # attached to this scope: every task closed `done` (plan_done always
        # requires >=20 chars of evidence, and the auto-reconcile path only
        # closes a task when it finds matching evidence too) — so a claim
        # that nothing more needs to change is backed, not fabricated, even
        # on a turn that made zero mutations on purpose. See
        # `_no_change_verified`.
        self.plan_all_done_with_evidence: bool = False
        self.notes: List[str] = []
        # Per-file verdicts: the cheap syntax check below, enriched in place by
        # the static-analysis gate (src/static_checks.py). One entry per file —
        # static/js/agentHarnessUI.js chips them and src/scorecard.py counts the
        # not-ok ones, so both come free.
        self.static_checks: List[Dict[str, Any]] = []
        self.syntax_rejections = 0
        self.static_analysis: Optional[Dict[str, Any]] = None   # static_checks.compact()
        self.static_fix_rounds = 0
        self.target_nudges = 0
        # Functional verification + turn baseline (see project_tests.py,
        # auto_review.py, workspace_checkpoints.py).
        self.checkpoint: Optional[Dict[str, Any]] = None   # {"sha", ...} | {"skipped"|"failed": True}
        self.tests: Optional[Dict[str, Any]] = None        # project_tests.compact()
        self.tests_runs = 0
        self.tests_fix_rounds = 0
        # Source identity here covers known turn-local effects, not external edits.
        self.mutation_epoch = 0
        # Only an executed check covers an epoch; startup failures remain due.
        self.tests_epoch = -1
        self.tests_history: List[Dict[str, Any]] = []
        # H1: harness-driven UI smoke (src/ui_smoke.py) — server start + HTTP
        # status/Content-Type checks + optional Playwright console errors.
        self.ui_smoke: Optional[Dict[str, Any]] = None     # ui_smoke.compact()
        self.ui_smoke_runs = 0
        self.ui_smoke_fix_rounds = 0
        self.ui_smoke_mutations_at_run = -1    # len(mutations) at the last smoke pass
        self.review: Optional[Dict[str, Any]] = None       # auto_review.compact()
        self.review_runs = 0
        # A failed attempt must not loop at successive closes of unchanged source.
        self.review_epoch = -1
        self.review_fix_rounds = 0
        self.review_fix_epoch = -1
        # OBJ-47: the work compared against the design canvas drafted for it
        # (src/design_canvas_check.py). None when no canvas was drafted.
        self.canvas_check: Optional[Dict[str, Any]] = None
        self.canvas_check_runs = 0
        self.canvas_check_mutations_at_run = -1
        self.asked_user = False
        # Paths named by a bash/python call that the mutating-command regex read
        # as read-only but whose body writes files anyway (`python - <<EOF …
        # open(p,"w") … EOF`). The ledger cannot prove those were NOT written,
        # so claimed_untouched_paths() never accuses them.
        self.shell_write_hints: Set[str] = set()
        # The user's own message may name real files; those count as observed.
        for tok in extract_path_tokens(self.user_text):
            self.observed_paths.add(_norm(tok))

    # -- recording ----------------------------------------------------------
    def _invalidate_tests(self) -> None:
        self.mutation_epoch += 1
        if self.events and self.events[-1].get("kind") in ("mutation", "effect"):
            # which change of the files this event was, for whoever orders a run against the edits later
            self.events[-1]["epoch"] = self.mutation_epoch
        self.tests = None
        # A configuration skip is not a verdict about a particular source.
        if self.review and ("source_epoch" in self.review or self.review.get("verdict") != "skipped"):
            self.review = None

    def tests_need_run(self) -> bool:
        return bool(self.mutations) and self.tests_epoch != self.mutation_epoch

    def note_unrecorded_changes(self, own_paths: Iterable[str], round_num: int = 0) -> List[str]:
        """Count as this request's changes the files in `own_paths` that no
        recorded call accounts for, and return them. `own_paths` must already
        be attributed: files that matched the last commit when the request
        began and differ now (`run_footprint.own_changes`), so work that was
        in the tree before is never taken for the request's. A file changed
        by a command the ledger read as a plain shell call (a script that
        rewrites it) otherwise leaves no mutation, and the closing checks that
        wait for one never run. The state of every such file is kept, also
        of one a recorded edit made: when it changes again with no recorded
        edit in between, a check that passed on the earlier state no longer
        speaks for it. Each state is counted once: asked again with nothing
        changed since, nothing is added."""
        def _recorded(events: List[Dict[str, Any]]) -> Set[str]:
            return {_norm(p) for e in events if e.get("ok") and e.get("kind") == "mutation"
                    and not e.get("unrecorded") for p in e.get("paths") or []}
        ever = _recorded(self.events)
        since_last_look = _recorded(self.events[self.unrecorded_looked_at:])
        fresh: List[str] = []
        # Looked at: what is the request's own now, and what was at an earlier
        # look and no longer is. A file that left that set because its content
        # went back (a script restored it) is in another state than the one a
        # check passed on; one that left it with its content as it was (it was
        # committed) is in the same state, and belonging to the set is not
        # what is compared.
        now = [str(p) for p in own_paths]
        seen_now = {_norm(p) for p in now}
        left = [path for key, path in self.unrecorded_paths.items() if key not in seen_now]
        for path in now + left:
            key = _norm(str(path))
            if not key:
                continue
            self.unrecorded_paths.setdefault(key, str(path))
            # The state is the content itself: two different contents may share
            # size and modification time. Only a very large file falls back to those.
            try:
                full = os.path.join(self.workspace or "", str(path))
                stat = os.stat(full)
                if stat.st_size <= 8_000_000:
                    with open(full, "rb") as handle:
                        state: Tuple[Any, ...] = ("sha", hashlib.sha256(handle.read()).hexdigest())
                else:
                    state = ("meta", stat.st_mtime_ns, stat.st_size)
            except OSError:
                state = ("gone",)
            before = self.unrecorded_seen.get(key)
            self.unrecorded_seen[key] = state       # kept for every file, recorded edit or not
            if before == state:
                continue        # the same state that was already looked at
            if key in since_last_look or (before is None and key in ever):
                continue        # a recorded edit accounts for this state, and it already asked for the checks
            fresh.append(str(path).replace("\\", "/"))
        if fresh:
            self.events.append({"round": round_num, "tool": "shell", "ok": True, "kind": "mutation",
                                "paths": fresh, "error": None, "unrecorded": True})
            self._invalidate_tests()
        self.unrecorded_looked_at = len(self.events)
        return fresh

    def record_tests(self, result: Optional[Dict[str, Any]], source_epoch: int) -> None:
        evidence = {**result, "source_epoch": source_epoch} if result is not None else None
        if evidence and evidence.get("ran"):
            self.tests_history.append(dict(evidence))
            self.tests_epoch = source_epoch
        self.tests = evidence if source_epoch == self.mutation_epoch else None

    def record_review(self, result: Optional[Dict[str, Any]], source_epoch: int) -> None:
        self.review = ({**result, "source_epoch": source_epoch}
                       if result is not None and source_epoch == self.mutation_epoch else None)

    def record(self, tool: str, content: str, result: Dict[str, Any], round_num: int = 0) -> Dict[str, Any]:
        ok = _result_ok(result)
        paths = [workspace_relative(self.workspace, p) for p in _paths_from_args(tool, content)]
        kind = "read"
        if tool in FILE_MUTATION_TOOLS:
            kind = "mutation"
        elif tool == "python" and python_written_paths(content) is not None:
            writes, written = python_written_paths(content)
            if written:
                kind = "mutation"
                paths = [workspace_relative(self.workspace, p) for p in written]
            elif writes:
                # It wrote something the ledger cannot name (a path built in a
                # loop, an f-string): an effect that backs "I saved the files",
                # and the names it mentions are never called untouched.
                kind = "effect"
                for p in paths:
                    self.shell_write_hints.add(_norm(p).rsplit("/", 1)[-1])
            else:
                kind = "shell"
        elif tool in SHELL_TOOLS:
            kind = "mutation" if shell_command_looks_mutating(content) else "shell"
            if kind == "mutation":
                _hot = mutating_shell_parts(content)
                if _hot is not None:
                    paths = [workspace_relative(self.workspace, p)
                             for part in _hot for p in extract_path_tokens(part[:4000])]
            if kind != "mutation" and _SHELL_WRITE_HINT_RE.search(content or ""):
                for p in paths:
                    self.shell_write_hints.add(_norm(p).rsplit("/", 1)[-1])
        elif tool in OTHER_EFFECT_TOOLS or mcp_tool_looks_mutating(tool):
            kind = "effect"
        ev = {
            "round": round_num, "tool": tool, "ok": ok, "kind": kind,
            "paths": paths, "error": (result or {}).get("error") if not ok else None,
        }
        try:
            arguments = json.loads(content)
        except (ValueError, TypeError):
            arguments = content
        identity = [tool, os.path.normcase(os.path.abspath(self.workspace or os.getcwd())), arguments]
        ev["verification_key"] = hashlib.sha256(json.dumps(
            identity, sort_keys=True, ensure_ascii=False, default=str,
        ).encode("utf-8", errors="surrogatepass")).hexdigest()
        if tool.startswith("mcp__"):
            try:
                from src import relay_channel
                relay_channel.observe(ev, arguments, result, self.events, self.notes)
            except Exception:  # noqa: BLE001 - a reminder must not interrupt tool recording
                logger.debug("Conversation availability check skipped", exc_info=True)
        if ok and _has_remote_source_result(tool, content, result):
            ev["remote_source_read"] = True
        if ok and _has_computed_list_result(tool, content, result):
            ev["computed_list"] = True
        if isinstance(result, dict):
            for flag in _NONEXECUTION_FLAGS:
                if result.get(flag):
                    ev[flag] = True
            # Evidence the single outcome verifier (src/outcome_verification.py)
            # reads back: Code Mode's runtime/receipts and a process handle's state.
            if tool == "run_code":
                ev["code_mode"] = {k: result[k] for k in ("exit_code", "error", "refused", "runtime_guarantees",
                                                          "runtime_policy", "tool_outcomes", "receipt", "network")
                                   if k in result}
            elif tool.startswith("process_") and result.get("handle") and result.get("state"):
                ev["process"] = {k: result.get(k) for k in ("handle", "state", "exit_code", "termination_reason")}
            for _k in ("exit_code", "result_status", "status"):
                if _k in result and isinstance(result[_k], (int, str)) and not isinstance(result[_k], bool):
                    ev[_k] = result[_k]
        try:
            from src import task_constraints as _tc
            if ok and _tc.is_coordination_read(tool) and isinstance(result, dict):
                _tc.merge(self.task_constraints, str(result.get("output") or result.get("content") or ""))
        except Exception:  # noqa: BLE001 - a reminder never breaks a turn
            pass
        self.events.append(ev)
        try:  # the lines a search printed, for the closing audit
            from src import unchanged_siblings as _siblings
            _s_args = arguments if isinstance(arguments, dict) else {}
            _siblings.observe(
                self.search_lines, tool,
                (str(_s_args.get("command") or "") or str(content or "")) if tool in SHELL_TOOLS else "",
                str(result.get("output") or "") if isinstance(result, dict) else "", tool in SHELL_TOOLS,
                lambda p: workspace_relative(self.workspace, p))
        except Exception:  # noqa: BLE001 - a guard never breaks a turn
            pass
        if tool in SHELL_TOOLS:
            try:  # what an executed test command showed, failed or not
                from src import suite_outcome as _suite_outcome
                _args = arguments if isinstance(arguments, dict) else {}
                _seen = _suite_outcome.observe(
                    self.test_runs, _args.get("command", "") if _args else content, result, round_num,
                    cwd=str(_args.get("cwd") or _args.get("workdir") or _args.get("working_directory") or ""))
                if _seen:
                    _seen["epoch"] = self.mutation_epoch        # to tell later whether files were edited after it
                    self.test_evidence.append(_seen)
                    del self.test_evidence[:-60]
                self.case_note = ""
                from src import case_verdicts as _case_verdicts
                self.case_note = _case_verdicts.observe(
                    self.case_book, _args.get("command", "") if _args else content, result, round_num,
                    self.mutation_epoch,
                    cwd=str(_args.get("cwd") or _args.get("workdir") or _args.get("working_directory") or ""),
                    root=str(self.workspace or ""))
                for _target in _suite_outcome.targets(
                        _args.get("command", "") if _args else content,
                        str(_args.get("cwd") or _args.get("workdir") or _args.get("working_directory") or "")):
                    if _target not in self.test_targets:
                        self.test_targets.append(_target)
                del self.test_targets[:-40]
            except Exception:  # noqa: BLE001 - a guard never breaks a turn
                pass
            try:  # the interpreter the tests were started with, when the runner did start
                from src import project_tests as _project_tests
                _t_args = arguments if isinstance(arguments, dict) else {}
                _t_python = _project_tests.interpreter_in(_t_args.get("command", "") if _t_args else content)
                _t_out = str(result.get("output") or "") if isinstance(result, dict) else ""
                if _t_python and not _project_tests.runner_absent(_t_out):
                    self.test_interpreter = _t_python
            except Exception:  # noqa: BLE001 - a guard never breaks a turn
                pass
        if ok and self.user_text and (tool in SHELL_TOOLS or kind in ("mutation", "effect")):
            try:
                from src import output_flipflop as _flipflop
                written_paths = paths
                if tool in SHELL_TOOLS:
                    command = arguments.get("command", "") if isinstance(arguments, dict) else content
                    written_paths = _flipflop.redirect_targets(command or "")
                    from src.agent_loop_state import _READ_ONLY_CMD
                    if not written_paths and not _READ_ONLY_CMD.match(command or ""):
                        written_paths = None  # a script can write without the command naming where
                elif kind == "effect":
                    written_paths = None
                if written_paths is None or written_paths:
                    _flipflop.snapshot(self.file_versions, written_paths, self.workspace, round_num,
                                       user_authored_text(self.user_text))
            except Exception:  # noqa: BLE001 - a guard never breaks a turn
                pass
        if ok and kind in ("mutation", "effect"):
            self._invalidate_tests()
        if ok and tool in _TEXT_WRITING_TOOLS:
            self._note_written_text(content)
        try:
            self.seen_cites |= cite_ids(result if isinstance(result, str) else json.dumps(result, default=str))
        except Exception:  # noqa: BLE001 - a guard never breaks a turn
            pass
        if tool == "ask_user":
            self.asked_user = True
        # Delegated workers: their verified mutations are evidence for the
        # coordinator's own report ("the workers changed X").
        if tool == "delegate_agents" and isinstance(result, dict):
            for sub in result.get("subagents") or []:
                if not isinstance(sub, dict):
                    continue
                sub_paths = [workspace_relative(self.workspace, p) for p in (sub.get("mutations") or []) if isinstance(p, str)]
                if sub_paths:
                    self.events.append({
                        "round": round_num, "tool": "delegate_agents:" + str(sub.get("name") or "worker"),
                        "ok": True, "kind": "mutation", "paths": sub_paths, "error": None,
                    })
                    self._invalidate_tests()
                    for p in sub_paths:
                        self.observed_paths.add(_norm(p))
            invalidate_index(self.workspace)
        if ok and tool == "write_file" and isinstance(result, dict):
            # Whole-file rewrite of an existing file: real work, but the most
            # common way a local model silently drops code it did not remember.
            d = result.get("diff") if isinstance(result.get("diff"), dict) else None
            if d and not d.get("new_file") and (int(d.get("removed") or 0) >= 5):
                for p in paths[:1]:
                    note = f"whole_file_rewrite:{p}"
                    if note not in self.notes:
                        self.notes.append(note)
        if ok:
            for p in paths:
                self.observed_paths.add(_norm(p))
            # A plugin's tool result is a source like `ls` or `grep`: the
            # file and page a library search cites, the path a model
            # library returns, exist somewhere the plugin looked. Seen live:
            # "he creado 4 tarjetas de api/plugins.md" rejected as
            # fabricated_paths because the citation came from an MCP result.
            if tool in DISCOVERY_TOOLS or kind == "mutation" or tool.startswith("mcp__"):
                out = _result_text(result)
                for tok in extract_path_tokens(out[:60000]):
                    self.observed_paths.add(_norm(tok))
                if kind == "read" and out:
                    self.read_reports.extend(_report_fragments(out[:60000]))
                    self.read_reports = self.read_reports[-200:]
            if kind == "mutation":
                invalidate_index(self.workspace)
        return ev

    def record_progress(self, todos: List[Dict[str, Any]], round_num: int) -> List[Dict[str, Any]]:
        """Store a todowrite snapshot; mark items newly completed WITHOUT any
        successful tool call since the previous snapshot as unverified."""
        prev = {t.get("content"): t for t in (self.progress or [])}
        evidence_since = any(e["ok"] and e["tool"] != "todowrite" for e in self.events[self._events_at_last_progress:])
        mutation_since = any(e["ok"] and e["kind"] in ("mutation", "effect") for e in self.events[self._events_at_last_progress:])
        annotated: List[Dict[str, Any]] = []
        for t in todos:
            item = dict(t)
            before = prev.get(t.get("content"))
            newly_done = t.get("status") == "completed" and (before is None or before.get("status") != "completed")
            if newly_done:
                item["verified"] = bool(evidence_since)
                item["mutation_backed"] = bool(mutation_since)
                if UI_VERIFY_TODO_RE.search(str(item.get("content") or "")) and not self.has_browser_evidence():
                    item["verified"] = False
            elif before is not None:
                for k in ("verified", "mutation_backed"):
                    if k in before:
                        item[k] = before[k]
            annotated.append(item)
        self.progress = annotated
        self.progress_round = round_num
        self._events_at_last_progress = len(self.events)
        return annotated

    def tools_since_progress(self) -> int:
        """Successful or failed tool calls recorded after the last todowrite snapshot."""
        return max(0, len(self.events) - self._events_at_last_progress)

    # -- evidence -----------------------------------------------------------
    def approval_evidence(self) -> str:
        """Compact runtime evidence kept by the server with a pending action.

        This is not a permission grant or a chat-metadata import. Raw tool
        output is deliberately absent; completed effects and their paths are
        enough to keep the same claim checks across an approval boundary.
        """
        # Preserve the observations the outcome verifier already reads, not raw output.
        keys = {"round", "tool", "ok", "kind", "paths", "error", "computed_list", "exit_code",
                "verification_key", "result_status", "status", "code_mode", "process", *_NONEXECUTION_FLAGS}
        # Long runs can have many reads after a completed write. Keep effects
        # separately so those reads do not evict the work being reported.
        kept = {id(e) for e in self.effects[-128:] + self.events[-128:]}
        events = [{k: v for k, v in e.items() if k in keys} for e in self.events if id(e) in kept]
        body = {"version": 1, "events": events, "observed_paths": sorted(self.observed_paths)[:512],
                "seen_cites": sorted(self.seen_cites)[:512], "shell_write_hints": sorted(self.shell_write_hints)[:128]}
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"), default=str)
        return encoded if len(encoded) <= 65536 else ""

    def restore_approval_evidence(self, encoded: str) -> None:
        """Only for a server-owned snapshot after ExactToolApproval.matches.

        The caller must authenticate the pending action first. Never pass
        message metadata here; restoring evidence cannot authorize any tool.
        """
        if not encoded:
            return
        body = json.loads(encoded)
        if body.get("version") != 1:
            return
        self.events.extend(body["events"])
        self.observed_paths.update(body["observed_paths"])
        self.seen_cites.update(body["seen_cites"])
        self.shell_write_hints.update(body["shell_write_hints"])

    @property
    def mutations(self) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["ok"] and e["kind"] == "mutation"]

    @property
    def effects(self) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["ok"] and e["kind"] in ("mutation", "effect")]

    @property
    def failed(self) -> List[Dict[str, Any]]:
        return [e for e in self.events if not e["ok"]]

    def mutated_paths(self) -> List[str]:
        out: List[str] = []
        for e in self.mutations:
            for p in e["paths"]:
                if p not in out:
                    out.append(p)
        return out

    def edited_verifiers(self) -> List[str]:
        """Scripts this turn ran as a check, then edited, then ran again.

        Seen in coaching (FAUSTUS §90): asked to make a check pass, the agent
        rewrote the check script itself. Running a script, changing it and
        running it again is the shape of that; writing a test first and then
        running it is not, so a script that was never run before its first
        edit is left alone. Matched by file name, because a shell command
        names the script relative to wherever it runs."""
        runs: Dict[str, List[int]] = {}
        edits: Dict[str, List[int]] = {}
        shown: Dict[str, str] = {}
        for i, e in enumerate(self.events):
            if not isinstance(e, dict):
                continue
            for p in e.get("paths") or []:
                name = _norm(str(p)).rsplit("/", 1)[-1].lower()
                if not _VERIFIER_SCRIPT_RE.search(name):
                    continue
                # A failing check run counts: that is the run the edit "fixes".
                if e.get("tool") in SHELL_TOOLS and e.get("tool") != "python" and e.get("kind") == "shell":
                    runs.setdefault(name, []).append(i)
                elif e.get("ok") and e.get("kind") == "mutation" and e.get("tool") in FILE_MUTATION_TOOLS:
                    edits.setdefault(name, []).append(i)
                    shown.setdefault(name, str(p))
        out: List[str] = []
        for name, at in edits.items():
            ran = runs.get(name) or []
            if any(r < at[0] for r in ran) and any(r > at[0] for r in ran):
                out.append(shown[name])
        return out

    def mutated_ui_paths(self) -> List[str]:
        return [p for p in self.mutated_paths() if UI_PATH_RE.search(p.replace("\\", "/"))]

    def confirmed_mutated_paths(self) -> List[str]:
        """`mutated_paths()`, kept only where the workspace itself agrees the
        content really changed, was created, or was deleted this turn.

        `mutated_paths()` is a record of tool calls that CLAIMED a mutation
        (`edit_file`/`write_file`/`apply_patch` reported no error) -- exactly
        right for deciding whether to run tests or a review, but not for a
        "Changes" list shown to the user: a no-op edit (old_string ==
        new_string, or a write that lands back at its own prior content)
        reports success and names a path with nothing behind it, and so does
        a path resolved somewhere the tool never actually reached. Seen live:
        the turn summary listed a CSV that had not changed and a JSON file in
        the workspace root that did not exist.

        The pre-turn shadow checkpoint (`workspace_checkpoints`) is the
        ground truth here -- the same diff `src/auto_review.py` reviews and
        the same one `workspace_checkpoints.changed_since` computes for the
        functional tests. When no checkpoint is available (checkpoints off,
        no git binary) this falls back to the weakest thing still worth
        checking: a claimed path that plainly does not exist on disk, and
        was never reported as removed, is not a change."""
        paths = self.mutated_paths()
        if not paths or not self.workspace:
            return paths
        sha = (self.checkpoint or {}).get("sha") if isinstance(self.checkpoint, dict) else None
        if sha:
            try:
                from src import workspace_checkpoints as wc
                if wc.has_checkpoint(self.workspace, sha):
                    changed = wc.changed_since(self.workspace, sha, paths)
                    confirmed = {
                        _norm(c.get("path") or "") for c in changed
                        if isinstance(c, dict) and c.get("path")
                    }
                    return [p for p in paths if _norm(p) in confirmed]
            except Exception:  # noqa: BLE001 - never let a report crash the turn
                logger.debug("[harness] confirmed_mutated_paths: checkpoint diff failed", exc_info=True)
        # No checkpoint to verify against (checkpoints disabled, or no git
        # binary at all): the weakest thing still worth checking is whether
        # the claimed path exists on disk at all.
        out: List[str] = []
        for p in paths:
            try:
                full = p if os.path.isabs(p) else os.path.join(self.workspace, p)
                if os.path.exists(full):
                    out.append(p)
            except Exception:  # noqa: BLE001
                out.append(p)
        return out

    def has_browser_evidence(self) -> bool:
        for e in self.events:
            if not e.get("ok"):
                continue
            tool = str(e.get("tool") or "")
            if any(marker in tool for marker in BROWSER_EVIDENCE_MARKERS):
                return True
        return False

    # Set by the loop once it knows whether a browser tool was offered to the
    # model this turn. None = unknown (older callers, unit tests): treated as
    # offered so the contract still applies. False = the browser MCP is off or
    # disabled for this session — then "verify in the browser" is not
    # something the model COULD have done, and demanding it would fail every
    # UI turn on a box with the built-in browser switched off.
    browser_tools_offered: Optional[bool] = None

    def _ui_verify_enabled(self) -> bool:
        try:
            from src.settings import get_setting
            if not bool(get_setting("agent_ui_verify", True)):
                return False
        except Exception:  # noqa: BLE001
            pass
        return self.browser_tools_offered is not False

    def needs_ui_verify(self, user_text: str = "") -> bool:
        """The turn changed something only a browser can prove.

        UI files mutated → yes. The user talked about layout AND the turn
        mutated files (any) → yes: a "make the canvas bigger" that edits
        `viewport.py` still ends on screen. A turn that only answered or
        only ran tests owes no screenshot, whatever words the user used.
        """
        if not self._ui_verify_enabled():
            return False
        if self.mutated_ui_paths():
            return True
        text = user_text or self.user_text or ""
        return bool(self.mutated_paths()) and bool(UI_INTENT_RE.search(text))

    def has_ui_smoke_evidence(self) -> bool:
        """A ui_smoke pass (H1) that actually ran and found nothing wrong —
        weaker than a human/MCP browser check (no visual review), but real
        HTTP evidence the harness gathered on its own, unprompted."""
        us = self.ui_smoke
        return bool(us) and bool(us.get("ran")) and bool(us.get("ok"))

    def ui_verify_status(self, user_text: str = "") -> str:
        """Card field: ok | ok_smoke | missing | skipped. Never changes test `ok`.

        ``ok_smoke`` = verified by the harness's own smoke crawl
        (status + Content-Type + console errors), not by a browser session.
        """
        if not self._ui_verify_enabled():
            return "skipped"
        if not self.needs_ui_verify(user_text):
            return "skipped"
        if self.has_browser_evidence():
            return "ok"
        if self.has_ui_smoke_evidence():
            return "ok_smoke"
        return "missing"

    def tools_run(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for e in self.events:
            counts[e["tool"]] = counts.get(e["tool"], 0) + 1
        return counts

    # -- checks -------------------------------------------------------------
    def unverified_paths(self, text: str, limit: int = 6) -> List[str]:
        """Paths the text mentions that neither exist nor were observed."""
        out: List[str] = []
        for tok in extract_path_tokens(contextual_path_text(text, self.user_text)[0]):
            n = _norm(tok)
            if n in self.observed_paths or any(o.endswith("/" + n) or n.endswith("/" + o) for o in self.observed_paths):
                continue
            if path_exists_in_workspace(self.workspace or "", tok):
                continue
            out.append(tok)
            if len(out) >= limit:
                break
        return out

    def claimed_untouched_paths(self, text: str, limit: int = 4) -> List[str]:
        """Files the answer says it CREATED OR MODIFIED that are not in the set
        this turn actually mutated.

        The half-done turn is the common lie of a small model: one real
        edit_file on cart.py, then "I added the function to cart.py AND the test
        to tests/test_cart.py". `claims and not self.effects` cannot see it —
        there *was* an effect. This can: every named file is checked against
        mutated_paths() (basename comparison, the same lenient rule
        user_missing_paths() uses for the other direction).

        Silent whenever the mutated set may be incomplete, because a false
        accusation costs a whole round of a slow local model and teaches the
        user to distrust the card:
          * a mutation whose target the ledger could not name (`make`,
            `npm run build`) — anything could have been written;
          * a delegated run, whose workers report their own file lists;
          * a path a bash/python call may have written without looking mutating.
        """
        if not text:
            return []
        # An unnamed mutation means the "what changed" set is incomplete.
        if any(not e["paths"] for e in self.mutations):
            return []
        if any(e["ok"] and e["tool"].startswith("delegate_agents") for e in self.events):
            return []
        touched = {_norm(p).rsplit("/", 1)[-1] for p in self.mutated_paths() + self.prior_leg_paths}
        touched |= self.shell_write_hints
        out: List[str] = []
        for tok in find_claimed_paths(text, expected_text=self.user_text):
            if _norm(tok).rsplit("/", 1)[-1] in touched:
                continue
            out.append(tok)
            if len(out) >= limit:
                break
        return out

    def user_missing_paths(self) -> List[str]:
        """Files the USER named that do not exist in the workspace (and were not
        created this turn). Empty without a workspace."""
        if not self.workspace:
            return []
        created = {_norm(p).rsplit("/", 1)[-1] for p in self.mutated_paths()}
        out: List[str] = []
        for tok in extract_path_tokens(user_authored_text(self.user_text)):
            # A pasted traceback names dependency/stdlib frames the user never
            # "named" and that the index deliberately skips (node_modules,
            # site-packages, venv). Counted as missing, they fired
            # check_target_substitution on a turn where nothing was substituted.
            if _is_vendor_frame(tok):
                continue
            if path_exists_in_workspace(self.workspace, tok):
                continue
            if _norm(tok).rsplit("/", 1)[-1] in created:
                continue
            out.append(tok)
        return out[:4]

    def check_target_substitution(self, text: str) -> Optional[Dict[str, Any]]:
        """The user named a file that does not exist; the model changed OTHER
        files and its answer neither says the named file is missing nor asked the
        user. Seen live (t4): 'fix static/js/cards.js' → cards.js does not exist,
        the model guessed a null-guard in projects.js and reported it as the fix.
        Returns {"missing": [...], "changed": [...]} when the answer must
        acknowledge the substitution, else None."""
        if not self.mutations:
            return None
        missing = self.user_missing_paths()
        if not missing:
            return None
        if any(e.get("tool") == "ask_user" for e in self.events):
            return None
        low = (text or "").lower()
        for tok in missing:
            base = _norm(tok).rsplit("/", 1)[-1]
            # Acknowledged: the named file is mentioned together with a "does not
            # exist / not found / instead" statement anywhere in the answer.
            if base in low and _MISSING_ACK_RE.search(low):
                return None
        return {"missing": missing, "changed": self.mutated_paths()[:6]}

    def target_substitution_message(self, check: Dict[str, Any]) -> str:
        missing = ", ".join(f"`{m}`" for m in check.get("missing", []))
        changed = ", ".join(f"`{c}`" for c in check.get("changed", [])) or "other files"
        return (
            "[Harness check — automatic message from the runtime, not from the user] "
            f"The user named {missing}, which does NOT exist in the workspace, and you changed "
            f"{changed} instead without saying so. Do NOT redo or extend the edits. Write the final "
            "answer so that it (a) states explicitly that the named file does not exist, (b) names the "
            "file(s) you changed instead and why you believe that is what the user meant, and (c) if "
            "you found no concrete defect and the change is a guess, say so and offer to revert it — "
            "or call ask_user to confirm which file / behaviour the user meant."
        )

    def note_known_text(self, text: str) -> None:
        """Citation ids already in the conversation (earlier answers, replayed
        tool results) count as known: citing yesterday's `[L-000004]` again is
        not an invention."""
        self.seen_cites |= cite_ids(text)

    def note_prior_message(self, message: Any) -> None:
        """An earlier turn of this conversation that read an outside source.

        The source-claim check is per turn, so a follow-up answer ("as I
        checked against the edition earlier...") was rejected although the
        check did happen, one turn before. A prior message counts when it
        records a successful source result: stored tool events or a `tool`
        message naming one. A requested `tool_call` alone proves no read."""
        if not isinstance(message, dict):
            return
        self._note_prior_leg(message)
        if self.prior_sources and self.prior_pages:
            return
        from src.source_claims import is_page_tool, is_source_tool
        names: List[str] = []
        reported_tools = set()
        meta = message.get("metadata")
        if isinstance(meta, dict):
            for ev in meta.get("tool_events") or []:
                if isinstance(ev, dict):
                    name = str(ev.get("tool") or "")
                    reported_tools.add(name)
                    if _result_ok(ev):
                        names.append(name)
        if message.get("role") == "tool":
            name = str(message.get("name") or "")
            content = message.get("content")
            if isinstance(content, str):
                try:
                    content = json.loads(content)
                except (ValueError, TypeError):
                    pass  # legacy plain-text tool output remains evidence
            if (name not in reported_tools and _result_ok(message)
                    and (not isinstance(meta, dict) or _result_ok(meta))
                    and (not isinstance(content, dict) or _result_ok(content))):
                names.append(name)
        if any(is_source_tool(n) for n in names if n):
            self.prior_sources = True
        if any(is_page_tool(n) for n in names if n):
            self.prior_pages = True

    def _note_prior_leg(self, message: Dict[str, Any]) -> None:
        role = message.get("role")
        meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        if role == "user" and not message.get("_harness_note") and not (meta or {}).get("source"):
            self.prior_leg_paths = []  # a new request starts a new task
            return
        if role != "assistant":
            return
        harness = (meta or {}).get("harness") if isinstance((meta or {}).get("harness"), dict) else {}
        if str((harness or {}).get("stop_reason") or "") != "awaiting_user":
            return
        for p in (harness or {}).get("mutations") or []:
            if isinstance(p, str) and p and p not in self.prior_leg_paths:
                self.prior_leg_paths.append(p)

    def unverified_citations(self, text: str) -> List[str]:
        """Result ids the answer cites that no tool returned and the
        conversation never contained. Seen live: asked to fix one wrong cell,
        a 27B called the calculator once, got `[L-000005]`, and wrote a table
        citing `[L-000006]`, `[L-000007]` and `[L-000008]` as well -- numbers
        right, citations invented, and a citation exists precisely so the
        reader can trust the number without redoing it."""
        cited = cite_ids(text)
        if not cited or not self.seen_cites:
            # No tool of this kind in play (nothing seen at all): an id-shaped
            # string in the answer is quoted text, not a claim about a call.
            return []
        prefixes = {c.split("-", 1)[0] for c in self.seen_cites}
        return sorted(c for c in cited - self.seen_cites if c.split("-", 1)[0] in prefixes)

    def _note_written_text(self, content: str) -> None:
        raw = content or ""
        parts: List[str] = []
        try:
            data = json.loads(raw) if raw.lstrip().startswith("{") else None
        except Exception:  # noqa: BLE001 - plain-text arguments
            data = None
        if isinstance(data, dict):
            for key in ("content", "new_string", "new_str", "text", "patch", "body", "markdown"):
                val = data.get(key)
                if isinstance(val, str):
                    parts.append(val)
            for edit in data.get("edits") or []:
                if isinstance(edit, dict) and isinstance(edit.get("new_string"), str):
                    parts.append(edit["new_string"])
        else:
            parts.append(raw)
        added = "\n".join(parts)
        if added:
            self.written_text = (self.written_text + "\n" + added)[-_WRITTEN_TEXT_CAP:]

    def consulted_sources(self) -> bool:
        """Whether any tool that reads outside the workspace ran this turn
        (or in an earlier turn of the conversation, `note_prior_message`)."""
        from src.source_claims import is_source_tool
        return self.prior_sources or any(e.get("ok") and is_source_tool(str(e.get("tool") or "")) for e in self.events)

    def unconsulted_source_claims(self, text: str) -> List[str]:
        """Sentences of the answer, or of files written this turn, that say
        an outside source (a text, an edition, the web) was checked, when no
        tool that reads outside the workspace ran this turn."""
        from src.source_claims import find_opened_claims, find_source_claims
        full = (text or "") + "\n\n" + self.written_text
        if not self.consulted_sources():
            self.source_claims_kind = "none"
            return find_source_claims(full)
        if not self.opened_pages():
            # Searched, never opened a page: a claim to have opened or read
            # one is still false.
            self.source_claims_kind = "search_only"
            return find_opened_claims(full)
        return []

    def opened_pages(self) -> bool:
        """Whether a tool that opens a page (not only searches) ran this turn
        or earlier in the conversation."""
        from src.source_claims import is_page_tool
        return self.prior_pages or any(e.get("ok") and is_page_tool(str(e.get("tool") or "")) for e in self.events)

    def _no_change_verified(self) -> bool:
        """True when a turn that mutated nothing can still honestly say so:
        the attached plan tracker already has every task closed `done` with
        evidence, or this very turn ran the project's tests and they passed.
        Backs a bare completion/readiness claim ("está listo", "is now
        complete") on a verification-only turn; never backs a claim that
        names a specific, unverified creation or change."""
        if self.plan_all_done_with_evidence:
            return True
        t = self.tests
        return bool(isinstance(t, dict) and t.get("ran") and t.get("ok"))

    def check_completion(self, text: str) -> Dict[str, Any]:
        """Judge a text-only (final) round against the evidence.

        Returns {"ok": bool, "reasons": [...], "claims": [...], "bad_paths": [...],
                 "intent": str|None}
        """
        body = text or ""
        claim_body = (_computed_list_claim_text(body)
                      if any(e.get("ok") and e.get("computed_list") for e in self.events) else body)
        claim_body = _historical_report_text(claim_body, user_authored_text(self.user_text), self.read_reports)
        claims = find_mutation_claims(claim_body)
        bad_paths = self.unverified_paths(body)
        intent = find_intent_announcement(body)
        permission = None if self.asked_user else find_permission_stall(body)
        reasons: List[str] = []
        is_question = bool(_QUESTION_TAIL_RE.search(body.rstrip())) and not permission
        if claims and not self.effects:
            # "Done." after real (read-only / shell) tool work is a report of
            # whatever ran, not a fabricated edit: reject only when the text
            # describes changes, or when nothing at all was executed.
            did_something = any(e["ok"] for e in self.events)
            action_claims = find_mutation_claims(claim_body, include_bare_done=False, patterns=_ACTION_CLAIM_PATTERNS)
            if action_claims:
                # "I changed X" / "he creado Y" names a specific mutation:
                # never excused by the tracker, only by an actual effect.
                reasons.append("claims_without_mutation")
            elif ((not did_something or find_mutation_claims(claim_body, include_bare_done=False))
                    and not self._no_change_verified()):
                reasons.append("claims_without_mutation")
        offered = ([p for p in bad_paths if _only_offered(body, p)]
                   if claims or not self.events else [])
        if offered:
            # "dime si quieres que guarde una versión ventas_corregidas.csv"
            # proposes a file; it does not claim one. Seen live: a correct
            # data report was rejected for that offer (its other sentences
            # claimed data corrections), and the model then created the
            # file nobody had asked for to make the rejection go away.
            bad_paths = [p for p in bad_paths if p not in offered]
            note = "offered_paths:" + ",".join(offered)
            if note not in self.notes:
                self.notes.append(note)
        if bad_paths:
            # Unknown paths are a hallucination when the model presents work as
            # done, or when it reasons about a filesystem it never looked at
            # (no tool ran this turn). After real discovery, a stray unknown
            # name is usually a future/hypothetical file ("we could add
            # utils.js"): record it, do not reject.
            if claims or (not self.events and not is_question):
                reasons.append("fabricated_paths")
            else:
                note = "unverified_mentions:" + ",".join(bad_paths)
                if note not in self.notes:
                    self.notes.append(note)
        # A completion claim that NAMES files is checked file by file: having
        # done *something* is not having done what you say you did. Paths
        # already reported as fabricated are left to that reason.
        untouched = [p for p in self.claimed_untouched_paths(claim_body) if p not in bad_paths]
        if untouched:
            reasons.append("claimed_paths_untouched")
        bad_cites = self.unverified_citations(body)
        if bad_cites:
            reasons.append("fabricated_citations")
        source_claims = self.unconsulted_source_claims(body)
        if source_claims:
            reasons.append("unconsulted_sources")
        if intent and not claims and not self.conversational_turn():
            reasons.append("intent_without_action")
        if permission:
            reasons.append("asked_instead_of_continuing")
        if (self.needs_ui_verify() and not self.has_browser_evidence()
                and not self.has_ui_smoke_evidence()):
            reasons.append("ui_unverified")
        if self.plan_active and not self.events:
            try:
                from src.plan_tracker import looks_like_execute_request
                if looks_like_execute_request(user_authored_text(self.user_text)):
                    reasons.append("plan_without_action")
            except Exception:  # noqa: BLE001
                pass
        verifier_edits = self.edited_verifiers()
        if verifier_edits:
            reasons.append("verifier_edited")
        check = {
            "ok": not reasons,
            "reasons": reasons,
            "claims": claims,
            "bad_paths": bad_paths,
            "untouched_paths": untouched,
            "bad_citations": bad_cites,
            "source_claims": source_claims,
            "source_claims_kind": self.source_claims_kind if source_claims else "",
            "intent": intent,
            "permission": permission,
            "context_paths": contextual_path_text(body, self.user_text)[1],
            "verifier_edits": verifier_edits,
        }
        try:
            check["verification"] = self.verify_outcome(check)
        except Exception:  # noqa: BLE001 - the classification never breaks a check
            pass
        self.claim_check = check
        return check

    def record_claim_advisory(self, check: Dict[str, Any], round_num: int) -> Dict[str, Any]:
        """Keep evidence and an honest verdict without steering or hiding prose."""
        diagnostic = {key: check.get(key) for key in (
            "reasons", "bad_paths", "untouched_paths", "bad_citations", "context_paths", "verification",
            "verifier_edits")}
        diagnostic.update(round=round_num, advisory=True)
        self.claim_diagnostics.append(diagnostic)
        self.claim_diagnostics = self.claim_diagnostics[-20:]
        note = "claim_advisory:" + ",".join(check.get("reasons") or [])
        if note not in self.notes:
            self.notes.append(note)
        return {"type": "harness_check", "status": "advisory", "mutations": self.mutated_paths(), **diagnostic}

    def advisory_note(self, check: Dict[str, Any]) -> str:
        paths = list(dict.fromkeys((check.get("bad_paths") or []) + (check.get("untouched_paths") or [])))
        detail = ", ".join(f"`{p}`" for p in paths[:6])
        checks = ", ".join(f"`{p}`" for p in (check.get("verifier_edits") or [])[:6])
        if self.language == "es":
            return "Comprobación de evidencias: algunas afirmaciones no están verificadas por las acciones observadas." + (
                " Archivos sin verificar: " + detail + "." if detail else "") + (
                " Se editó la comprobación que se estaba usando para validar el trabajo: " + checks
                + "; revisa que el cambio no la haya debilitado." if checks else "")
        return "Evidence notice: some claims are not verified by observed actions." + (
            " Unverified files: " + detail + "." if detail else "") + (
            " The check used to validate the work was itself edited: " + checks
            + "; review that the change did not weaken it." if checks else "")

    def record_answer_advisory(self, reasons: List[str], round_num: int) -> None:
        self.answer_diagnostics.append({"reasons": list(reasons), "round": round_num, "advisory": True})
        self.answer_diagnostics = self.answer_diagnostics[-20:]
        self.notes.append("answer_evidence_advisory:" + ",".join(reasons))

    def verify_outcome(self, check: Optional[Dict[str, Any]] = None,
                       changeset: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The single verified / unverified / uncertain classification of this
        turn (src/outcome_verification.py), fed by everything the ledger holds:
        every tool result with its exit code, the test run, the UI smoke, the
        process states, Code Mode's runtime receipts and (when given) the
        completion check and the judged changeset."""
        from src.outcome_verification import verify_outcome
        events = [e for e in self.events if isinstance(e, dict)]
        completion = check if check is not None else self.claim_check
        if self.answer_diagnostics:
            completion = dict(completion or {})
            completion["ok"] = False
            completion["reasons"] = list(dict.fromkeys((completion.get("reasons") or []) + [
                reason for diagnostic in self.answer_diagnostics for reason in diagnostic.get("reasons", [])]))
        return verify_outcome(
            tool_results=events, tests=self.tests, ui_smoke=self.ui_smoke,
            completion=completion, changeset=changeset,
        )

    @staticmethod
    def check_is_stall_only(check: Dict[str, Any]) -> bool:
        """True when the only problem is stopping to ask or announce, not a
        false claim about files. Exhausting retries on a stall must not erase
        mutations that already happened — seen live as a 17-file turn replaced
        with 'the task remains unfinished'."""
        reasons = set(check.get("reasons") or [])
        if not reasons:
            return False
        return not (
            reasons
            & {"claims_without_mutation", "fabricated_paths", "claimed_paths_untouched", "ui_unverified",
               "fabricated_citations"}
        )

    # -- messages -----------------------------------------------------------
    def rejection_message(self, check: Dict[str, Any]) -> str:
        """Instruction fed back to the model (English: local models follow
        English instructions more reliably; the user-facing summary is
        localized separately)."""
        permission = "asked_instead_of_continuing" in check["reasons"]
        permission_only = check["reasons"] == ["asked_instead_of_continuing"]
        partial = check["reasons"] == ["claimed_paths_untouched"] or permission_only
        lines = [
            "[Harness check — automatic message from the runtime, not from the user]",
            # Half a turn's work being real changes what the model must do next,
            # so it changes the first line the model reads.
            ("PART of your last message is NOT supported by the tool log of this turn:"
             if partial and not permission_only else
             "You stopped to ask for permission instead of doing the next work:"
             if permission_only else
             "Your last message is NOT supported by the tool log of this turn:"),
        ]
        tools = ", ".join(f"{k}×{v}" for k, v in self.tools_run().items()) or "none"
        if "claims_without_mutation" in check["reasons"]:
            lines.append(
                "- You describe changes as done, but no mutation tool (edit_file / write_file / "
                "apply_patch / a mutating shell command) succeeded this turn. Files actually "
                f"modified this turn: NONE. Tools that ran: {tools}."
            )
            for c in check["claims"][:3]:
                lines.append(f'    claim: "{c}"')
        if "image_claim_without_tool" in check["reasons"]:
            lines.append(
                "- You say an image was edited or created, but no image tool (edit_image / "
                "generate_image) produced an image this turn. Call edit_image with "
                "action=instruction and the Gallery image ID from the user's attachment (or "
                "generate_image for a new picture) and report what it returns, or say plainly "
                f"that the image was not changed. Tools that ran: {tools}."
            )
            for c in (check.get("image_claims") or [])[:3]:
                lines.append(f'    claim: "{c}"')
        if "fabricated_paths" in check["reasons"]:
            lines.append(
                "- You mention paths that do not exist in the workspace and were never returned "
                "by any tool: " + ", ".join(check["bad_paths"]) + ". Never reason about files you "
                "have not seen in a tool result."
            )
            if self.workspace:
                hints: List[str] = []
                for bp in check["bad_paths"][:3]:
                    for s in suggest_paths(self.workspace, bp, limit=3):
                        if s not in hints:
                            hints.append(s)
                if hints:
                    lines.append("    Real files with similar names: " + ", ".join(hints[:8]))
        if "fabricated_citations" in check["reasons"]:
            lines.append(
                "- You cite " + ", ".join(f"[{c}]" for c in check.get("bad_citations") or [])
                + " but no tool returned those ids this turn or earlier in the conversation. "
                "A citation must be the id a tool call actually gave you. Call the tool for each "
                "of those numbers now and cite the ids it returns, or remove those citations."
            )
        if "unconsulted_sources" in check["reasons"] and check.get("source_claims_kind") == "search_only":
            lines.append(
                "- You say pages or sources were opened, read or visited, but only web_search ran: "
                "you saw search-result titles and snippets, no page was opened. The lines:"
            )
            for c in (check.get("source_claims") or [])[:4]:
                lines.append(f'    "{c}"')
            lines.append(
                "  Either open the pages you rely on now (web_fetch) and keep only those, or list "
                "them as search results (title + URL, \"search result, not opened\"). Fix the file "
                "you wrote as well as your answer."
            )
        elif "unconsulted_sources" in check["reasons"]:
            lines.append(
                "- You state that something was verified against, checked in or consulted from an "
                "outside source (a text, an edition, the web), but NO tool that reads outside the "
                "workspace ran this turn. That statement is false. The sentences:"
            )
            for c in (check.get("source_claims") or [])[:4]:
                lines.append(f'    "{c}"')
            lines.append(
                "  Either check it now with web_search / web_fetch (if they are available) and name "
                "what you found, or rewrite those sentences as what they are: from memory, NOT "
                "verified. Fix the file you wrote as well as your answer. Never say you verified "
                "or consulted something you did not."
            )
        if "claimed_paths_untouched" in check["reasons"]:
            named = check.get("untouched_paths") or []
            done = ", ".join(self.mutated_paths()) or "NONE"
            lines.append(
                "- You say you created or modified " + ", ".join(named)
                + (", but no write tool touched " + ("that file" if len(named) == 1 else "those files"))
                + f" this turn. Files actually modified this turn: {done}. Tools that ran: {tools}."
            )
        if "intent_without_action" in check["reasons"]:
            lines.append(
                f'- You announced "{check["intent"]}" and then ended the turn without calling '
                "any tool. Announcing is not doing."
            )
        if "asked_instead_of_continuing" in check["reasons"]:
            snippet = check.get("permission") or "a go-ahead from the user"
            lines.append(
                f'- You asked the user for permission to continue ("{snippet}") instead of '
                "doing the next work. Continue / remaining plan items are already a go-ahead. "
                "Pre-existing test failures you did not introduce are not a blocker: note them "
                "in one sentence and move on. If a design choice is truly blocking, call "
                "ask_user once — a rhetorical question in prose is not asking."
            )
        if "ui_unverified" in check["reasons"]:
            lines.append(
                "- UI files changed this turn but no browser snapshot/evaluate ran"
                + (" and the harness smoke test of the page FAILED: "
                   + str((self.ui_smoke or {}).get("summary") or "")[:200]
                   if self.ui_smoke and self.ui_smoke.get("ran") and not self.ui_smoke.get("ok")
                   else "")
                + ". Open the page ONCE in the browser MCP (browser_navigate, then ONE "
                "browser_snapshot) — one pass is enough; do not repeat screenshots. "
                "Do not start Flask/python app.py in the foreground; use #!bg if the server is down."
            )
        if "plan_without_action" in check["reasons"]:
            lines.append(
                "- An implementation plan is active for this project and the user asked you to "
                "execute it, but you ended the turn with ZERO tool calls. The attachment is not "
                "background reading: it is work. Call plan_status, then plan_task for the current "
                "task, then read/edit the real files and run the tests — and mark it with "
                "plan_done only with evidence from tool results."
            )
        stall_only = not (
            {"claims_without_mutation", "fabricated_paths", "claimed_paths_untouched", "ui_unverified",
             "plan_without_action", "fabricated_citations"}
            & set(check["reasons"])
        )
        if set(check["reasons"]) <= {"fabricated_citations", "unconsulted_sources"}:
            lines.append(
                "The rest of your answer stands and the work already done is real: do NOT redo it. "
                "Fix only those statements, then give the final answer again."
            )
            return "\n".join(lines)
        if permission_only or (permission and stall_only and self.effects):
            lines.append(
                "The work already done this turn stands. Do NOT redo it and do NOT wait. "
                "Call tools now for the remaining task (todowrite first if the Progress list "
                "is fully completed), then report only what the tools show."
            )
            return "\n".join(lines)
        if partial:
            # Part of the work is real: sending the "nothing happened" script
            # here would make the model redo or undo the edits it did make.
            lines.append(
                "The rest of your answer is backed by the tool log — keep those edits and do NOT "
                "redo them. Either (a) do the missing part now with edit_file / write_file / "
                "apply_patch on the file(s) named above; or (b) if it should not be done, rewrite "
                "the final answer WITHOUT that claim, saying plainly which files you changed and "
                "which you did not. Never present unexecuted work as done."
            )
            return "\n".join(lines)
        lines.append(
            "Nothing you described has happened. Do not apologize and do not restate the plan. "
            "Either (a) DO the work now — discover real files with glob/grep/ls, read them, then "
            "change them with edit_file / apply_patch / write_file; or (b) if what was asked "
            "ALREADY exists in the code, say exactly that, citing the file and lines you saw in a "
            "tool result — do not describe it as something you did; or (c) if you cannot do it, "
            "reply with ONE sentence saying that no changes were made and why. Never present "
            "unexecuted work as done."
        )
        return "\n".join(lines)

    def user_note(self, check: Dict[str, Any], final: bool) -> str:
        """Localized note appended to the visible answer when the model kept
        claiming unsupported work after the retries were exhausted."""
        es = self.language == "es"
        parts: List[str] = []
        if "claims_without_mutation" in check["reasons"]:
            parts.append(
                "el modelo afirma haber realizado cambios, pero ninguna herramienta de escritura "
                "se ejecutó con éxito en este turno — **archivos modificados realmente: ninguno**"
                if es else
                "the model claims changes, but no write tool succeeded this turn — **files "
                "actually modified: none**"
            )
        if "fabricated_paths" in check["reasons"]:
            parts.append(
                ("menciona rutas que no existen en el workspace: " if es else
                 "it mentions paths that do not exist in the workspace: ")
                + ", ".join(f"`{p}`" for p in check["bad_paths"])
            )
        if "claimed_paths_untouched" in check["reasons"]:
            named = ", ".join(f"`{p}`" for p in (check.get("untouched_paths") or []))
            done = ", ".join(f"`{p}`" for p in self.mutated_paths())
            parts.append(
                (f"dice haber creado o modificado {named}, pero no se tocó en este turno"
                 + (f" (**modificados realmente**: {done})" if done else "")
                 ) if es else
                (f"it claims {named} but never touched it"
                 + (f" (**actually modified**: {done})" if done else ""))
            )
        if "fabricated_citations" in check["reasons"]:
            parts.append(
                ("cita resultados que ninguna herramienta devolvió: " if es else
                 "it cites results no tool returned: ")
                + ", ".join(f"`{c}`" for c in check.get("bad_citations") or [])
            )
        if "unconsulted_sources" in check["reasons"] and check.get("source_claims_kind") == "search_only":
            parts.append(
                "presenta como abiertas o leídas páginas que sólo aparecieron como resultados de "
                "búsqueda (no se abrió ninguna)" if es else
                "it presents as opened or read pages that only appeared as search results (none "
                "was opened)"
            )
        elif "unconsulted_sources" in check["reasons"]:
            parts.append(
                "dice haber verificado o consultado fuentes externas, pero en este turno no se "
                "consultó ninguna (lo que atribuye a una fuente viene de memoria y **no está "
                "verificado**)" if es else
                "it says it verified or consulted outside sources, but none was consulted this "
                "turn (what it attributes to a source is from memory and **not verified**)"
            )
        if "intent_without_action" in check["reasons"]:
            parts.append(
                "anunció una acción y terminó sin ejecutar ninguna herramienta" if es else
                "it announced an action and ended without calling any tool"
            )
        if "asked_instead_of_continuing" in check["reasons"]:
            parts.append(
                "pidió permiso para continuar en vez de seguir con el trabajo" if es else
                "it asked for permission to continue instead of doing the next work"
            )
        if "ui_unverified" in check["reasons"]:
            parts.append(
                "cambió archivos de UI sin verificarlos en el navegador" if es else
                "it changed UI files without verifying them in the browser"
            )
        if "plan_without_action" in check["reasons"]:
            parts.append(
                "hay un plan activo y se le pidió ejecutarlo, pero terminó sin llamar a ninguna herramienta" if es else
                "a plan is active and it was asked to execute it, but it ended without calling any tool"
            )
        head = "⚠️ **Verificación del harness**: " if es else "⚠️ **Harness check**: "
        if check["reasons"] == ["claimed_paths_untouched"]:
            # Some of the work IS real here — "nothing above happened" would be
            # its own falsehood.
            tail = (" No des por hecha esa parte; el resto sí está respaldado por el registro "
                    "de herramientas." if es else
                    " Do not take that part as done; the rest is backed by the tool log.")
        elif check["reasons"] == ["unconsulted_sources"]:
            tail = (" El resto de la respuesta se mantiene; esas afirmaciones sobre fuentes no están "
                    "verificadas." if es else
                    " The rest of the answer stands; those statements about sources are not verified.")
        elif check["reasons"] == ["asked_instead_of_continuing"]:
            tail = (" El trabajo hecho se mantiene; no esperes permiso, sigue." if es else
                    " The work already done stands; do not wait for permission, continue.")
        else:
            tail = (
                " No des por hecho nada de lo anterior." if es else
                " Do not take the text above as done."
            )
        return head + "; ".join(parts) + "." + tail

    def failure_response(self, check: Dict[str, Any]) -> str:
        """Truthful replacement for a repeatedly rejected final answer.

        This is deliberately a complete answer, not a suffix: unsupported
        completion prose must not survive in the transcript or history.
        """
        touched = self.mutated_paths()
        if "image_claim_without_tool" in (check.get("reasons") or []) and not touched:
            if self.language == "es":
                return ("No he editado ni generado ninguna imagen en este turno: no se ejecutó "
                        "ninguna herramienta de imagen, así que la afirmación del modelo no era "
                        "cierta. Vuelve a pedírmelo y lo intento con la herramienta de edición.")
            return ("I did not edit or create any image in this turn: no image tool ran, so the "
                    "model's claim was not true. Ask again and I will try with the image tool.")
        if self.language == "es":
            if touched:
                files = ", ".join(f"`{p}`" for p in touched)
                return (
                    "No he completado ni verificado todo lo afirmado en este turno. "
                    f"Los únicos archivos modificados realmente fueron: {files}. "
                    "El verificador rechazó el cierre del modelo y la tarea sigue pendiente."
                )
            return (
                "No hice ningún cambio verificable en este turno. El modelo afirmó haber "
                "terminado sin ejecutar ninguna escritura y el verificador rechazó esa "
                "afirmación. La tarea sigue pendiente."
            )
        if touched:
            files = ", ".join(f"`{p}`" for p in touched)
            return (
                "I did not complete or verify everything claimed in this turn. "
                f"The only files actually modified were: {files}. The verifier rejected "
                "the model's final claim, and the task remains unfinished."
            )
        return (
            "I made no verified changes in this turn. The model claimed completion without "
            "executing any write, so the verifier rejected that claim. The task remains unfinished."
        )

    def summary(self, git: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        changed_now = self.confirmed_mutated_paths()
        return {
            "language": self.language,
            "tools_run": self.tools_run(),
            "tool_calls": len(self.events),
            # Waiting at the authorization boundary is neither successful
            # execution nor an execution failure. Keep the raw ledger intact.
            "failed_calls": sum(not any(e.get(flag) for flag in _APPROVAL_WAIT_FLAGS) for e in self.failed),
            "waiting_approval_calls": sum(any(e.get(flag) for flag in _APPROVAL_WAIT_FLAGS) for e in self.events),
            "mutations": changed_now + [p for p in self.prior_leg_paths if p not in changed_now],
            "effects": len(self.effects),
            "rejections": self.rejections,
            "length_continues": self.length_continues,
            "intent_nudges": self.intent_nudges,
            "finish_reasons": self.finish_reasons,
            "stop_reason": self.stop_reason,
            "notes": self.notes,
            "git": git,
            "progress": self.progress,
            "static_checks": self.static_checks,
            "static_analysis": self.static_analysis,
            "static_fix_rounds": self.static_fix_rounds,
            "checkpoint": (self.checkpoint or {}).get("sha") if isinstance(self.checkpoint, dict) else None,
            "tests": self.tests,
            "tests_history": self.tests_history,
            "tests_fix_rounds": self.tests_fix_rounds,
            "ui_smoke": self.ui_smoke,
            "review": self.review,
            "review_fix_rounds": self.review_fix_rounds,
            "canvas_check": self.canvas_check,
            "asked_user": self.asked_user,
            "ui_verify": self.ui_verify_status(),
            "claim_diagnostics": self.claim_diagnostics,
            "claim_check": self.claim_check,
            "answer_diagnostics": self.answer_diagnostics,
        }


#: Changeset verdicts (src/prove.py) that can never seal a turn as
#: ``complete``: the answer's claims were disproved by the checkpoint
#: (``contradicted``) or nothing at all backs them (``unproved``).
HARD_GATE_VERDICTS = ("contradicted", "unproved")


def completion_gate(summary: Dict[str, Any], changeset: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The hard completion gate (Silhouettes measure #1).

    Given the turn summary (``TurnLedger.summary()``) and the judged
    changeset (``{"verdict": ..., "unsupported_claims": [...]}``), returns
    the reason a ``stop_reason == "complete"`` must be downgraded to
    ``complete_unverified`` — or None when the turn may keep its ``complete``.

    Deterministic, never raises, and only ever *removes* a ``complete``:

    * project tests ran and FAILED with new failures (not pre-existing only,
      not inconclusive) → ``tests_failed``;
    * the harness's own UI smoke ran and failed → ``ui_smoke_failed``;
    * the changeset verdict is ``contradicted``/``unproved`` while the answer
      actually claimed paths → ``changeset_<verdict>``;
    * the turn carried contract criteria (``summary["criteria"]``, see
      src/contract_criteria.py) that the model was shown (``shown``: the
      unattended start note or audit listed them) and some are still open -
      ``pending``, ``unmet``, or ``not_applicable`` claimed for more than a
      quarter of them (``open_total``) → ``criteria_unverified`` (checked
      last: the other reasons are harder).

    Apart from that last reason, a turn with no mutations and no claims (a
    pure answer) is never gated: there is nothing to have proved. The criteria
    reason does gate such a turn, because a statement's requirements were
    left without evidence whether or not anything changed.
    """
    try:
        if str(summary.get("stop_reason") or "") != "complete":
            return None
        # One verifier (src/outcome_verification.py) reads the same evidence
        # the rest of the turn is judged on; only its hard, positive findings
        # of failure gate a `complete`.
        from src.outcome_verification import verify_outcome
        verdict = verify_outcome(
            tests=summary.get("tests"), ui_smoke=summary.get("ui_smoke"),
            changeset=changeset if isinstance(changeset, dict) else None)
        kinds = {row["kind"] for row in verdict.get("reasons") or []}
        for kind in ("tests_failed", "ui_smoke_failed", "changeset_contradicted", "changeset_unproved"):
            if kind in kinds:
                return kind
        criteria = summary.get("criteria")
        if isinstance(criteria, dict) and criteria.get("shown"):
            open_total = criteria.get("open_total")
            if open_total is None:
                open_total = int(criteria.get("pending") or 0) + int(criteria.get("unmet") or 0)
            if int(open_total or 0) > 0:
                return "criteria_unverified"
    except Exception:  # noqa: BLE001 - a report about the turn never breaks it
        return None
    return None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _result_ok(result: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("error"):
        return False
    if any(result.get(flag) for flag in _NONEXECUTION_FLAGS):
        return False
    code = result.get("exit_code")
    if code not in (None, 0):
        return False
    # Persisted result_status is canonical; raw status also carries legacy
    # producer vocabulary (ok/ready/etc.) that the shared adapter supports.
    # Neither malformed canonical data nor partial execution proves success.
    if "result_status" in result and result["result_status"] != "succeeded":
        return False
    if "status" in result and not isinstance(result["status"], str):
        return False
    try:
        from src.tool_result import normalize_tool_result
        return normalize_tool_result(result).status == "succeeded"
    except Exception:  # malformed evidence must never verify a claim
        return False


def _result_text(result: Optional[Dict[str, Any]]) -> str:
    if not isinstance(result, dict):
        return ""
    for k in ("output", "stdout", "content", "results", "response"):
        v = result.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _paths_from_args(tool: str, content: str) -> List[str]:
    """Best-effort extraction of the path(s) a tool call targets."""
    raw = (content or "").strip()
    paths: List[str] = []
    if tool in ("read_file", "write_file", "edit_file", "ls", "glob", "grep"):
        if raw.startswith("{"):
            try:
                args = json.loads(raw)
                if isinstance(args, dict):
                    p = args.get("path")
                    if isinstance(p, str) and p.strip():
                        paths.append(p.strip())
            except (json.JSONDecodeError, TypeError):
                pass
        elif tool in ("read_file", "write_file"):
            first = raw.split("\n", 1)[0].strip()
            if first:
                paths.append(first)
    elif tool == "apply_patch":
        for m in re.finditer(r"^\*\*\*\s+(?:Add|Update|Delete)\s+File:\s*(.+)$", raw, re.MULTILINE):
            paths.append(m.group(1).strip())
    elif tool in SHELL_TOOLS:
        for tok in extract_path_tokens(raw[:4000]):
            paths.append(tok)
    return paths


def answer_hygiene_policy() -> str:
    """Rules for the visible answer itself, on every agent turn (not only when
    file or shell tools are in play, like `local_model_policy`).

    Seen live: "si hoy es jueves 25 de septiembre de 2026, ¿qué día será el
    25 de diciembre?" (it was a Friday) was answered by counting aloud in the
    reply — "…espera, revisemos… no: son 92 días… Corrección: viernes" — with
    the wrong day count, and the false "jueves" was never pointed out."""
    return (
        "\n\n## The answer\n"
        "The answer is the result, not your working: do not think aloud in it (no \"wait\", "
        "\"let me recount\", \"correction:\"). Dates, weekdays and any arithmetic of more than one "
        "step: compute them with the python tool when you have it (datetime, calendar), then state "
        "the result. The current date/time context is authoritative: if the user's message gives "
        "today a different date or weekday, say so in one sentence and use the real one."
    )


def local_model_policy() -> str:
    """Compact imperative tool-use policy for local/weak models."""
    return (
        "\n\n## Reliability guidance (the runtime records evidence and warnings)\n"
        "1. NEVER invent file names or paths. A path you have not seen in a tool result does not "
        "exist for you. Discover first: glob (e.g. \"**/*card*\"), grep for a symbol, or ls; then read_file. "
        "If the first search misses, try another pattern or path before concluding the code is absent. "
        "Do not answer a repository question from training memory. "
        "Only call tools by the exact names you were given (files/folders: ls, glob, grep, read_file — "
        "list_models is about AI models, not files).\n"
        # The second example here used to be the Spanish "voy a modificar X". A 27B read
        # the sample and not the "do not", and answered English questions in Spanish from
        # the first turn of a brand-new session; the rule holds in any language without
        # naming one, and src/reply_language.py now says which one to answer in.
        "2. Do not announce actions (\"I will now edit X\", \"Let me start by opening Y\"), in any "
        "language. Call the tool in the same turn. Text without a tool call ENDS the turn and is "
        "treated as your final answer.\n"
        "3. Never say a file was created/changed/fixed unless edit_file, write_file or apply_patch "
        "returned success in THIS turn. The runtime compares your words with the tool log and "
        "warns about unsupported claims without withholding your answer; a shell command counts only if it actually modified files.\n"
        "4. After a tool error: read the error, discover the real path or fix the arguments, retry. "
        "Never pretend it worked and never switch to describing what you 'would' do.\n"
        "5. For workspace tasks with 2+ steps, FIRST call todowrite with the objectives (one in_progress), "
        "then call todowrite again each time an objective is verifiably done. The user sees it as a "
        "progress panel. Reading saved results and answering or publishing their contents can finish "
        "directly from the observed evidence; a progress list is optional for that work.\n"
        "6. Before finishing a coding task, re-read the changed region (read_file with offset/limit) "
        "or run a check (py_compile, node --check, tests) and report only what the tools showed.\n"
        "7. Keep narration minimal: tools first, then a short factual summary in the user's language "
        "listing exactly which files changed (from the tool results, not from memory).\n"
        "8. If the request is ambiguous (which bug? which file? which behaviour?) and the code you "
        "read shows no concrete defect, do NOT guess a fix: call ask_user with the specific question "
        "(or the 2-3 candidate interpretations). Never rewrite code you have not shown to be wrong. "
        "Do NOT ask for permission to continue a plan the user already started, and do not wait for "
        "a green light after Continue: keep working. A pre-existing test failure you did not cause "
        "is a one-sentence note, not a question and not a blocker.\n"
        "9. Change existing files with edit_file (exact old_string → new_string). write_file is for "
        "NEW files or when the user asked for a full rewrite; a whole-file rewrite from memory drops "
        "code you did not remember.\n"
        "10. Never start a server, dev watcher or any command that does not exit on its own "
        "(uvicorn, flask run, python app.py, npm start/dev, tail -f, …) in the foreground: it "
        "blocks the turn and gets killed. Either put `#!bg` as the first line of the bash block "
        "to run it detached, bound it with `timeout 30 …`, or verify the code without running it "
        "(tests, import, calling the handler directly). On Windows, `nohup` and a trailing `&` "
        "do not detach; use `#!bg`. Never run interactive programs."
    )


# ---------------------------------------------------------------------------
# Post-mutation static checks
# ---------------------------------------------------------------------------

_CHECK_TIMEOUT = 20.0
# Hard ceiling for the `node --check` copy: above it the file is "not
# checkable" (None), never an error. Only a safety valve — the previous 200 000
# char cap *truncated* real files and invented "Unexpected end of input".
_JS_CHECK_MAX_BYTES = 5_000_000


def host_python() -> Optional[str]:
    """A real interpreter that can be invoked as `<py> -m <module>`, or None.

    In the frozen PyInstaller build `sys.executable` is the application's own
    executable (dist\\Faustus\\Faustus.exe): it ignores `-m` and relaunches the
    whole app (splash, tray icon, a second server on 7000) instead of running
    the module, so it must never be used that way. Same pattern as
    src/runtime_paths.py. Callers that can fall back to another interpreter
    (see project_tests) look one up themselves; callers that cannot treat None
    as "not checkable"."""
    if getattr(sys, "frozen", False):
        return None
    return sys.executable


def _check_python(path: str) -> Optional[str]:
    py = host_python()
    if not py:
        return None  # frozen build: no real interpreter — not checkable, not an error
    try:
        proc = run_hidden(
            [py, "-m", "py_compile", path],
            capture_output=True, text=True, timeout=_CHECK_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return None if isinstance(e, OSError) else f"py_compile timed out"
    if proc.returncode == 0:
        return None
    err = (proc.stderr or proc.stdout or "").strip()
    return err.splitlines()[-1][:300] if err else "py_compile failed"


def _check_javascript(path: str) -> Optional[str]:
    import tempfile
    node = shutil.which("node")
    if not node:
        return None  # cannot check — not an error
    try:
        if os.path.getsize(path) > _JS_CHECK_MAX_BYTES:
            return None  # too big to copy/parse safely — not checkable, not an error
    except OSError:
        return None
    target = path
    tmp = None
    try:
        # ES modules (import/export) fail `node --check` on a .js name because
        # Node parses it as CommonJS; check a .mjs copy instead. The copy must
        # be the WHOLE file: a truncated one ends mid-statement and node then
        # reports "Unexpected end of input" on a perfectly valid file.
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        if re.search(r"^\s*(?:import\s|export\s)", text, re.MULTILINE) and not path.endswith((".mjs", ".cjs")):
            fd, tmp = tempfile.mkstemp(suffix=".mjs")
            os.close(fd)
            shutil.copyfile(path, tmp)   # byte-exact, no re-encoding
            target = tmp
        proc = run_hidden([node, "--check", target], capture_output=True, text=True, timeout=_CHECK_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
    if proc.returncode == 0:
        return None
    err = (proc.stderr or proc.stdout or "").strip()
    # Keep the location + message lines, drop the stack noise.
    lines = [l for l in err.splitlines() if l.strip() and not l.strip().startswith("at ") and "node:internal" not in l]
    text = " | ".join(lines[:4])[:400]
    return text.replace(target, os.path.basename(path)) if text else "node --check failed"


def _check_json(path: str) -> Optional[str]:
    try:
        # utf-8-sig: PowerShell 5.1 (Out-File / Set-Content) and Notepad write a
        # BOM, and a BOM is not a JSON syntax error.
        with open(path, "r", encoding="utf-8-sig") as f:
            json.load(f)
    except json.JSONDecodeError as e:
        return f"invalid JSON: {e}"[:300]
    except OSError:
        return None
    return None


_CHECKERS = {
    ".py": _check_python,
    ".js": _check_javascript, ".mjs": _check_javascript, ".cjs": _check_javascript,
    ".json": _check_json,
}


def static_check_files(paths: Iterable[str], workspace: Optional[str] = None, limit: int = 12) -> List[Dict[str, Any]]:
    """Cheap syntax checks for files the agent just changed. Returns one entry
    per checked file: {"path", "ok", "error"}. Files without a checker, or
    that no longer exist, are skipped. Never raises."""
    results: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in paths:
        if len(results) >= limit:
            break
        if not raw:
            continue
        p = raw
        try:
            if not os.path.isabs(p) and workspace:
                p = os.path.join(workspace, p)
            p = os.path.realpath(p)
        except (OSError, ValueError):
            continue
        key = _norm(p)
        if key in seen or not os.path.isfile(p):
            continue
        seen.add(key)
        ext = os.path.splitext(p)[1].lower()
        checker = _CHECKERS.get(ext)
        if not checker:
            continue
        try:
            err = checker(p)
        except Exception as e:  # never break the turn
            logger.debug("static check failed for %s: %s", p, e)
            continue
        display = os.path.relpath(p, workspace).replace(os.sep, "/") if workspace and _norm(p).startswith(_norm(os.path.realpath(workspace))) else p
        results.append({"path": display, "ok": err is None, "error": err})
    return results
