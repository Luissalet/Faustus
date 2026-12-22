"""Existing checks a request edited while it changed the code they exercise.

Why it exists. Measured 17-12-2026, twice with different shapes: a run
changed an implementation and, in the same step, the input of an existing
test in one case and the condition it asserted in the other. Its edited
tests passed. Behaviour the request never asked to change stopped working,
and nothing looked at it again: no public name was removed and no test
failed. A check that passes after being edited shows the new behaviour; it
does not show that what it checked before still holds.

What is reported: places, never values. In a test file that this request
modified and that was unchanged at its start, a code line that was removed,
or changed in something other than a message, while the request also
modified code that is not a test. Attribution comes from the caller: only
files known to have been clean when the request began and modified since
are looked at, so work that was already in the tree is never taken for the
request's own. Without that knowledge nothing is reported.

Beside the places, for a few of them, the check as it stood and as it is
now, each with its values left out. Only for Python, only where the syntax
of both versions of the file identifies one assertion on each side.
For a wrapped assertion the entire changed block must fit in it and
the lines of the statement outside that block must agree exactly.
The two forms are written back from the syntax tree with every text, bytes
and number literal left out (`None`, `True` and `False` stay: they are not
data), so nothing inside a string, a number however it is spelled, a comment
or an interpolation is carried. A changed value is not shown at all when
either form holds a string with interpolations: what changed may be inside
it, and what is inside is not shown. Each form is shown only while the line
of the file still reads as the change gave it. Seeing the two forms together is what lets
the question below be answered about this check and not about checks in
general. In every other case the place stands alone.

What is not: lines that were only added, comments, a diagnostic message
reworded, a local name renamed throughout, a value replaced whose earlier
form is still exercised in the file, a change to checks or to documents
alone. Nothing is executed here and the note takes no side: it asks whether
the request calls for the earlier behaviour to change.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple

from src.process_hidden import run_hidden
from src.removed_public_names import _is_test_path

_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php",
    ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift", ".scala", ".sh", ".lua", ".ex", ".exs", ".m", ".pl",
)
_LITERAL = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_COMMENT_LINE = re.compile(r"^\s*(?:#|//|/\*|\*|--\s|\"\"\"|''')")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINDS = r"(?:^\s*{n}\s*(?::[^=]*)?=(?!=)|\bfor\s+{n}\b|\bas\s+{n}\b|\b(?:def|function)\s+\w+\([^)]*\b{n}\b|\b(?:let|const|var)\s+{n}\b)"
_MESSAGE_WORDS = 4
_MAX_REPORTED = 8
_MAX_PAIRS = 3
_FRAGMENT = 160
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

Place = Tuple[str, int, str]  # path, line in the file as it is now, kind
Pair = Tuple[str, int, str, str, str]  # path, line now, kind, the check as it stood, the check as it is now


def _assertions(source: str) -> Optional[dict]:
    """line -> statement, for each assertion alone on its lines:
    an `assert`, or a call to a method
    whose name begins with `assert` standing as a statement. None when the
    source does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    lines = source.splitlines()
    simple = [node for node in ast.walk(tree) if isinstance(node, ast.stmt)
              and not isinstance(getattr(node, "body", None), list) and not hasattr(node, "cases")]
    held: dict = {}
    for node in simple:
        for line in range(node.lineno, (getattr(node, "end_lineno", None) or node.lineno) + 1):
            held[line] = held.get(line, 0) + 1
    found: dict = {}
    for node in simple:
        call = node.value if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) else None
        named = call is not None and isinstance(call.func, ast.Attribute) and call.func.attr.startswith("assert")
        text = lines[node.lineno - 1] if node.lineno <= len(lines) else ""
        if not (isinstance(node, ast.Assert) or named) or node.col_offset != len(text) - len(text.lstrip()):
            continue
        span = range(node.lineno, (node.end_lineno or node.lineno) + 1)
        if any(held[line] != 1 for line in span):
            continue
        # A physical line inside a string cannot be compared as code.
        if len(span) > 1 and any(isinstance(n, (ast.Constant, ast.JoinedStr)) and n.lineno != n.end_lineno
                                 for n in ast.walk(node)):
            continue
        found.update(dict.fromkeys(span, node))
    return found


