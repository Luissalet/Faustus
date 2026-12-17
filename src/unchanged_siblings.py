"""Places a request's own search showed next to the lines it changed, left as they were.

Why it exists. Measured 17-12-2026, three runs of the same task: the run
searched for two names, the search showed them in two modules, it read both,
changed one and finished after compiling. The other module read the same
names from the same configuration and was what the rest of the system used.
Nothing failed, no test was edited, no name was removed: no other check
could see that half of what its own search had shown was left behind.

Evidence, not inference. The link has to be demonstrated by what the run
itself observed and did:
- a search of this request printed lines of two files (`path:line:text`);
- in one of them, a printed line is among those this request removed, and
  an identifier or literal on it was replaced (it is not on the lines that
  took its place);
- in the other file, which this request did not modify, a printed line
  still stands, carries that same element and shares with the removed line
  a second expression that does not involve it (the same lookup, the same
  imported function).

A name that merely appears in two places is not a link: the same word on
two objects, or the same function name imported from two modules, reports
nothing. Having read the other file is not a check of its behaviour, so it
does not silence the note. Nothing is executed, the note shows places and
never the pattern or the values, and it asks: the unchanged place may be
exactly right as it is.
"""
from __future__ import annotations

import ast
import io
import re
import subprocess
import tokenize
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from src.edited_checks import _HUNK, _is_code
from src.removed_public_names import _is_test_path

_PRINTED = re.compile(r"^(?P<path>(?:[A-Za-z]:)?[^\s:][^:\n]*?):(?P<n>\d+):(?P<text>.*)$")
_SEARCH_COMMAND = re.compile(r"(?:^|[\s;&|(])(?:grep|egrep|fgrep|rg|ag|ack|findstr)\b|\bgit\s+grep\b")
_SEARCH_TOOLS = frozenset({"grep", "search", "search_files", "rg"})
_ELEMENT = re.compile(r"'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|[A-Za-z_]\w+")
_CHAIN = re.compile(r"[A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*|\[[^\]\n]{1,60}\])+")
_OWN_OBJECT = re.compile(r"^(?:self|this|cls|super)\b")
MAX_LINES = 800
MAX_FILES = 3
MAX_PER_FILE = 3

Seen = Dict[str, Dict[str, int]]  # path -> printed text (stripped) -> line number then


def observe(seen: Seen, tool: str, command: str, output: str, shell: bool,
            relative: Optional[Callable[[str], str]] = None) -> None:
    """Keep the lines a search printed. Only searches count: the same shape
    printed by another command is not evidence of having looked for something."""
    if not (tool in _SEARCH_TOOLS or (shell and _SEARCH_COMMAND.search(command or ""))):
        return
    kept = sum(len(lines) for lines in seen.values())
    for raw in (output or "").splitlines():
        if kept >= MAX_LINES:
            return
        match = _PRINTED.match(raw)
        if not match or not match.group("text").strip():
            continue
        path = match.group("path").replace("\\", "/")
        if relative is not None:
            path = (relative(path) or path).replace("\\", "/")
        path = re.sub(r"^\./", "", path)
        lines = seen.setdefault(path, {})
        text = match.group("text").strip()
        if text not in lines:
            lines[text] = int(match.group("n"))
            kept += 1


def _elements(line: str) -> set:
    return {t for t in _ELEMENT.findall(line) if len(t.strip("'\"")) >= 2}


def _code_only(segment: str) -> Optional[str]:
    """The segment without its comments, or None when it cannot be read as code."""
    try:
        kept = [tok.string for tok in tokenize.generate_tokens(io.StringIO(segment + "\n").readline)
                if tok.type != tokenize.COMMENT]
    except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
        return None
    return " ".join(kept)


def _statements(path: str, source: str) -> Callable[[int], Optional[str]]:
    """line number -> the code of the one simple statement that holds it, for
    Python source that parses: its own extent, comments left out. A call or
    an assignment wrapped over several lines says one thing, so what it
    carries is read over the whole of it; a comment, or another statement on
    the same line, is not part of it. None where that cannot be told (not
    Python, does not parse, two statements share the line): the caller then
    claims nothing beyond the line it was shown."""
    if not path.endswith((".py", ".pyi")):
        return lambda number: None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return lambda number: None
    simple = [node for node in ast.walk(tree)
              if isinstance(node, ast.stmt) and not isinstance(getattr(node, "body", None), list)
              and not hasattr(node, "cases")]

    def one(number: int) -> Optional[str]:
        holding = [node for node in simple
                   if node.lineno <= number <= (getattr(node, "end_lineno", None) or node.lineno)]
        if len(holding) != 1:
            return None
        segment = ast.get_source_segment(source, holding[0])
        return _code_only(segment) if segment else None
    return one


def _chains(line: str, without: Iterable[str]) -> set:
    """Lookups and qualified names on a line that do not involve `without`."""
    found = set()
    for chain in _CHAIN.findall(line):
        flat = re.sub(r"\s+", "", chain)
        if _OWN_OBJECT.match(flat) or any(item in flat for item in without):
            continue
        found.add(flat)
    return found