class _WithoutValues(ast.NodeTransformer):
    """Every literal replaced by one mark: text, bytes and numbers, and a
    string with interpolations as a whole, what it interpolates included."""

    def visit_Constant(self, node):
        if node.value is None or node.value is Ellipsis or isinstance(node.value, bool):
            return node
        return ast.copy_location(ast.Name(id="\u2026", ctx=ast.Load()), node)

    def visit_JoinedStr(self, node):
        return ast.copy_location(ast.Name(id="\u2026", ctx=ast.Load()), node)

    visit_TemplateStr = visit_JoinedStr


def _interpolates(node: ast.AST) -> bool:
    """Does the statement hold a string that interpolates expressions?"""
    kinds = tuple(k for k in (ast.JoinedStr, getattr(ast, "TemplateStr", None)) if k is not None)
    return any(isinstance(inner, kinds) for inner in ast.walk(node))


def _fragment(node: ast.AST) -> str:
    """A statement written back from its syntax tree with its values left
    out, on one line; "" when that cannot be done."""
    import copy
    try:
        shown = ast.unparse(_WithoutValues().visit(copy.deepcopy(node)))
    except Exception:  # noqa: BLE001 - then the place stands alone
        return ""
    return re.sub(r"\s+", " ", _CONTROLS.sub(" ", shown)).strip().replace("`", "'")


def _cut(shown: str) -> str:
    return shown if len(shown) <= _FRAGMENT else shown[:_FRAGMENT - 1].rstrip() + "\u2026"


def _is_code(path: str) -> bool:
    return path.lower().endswith(_CODE_SUFFIXES)


def _code(line: str) -> str:
    """A line without a trailing comment; "" for blank and comment-only lines."""
    if not line.strip() or _COMMENT_LINE.match(line):
        return ""
    masked = _LITERAL.sub(lambda m: "\x00" * len(m.group(0)), line)
    cut = re.search(r"\s(?:#|//)", masked)
    return (line[:cut.start()] if cut else line).rstrip()


def _shape(line: str) -> Tuple[str, List[str]]:
    literals = _LITERAL.findall(line)
    return re.sub(r"\s+", " ", _LITERAL.sub("\x00", line)).strip(), literals


def _value(literal: str) -> str:
    return literal[1:-1] if literal[:1] in "'\"" else literal


def _message(literal: str) -> bool:
    return literal[:1] in "'\"" and len(_value(literal).split()) >= _MESSAGE_WORDS


def _exercised(code_text: str, literal: str) -> bool:
    value = re.escape(_value(literal))
    if literal[:1] in "'\"":
        return re.search(rf"'{value}'|\"{value}\"", code_text) is not None
    return re.search(rf"(?<![\w.]){value}(?![\w.])", code_text) is not None


def _renamed(before: str, after: str, hunk_removed: List[str], code_text: str) -> bool:
    """`after` is `before` with one local name replaced throughout: the name is
    bound in the lines that changed, is not an attribute, and is gone from the file."""
    old_tokens = re.findall(r"\.?\w+|[^\w\s]", before)
    new_tokens = re.findall(r"\.?\w+|[^\w\s]", after)
    if len(old_tokens) != len(new_tokens):
        return False
    swaps = {(a, b) for a, b in zip(old_tokens, new_tokens) if a != b}
    if len(swaps) != 1:
        return False
    (old, new), = swaps
    if old.startswith(".") or not re.fullmatch(r"[A-Za-z_]\w*", old) or not re.fullmatch(r"[A-Za-z_]\w*", new):
        return False
    bound = re.compile(_BINDS.format(n=re.escape(old)))
    if not any(bound.search(line) for line in hunk_removed):
        return False
    return re.search(rf"(?<![\w.]){re.escape(old)}(?!\w)", code_text) is None


_IMPORT = re.compile(r"^\s*(?:from\s+(\S+)\s+import\s+(.+)|import\s+(.+))$")


def _imports(line: str) -> Optional[Tuple[str, frozenset]]:
    """(module, names bound) of an import line, or None."""
    match = _IMPORT.match(line)
    if not match:
        return None
    names = match.group(2) if match.group(1) else match.group(3)
    bound = frozenset(n.strip(" ()\\") for n in names.split(",") if n.strip(" ()\\"))
    return (match.group(1) or ""), bound


def _widened_import(before: str, after: str) -> bool:
    """`after` binds everything `before` bound, from the same place, and more."""
    old, new = _imports(before), _imports(after)
    return bool(old and new and old[0] == new[0] and old[1] <= new[1])


def _hunk_places(path: str, start: int, removed: List[str], added: List[str], code_text: str,
                 file_removed: List[str], candidates: Optional[list] = None, old_start: int = 0) -> List[Place]:
    """`candidates`, when given, receives (path, line before, line now, kind,
    the removed text, the added text) for changes whose two forms can be
    checked against the statements in the complete files."""
    old = [(index, c) for index, c in ((i, _code(line)) for i, line in enumerate(removed)) if c]
    new = [(offset, c) for offset, c in ((i, _code(line)) for i, line in enumerate(added)) if c]
    if not old:
        return []
    if not new:
        return [(path, start, "removed")]
    shapes_old = [_shape(c)[0] for _, c in old]
    shapes_new = [_shape(c)[0] for _, c in new]
    places: List[Place] = []
    free = list(new)
    for index, line in old:
        shape, literals = _shape(line)
        same = next((i for i, (_, other) in enumerate(free) if _shape(other)[0] == shape), None)
        if same is not None:
            offset, other = free.pop(same)
            changed = [(a, b) for a, b in zip(literals, _shape(other)[1]) if _value(a) != _value(b)]
            if not changed or all(_message(a) and _message(b) for a, b in changed):
                continue  # identical, or only a message reworded
            if all(_exercised(code_text, a) for a, _ in changed):
                continue  # the earlier value is still exercised
            places.append((path, start + offset, "value"))
            # one line of that form before and one after: the two are the same line
            if candidates is not None and shapes_old.count(shape) == 1 and shapes_new.count(shape) == 1:
                candidates.append((path, old_start + index, start + offset, "value", removed[index], added[offset]))
            continue
        widened = next((i for i, (_, other) in enumerate(free) if _widened_import(line, other)), None)
        if widened is not None:
            free.pop(widened)
            continue
        renamed = next((i for i, (_, other) in enumerate(free)
                        if _renamed(line, other, file_removed, code_text)), None)
        if renamed is not None:
            free.pop(renamed)
            continue
        offset, other = free.pop(0) if free else (0, "")
        places.append((path, start + offset, "condition"))
        # one line replaced by one line and nothing else in the change: no other pairing is possible
        if candidates is not None and len(old) == 1 and len(new) == 1 and other:
            candidates.append((path, old_start + index, start + offset, "condition", removed[index], added[offset]))
    # A changed condition can have a reworded diagnostic in the same edit.
    # Keep the entire block. Only the syntax of both files can show whether
    # it belongs to a single assertion on both sides.
    if (candidates is not None and (len(old) > 1 or len(new) > 1)
            and places == [(path, start, "condition")]):
        candidates.append((path, old_start, start, "condition", "\n".join(removed), "\n".join(added)))
    return places