def _replaced_lines(diff: str) -> Dict[str, List[Tuple[str, set, int, set]]]:
    """path -> (removed line, elements on it that its replacement dropped,
    line where the replacement now stands, elements the replacement brought)."""
    out: Dict[str, List[Tuple[str, set, int, set]]] = {}
    path = ""
    start = 0
    removed: List[str] = []
    added: List[str] = []

    def flush() -> None:
        if path and removed and added:
            kept = set().union(*(_elements(line) for line in added))
            before = set().union(*(_elements(line) for line in removed))
            for offset, line in enumerate(removed):
                gone = _elements(line) - kept
                if gone:
                    out.setdefault(path, []).append(
                        (line.strip(), gone, start + min(offset, len(added) - 1), kept - before))
        removed.clear()
        added.clear()

    for line in diff.splitlines():
        header = _HUNK.match(line)
        if line.startswith("diff --git"):
            flush()
            path = ""
        elif header:
            flush()
            start = int(header.group(3)) or int(header.group(1))
        elif line.startswith("+++ "):
            target = line[4:].strip()
            path = target[2:] if target.startswith("b/") else ""
        elif line.startswith("--- ") and not removed and not added:
            continue
        elif line.startswith("-"):
            removed.append(line[1:])
        elif line.startswith("+"):
            added.append(line[1:])
    flush()
    return out


#: unchanged path, its line, replaced path, the line that replaced it, and whether
#: the unchanged line already carries what the replacement brought ("new") or only
#: what it took away ("earlier").
Pair = Tuple[str, int, str, int, str]


def _inside(root: Path, path: str) -> Optional[Path]:
    """`path` under the root after resolving links, or None: a line a search
    printed can name any file, and nothing outside the workspace is read."""
    try:
        base = root.resolve()
        full = (base / path).resolve()
        full.relative_to(base)
    except (OSError, ValueError):
        return None
    return full


def unchanged_siblings(workspace: str, own_paths: Optional[Iterable[str]], modified_paths: Optional[Iterable[str]],
                       seen: Optional[Seen], timeout: float = 10.0, shown: Iterable[str] = ()) -> List[Pair]:
    """Pairs of an unchanged line of code that this request's search showed
    and the replaced line it is demonstrably tied to. `shown` holds marks
    (see `mark`) of pairs already reported, left out before the limit applies."""
    root = Path(workspace or "")
    if not workspace or not root.is_dir() or not seen:
        return []
    touched = {str(p).replace("\\", "/") for p in (modified_paths or ())}
    changed = sorted(p for p in {str(p).replace("\\", "/") for p in (own_paths or ())}
                     if p in seen and _is_code(p) and not _is_test_path(p))
    others = [p for p in seen if p not in touched and _is_code(p) and not _is_test_path(p)]
    if not changed or not others:
        return []
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", *changed],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    anchors: List[Tuple[str, set, str, int, set]] = []
    for path, lines in _replaced_lines(proc.stdout).items():
        anchors.extend((text, gone, path, at, came) for text, gone, at, came in lines if text in seen.get(path, {}))
    if not anchors:
        return []
    already = set(shown or ())
    found: List[Pair] = []
    files = 0
    for path in sorted(others):
        full = _inside(root, path)
        if full is None:
            continue
        try:
            source = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        current = source.splitlines()
        statement = _statements(path, source)
        where = {}
        for number, line in enumerate(current, 1):
            where.setdefault(line.strip(), number)
        hits: List[Pair] = []
        for text in seen[path]:
            if text not in where:
                continue  # that line is no longer there as it was shown
            tokens = _elements(text)
            for anchor, gone, origin, at, came in anchors:
                shared = gone & tokens
                if shared and _chains(anchor, shared) & _chains(text, shared):
                    # Over the statement's own code when that can be told; otherwise
                    # nothing is claimed to be there already.
                    code = statement(where[text])
                    if code is None:
                        state = "unknown"   # which statement of the line holds what is not told: nothing is claimed
                    else:
                        state = "new" if came & _elements(code) else "earlier"
                    pair = (path, where[text], origin, at, state)
                    if mark(pair) not in already and pair not in hits:
                        hits.append(pair)
        if hits:
            found.extend(sorted(hits, key=lambda p: p[1])[:MAX_PER_FILE])
            files += 1
        if files >= MAX_FILES:
            break
    return found


def mark(pair: Pair) -> str:
    return f"sibling_shown:{pair[2]}:{pair[3]}>{pair[0]}:{pair[1]}"


_QUESTION = (
    "Does that place share the change, or must it keep its behaviour? Settle it by tracing where the values "
    "it handles come from and where they go, not by what they are called. What would this place do differently if "
    "the change applied here? Where relevant and allowed, exercise an input that tells the requested behaviour from "
    "the previous one: a check that would also have passed before shows only compatibility, and reading or "
    "compiling is not a check. Settle each pair on its own. If the two places have separate contracts, name the "
    "evidence for that boundary."
)


def _listed(found: List[Pair]) -> str:
    """Each unchanged line with the replaced line it is tied to, so that each
    can be settled on its own and a check of one is not taken for all."""
    reads = {"new": "what the replacement brought already appears in that statement",
             "earlier": "only what was replaced appears in that statement",
             "unknown": "whether it already carries what the replacement brought could not be determined"}
    return "; ".join(f"`{path}` line {line} (with `{origin}` line {at}; {reads.get(status, reads['unknown'])})"
                     for path, line, origin, at, status in found)


def audit_addendum(found: List[Pair]) -> str:
    """The extra audit step naming those places, or ""."""
    if not found:
        return ""
    return (
        "\n- Your own search also showed " + _listed(found) + ", which this request left unchanged next to the "
        "lines it replaced. " + _QUESTION + " State what was left unverified."
    )


def edit_note(found: List[Pair]) -> str:
    """The same question in the result of the edit that replaced the line,
    while the work is still open: asked only at the end, it is answered by
    defending what was already delivered."""
    if not found:
        return ""
    return (
        "\n[Harness note] Your search also showed " + _listed(found) + ", tied to the line this edit replaced and "
        "still as it was. " + _QUESTION
    )