def _import_facts(source: str) -> Optional[Tuple[set, dict]]:
    """(lines that hold an import statement and nothing else, what each name
    ends up bound to in each scope) of Python source, or None when it does
    not parse. A name imported twice in one scope is bound to the last."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    held: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.stmt):
            last = getattr(node, "end_lineno", None) or node.lineno
            compound = isinstance(getattr(node, "body", None), list) or hasattr(node, "cases")
            for line in ({node.lineno} if compound else {node.lineno, last}):
                held[line] = held.get(line, 0) + 1
    lines: set = set()
    bound: dict = {}

    def visit(node, scope: tuple) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                last = getattr(child, "end_lineno", None) or child.lineno
                if held.get(child.lineno) == 1 and held.get(last) == 1:
                    lines.update(range(child.lineno, last + 1))
                module = ("." * getattr(child, "level", 0) + (child.module or "")) if isinstance(child, ast.ImportFrom) else ""
                for alias in child.names:
                    if isinstance(child, ast.Import):
                        local = alias.asname or alias.name.split(".")[0]
                        origin = ("", alias.name if alias.asname else local)
                    else:
                        local = alias.asname or alias.name
                        origin = (module, alias.name)
                    if alias.name == "*":
                        local = "*" + module
                    bound[(scope, local)] = origin
                continue
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            visit(child, scope + (child.name,) if named else scope)

    visit(tree, ())
    return lines, bound


def _head_text(root: Path, path: str, timeout: float) -> Optional[str]:
    try:
        proc = run_hidden(["git", "--no-optional-locks", "-C", str(root), "show", f"HEAD:./{path}"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _places_in_diff(diff: str, texts: dict, imports: Optional[dict] = None,
                    candidates: Optional[list] = None) -> List[Place]:
    """`imports` maps a path to (old import lines, new import lines): those
    lines are left to the whole-statement comparison of the caller.
    `candidates`: see `_hunk_places`."""
    places: List[Place] = []
    path = ""
    start = 0
    old_start = 0
    removed: List[str] = []
    added: List[str] = []
    hunks: List[Tuple[int, int, List[str], List[str]]] = []

    def flush() -> None:
        if removed or added:
            old_skip, new_skip = (imports or {}).get(path, (set(), set()))
            gone = ["" if old_start + i in old_skip else line for i, line in enumerate(removed)]
            came = ["" if start + i in new_skip else line for i, line in enumerate(added)]
            hunks.append((start, old_start, gone, came))
        removed.clear()
        added.clear()

    def close_file() -> None:
        flush()
        if path and hunks:
            code_text = "\n".join(_code(line) for line in texts.get(path, "").splitlines())
            file_removed = [c for _, _, lines, _ in hunks for c in (_code(line) for line in lines) if c]
            for at, was_at, gone, came in hunks:
                for place in _hunk_places(path, at, gone, came, code_text, file_removed, candidates, was_at):
                    if place not in places:
                        places.append(place)
        hunks.clear()

    for line in diff.splitlines():
        if line.startswith("diff --git"):
            close_file()
            path = ""
            continue
        header = _HUNK.match(line)
        if header:
            flush()
            start = int(header.group(3)) or int(header.group(1))
            old_start = int(header.group(1))
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else ""
            continue
        if line.startswith("--- ") and not removed and not added:
            continue
        if line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    close_file()
    return places


def _functions(source: str) -> Optional[List[Tuple[Tuple[str, ...], str, int, int]]]:
    """(classes around it, name, first line, last line) of every function a runner could name a case by:
    those of the module and of its classes, however deep the classes. None when the source does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    found: List[Tuple[Tuple[str, ...], str, int, int]] = []

    def walk(body: list, classes: Tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk(node.body, classes + (node.name,))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.append((classes, node.name, node.lineno, node.end_lineno or node.lineno))
    walk(tree.body, ())
    return found


def _block(source: str, line: int) -> Optional[Tuple[Tuple[str, ...], str]]:
    """The function `line` is in, with the classes around it, when exactly one function of that name is
    written there; None otherwise (no function, a second one of the same name, a source that does not parse)."""
    functions = _functions(source)
    holding = [f for f in functions or [] if f[2] <= line <= f[3]]
    if len(holding) != 1:
        return None
    classes, name = holding[0][0], holding[0][1]
    if sum(1 for f in functions or [] if (f[0], f[1]) == (classes, name)) != 1:
        return None
    return classes, name


def edited_checks(workspace: str, own_paths: Optional[Iterable[str]], timeout: float = 10.0,
                  pairs: Optional[List[Pair]] = None, blocks: Optional[dict] = None) -> List[Place]:
    """Places where this request edited existing checks while it also changed
    code that is not a test. `own_paths` are the files, relative to the
    workspace, that were clean when the request began and modified since;
    None or empty reports nothing. `pairs`, when a list is given, receives
    for the places reported the two forms of each check that can be shown
    (see `Pair` and `_shown_forms`), values left out. `blocks`, when a dict
    is given with it, receives for those pairs {(path, line now): (classes,
    function)}: the function the check is in, when the earlier version and
    the present one put it in the same one and each names it once."""
    root = Path(workspace or "")
    own = sorted({str(p).replace("\\", "/") for p in (own_paths or ()) if p})
    checks = [p for p in own if _is_test_path(p) and _is_code(p)]
    if not workspace or not root.is_dir() or not checks:
        return []
    if not any(_is_code(p) and not _is_test_path(p) for p in own):
        return []
    try:
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", *checks],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    texts = {}
    for path in checks:
        try:
            texts[path] = (root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            texts[path] = ""
    heads: dict = {}
    imports, rebound = _imports_compared(root, checks, texts, timeout, heads)
    candidates: list = []
    places = _places_in_diff(proc.stdout, texts, imports, candidates if pairs is not None else None)
    reported = (rebound + places)[:_MAX_REPORTED]
    if pairs is not None:
        shown = _shown_forms(candidates, reported, texts, heads)
        pairs.extend(shown)
        if blocks is not None:
            at = {(pair[0], pair[1]) for pair in shown}
            for path, old_line, new_line, *_ in candidates:
                if (path, new_line) not in at:
                    continue
                was, now = _block(heads.get(path) or "", old_line), _block(texts.get(path) or "", new_line)
                if was is not None and was == now:
                    blocks[(path, new_line)] = now
    return reported


def _plain(path: Any) -> str:
    """A path of the record as the pairs write theirs: forward slashes, nothing in front."""
    text = str(path).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def on_record(pairs: Optional[List[Pair]], blocks: Optional[dict], events: Optional[Iterable[dict]],
              edits_now: int, book: Any) -> dict:
    """{(path, line now): a sentence} for the pairs whose case the request's own runs read as failed just
    before the check was edited and as passed just after, by a record complete enough to say so.

    What is taken from the record, and nothing from names or text: the order of this request's edits
    (`events`, each change of the files numbered as it was made, up to `edits_now`) and what its runs
    printed about one case of the function the check is in (`book`, src/case_verdicts.py). The sentence is
    written only when every edit of the request is on record with the files it touched, the check's file
    was first edited after the failed reading and last before the passed one, and no other file was
    recorded as edited between the two readings. An edit found afterwards by its effect, with no call on
    record for it, cannot be put in order: one of those and nothing is said. A file is clean when a
    request begins or it is not among the pairs at all, so the failed reading was of the check as it
    stood. Otherwise the pair stays as it is shown."""
    from src import case_verdicts
    if not pairs or not blocks or not isinstance(book, dict):
        return {}
    changes: List[Tuple[int, set]] = []
    for event in events or ():
        if not isinstance(event, dict) or not event.get("ok") or event.get("kind") not in ("mutation", "effect"):
            continue
        number = event.get("epoch")
        touched = {_plain(p) for p in event.get("paths") or () if p}
        if (not isinstance(number, int) or isinstance(number, bool) or event.get("unrecorded")
                or event.get("kind") != "mutation" or not touched):
            return {}
        changes.append((number, touched))
    if sorted(number for number, _ in changes) != list(range(1, int(edits_now or 0) + 1)):
        return {}       # an edit that is not on record, or a record that no longer goes back to the start
    said: dict = {}
    for path, line, _kind, _before, _after in pairs:
        block = blocks.get((path, line))
        mine = [number for number, touched in changes if path in touched]
        if block is None or not mine:
            continue
        got = case_verdicts.failed_then_passed(book, case_verdicts.place_of(path, block[0], block[1]), min(mine), max(mine))
        if got is None:
            continue
        if any(touched != {path} for number, touched in changes if got["failed_epoch"] < number <= got["passed_epoch"]):
            continue
        which = "a case in this function" if got["one_of_several"] else "the case this line is in"
        said[(path, line)] = (
            f"on record from this task's own runs: {which} was reported as failed in round {got['failed_round']}, "
            f"before the check was edited, and as passed in round {got['passed_round']}, after it, with the "
            "same runner and working directory; no edits to other files were recorded between those runs")
    return said


def _surrounding(source: str, node: ast.stmt, number: int, change: str) -> Optional[tuple]:
    """Lines of this assertion on either side of the exact change, or None
    when the change does not fit, or is no longer what is there."""
    lines = source.splitlines()
    block = change.split("\n")
    start = number - 1
    stop = start + len(block)
    if stop > node.end_lineno or lines[start:stop] != block:
        return None
    return lines[node.lineno - 1:start], lines[stop:node.end_lineno]


def _shown_forms(candidates: list, reported: List[Place], texts: dict, heads: dict) -> List[Pair]:
    """The candidates that can be shown: in a Python file, a line that the
    syntax of the earlier version says was one assertion and nothing else,
    paired with one that the syntax of the present version says is the same
    kind of line. `texts` and `heads` are the two versions as they were read
    (the earlier one, by the comparison of imports: no second reading). The
    change was read at another moment than the files, so each form is
    written only when the line at that place still reads, in the version it
    is taken from, exactly as the change gave it; otherwise what would be
    shown is some other line. Shown as the kind the place was reported with:
    two forms that read the same once cut are left out when the place is a
    changed condition (the cut hides the difference), two that differ are
    left out when it is a changed value (they should not), and a changed
    value is left out when either form interpolates (the change may be in
    what is not shown)."""
    at = {(path, line) for path, line, _ in reported}
    read: dict = {}
    shown: List[Pair] = []
    for path, old_line, new_line, kind, removed, added in candidates:
        if (path, new_line) not in at or not path.endswith(".py") or path not in heads:
            continue
        if path not in read:
            read[path] = (_assertions(heads[path]), _assertions(texts.get(path, "")))
        was, now = read[path]
        if not was or not now or old_line not in was or new_line not in now:
            continue
        context = _surrounding(heads[path], was[old_line], old_line, removed)
        if context is None or context != _surrounding(texts[path], now[new_line], new_line, added):
            continue
        if kind == "value" and (_interpolates(was[old_line]) or _interpolates(now[new_line])):
            continue
        before, after = _fragment(was[old_line]), _fragment(now[new_line])
        if not before or not after:
            continue
        if (kind == "value") != (before == after) or (kind == "condition" and _cut(before) == _cut(after)):
            continue
        shown.append((path, new_line, kind, _cut(before), _cut(after)))
    return shown


def _imports_compared(root: Path, paths: List[str], texts: dict, timeout: float,
                      heads: Optional[dict] = None) -> Tuple[dict, List[Place]]:
    """For Python files: the import lines of both versions (left out of the
    line-by-line comparison, however they are wrapped), and a place for each
    file where a name bound before is now bound from elsewhere or not at all.
    An import that only grows changes nothing a check relied on;
    one that binds an earlier name again, from somewhere else, does."""
    imports: dict = {}
    rebound: List[Place] = []
    for path in paths:
        if not path.endswith((".py", ".pyi")):
            continue
        before = _head_text(root, path, timeout)
        if heads is not None and before is not None:
            heads[path] = before        # the earlier version as read here, for whoever needs it again
        old = _import_facts(before) if before is not None else None
        new = _import_facts(texts.get(path, ""))
        if not old or not new:
            continue
        imports[path] = (old[0], new[0])
        if any(new[1].get(name) != origin for name, origin in old[1].items()):
            rebound.append((path, min(new[0]) if new[0] else 1, "condition"))
    return imports, rebound


_OLD_SIDE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")


def changed_head_lines(workspace: str, path: str, timeout: float = 10.0) -> Optional[frozenset]:
    """The line numbers, in the last commit's version of `path`, that the
    uncommitted difference removes or replaces; None when not known. Two
    readings taken around an edit tell which earlier lines that edit touched."""
    root = Path(workspace or "")
    rel = str(path).replace("\\", "/")
    if not workspace or not root.is_dir():
        return None
    try:
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", rel],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = set()
    for line in proc.stdout.splitlines():
        header = _OLD_SIDE.match(line)
        if header:
            count = int(header.group(2)) if header.group(2) is not None else 1
            lines.update(range(int(header.group(1)), int(header.group(1)) + count))
    return frozenset(lines)


def changed_existing_lines(workspace: str, path: str, timeout: float = 10.0) -> bool:
    """Whether the uncommitted difference of `path` removes or changes code
    that the last commit had (lines only added do not count)."""
    root = Path(workspace or "")
    rel = str(path).replace("\\", "/")
    if not workspace or not root.is_dir():
        return False
    try:
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", rel],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0 or not proc.stdout:
        return False
    try:
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    imports, rebound = _imports_compared(root, [rel], {rel: text}, timeout)
    return bool(rebound or _places_in_diff(proc.stdout, {rel: text}, imports))


def _shown_pairs(places: List[Place], pairs: Optional[List[Pair]], records: Optional[dict] = None) -> str:
    """A few of the places with the check as it stood and as it is now, or "".
    `records` (from `on_record`) adds, to the ones it has, what the request's own runs said."""
    at = {(path, line) for path, line, _ in places}
    shown = []
    for path, line, kind, before, after in pairs or []:
        if (path, line) not in at or not before or not after:
            continue
        form = (f"`{path}` line {line}: `{before}` (the same code, with a value in it changed)" if kind == "value"
                else f"`{path}` line {line}: `{before}` became `{after}`")
        record = (records or {}).get((path, line))
        shown.append(form + (f" ({record})" if record else ""))
        if len(shown) == _MAX_PAIRS:
            break
    return (" As they stood and as they are now, values left out: " + "; ".join(shown) + ".") if shown else ""


def audit_addendum(places: List[Place], pairs: Optional[List[Pair]] = None, records: Optional[dict] = None) -> str:
    """The extra audit step naming where existing checks were edited, or "".
    `pairs` (from `edited_checks`) adds the two forms of a few of them, and
    `records` (from `on_record`) what the request's own runs said of those."""
    if not places:
        return ""
    by_path: dict = {}
    for path, line, kind in places:
        by_path.setdefault(path, []).append(f"line {line}" + (" (removed)" if kind == "removed" else ""))
    listed = "; ".join(f"`{path}` " + ", ".join(items) for path, items in by_path.items())
    return (
        "\n- This request edited existing checks while it changed the code they exercise: " + listed + "."
        + _shown_pairs(places, pairs, records) + " A check "
        "that passes after you edited it shows the new behaviour; it does not show that what it checked before still "
        "holds. For each place, ask first whether some implementation satisfies both the request and the check as "
        "it stood. Read the situation the check set up from its inputs and fixtures, not from its name or message: "
        "it usually differs in some input from the situation the request describes, and code can tell the two apart. "
        "If such an implementation exists, the check as it stood should pass next to a new one for what was "
        "requested. Keep the edit only if you can show that none exists, and say why. Where it is allowed, run the "
        "check as it stood before your edit against the code as it is now, in an isolated copy that leaves your work "
        "untouched, and report what it shows. State what was left unverified."
    )
