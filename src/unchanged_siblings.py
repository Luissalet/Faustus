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

An import of the unchanged place among the tests. When the note is given
anyway, it can also name one file among the project's tests where an import
statement names the module the unchanged line is in (`test_links`), with
its line: somewhere to look for what is expected of that place. It is a
pointer and nothing more. The statement was read from the file's text, not
run: it does not show that the place is exercised (a package can hand out
another object under that name), that the behaviour is covered, or that
anything must change, and it opens no round. What is shown has to be there,
not guessed: the file is one the project tracks and this request did not
modify, a file named as a test before any helper kept beside the tests;
the import is a statement of the file as parsed (text in a comment or a
string is not one; nor one under the type-checking flag, its alias or the
other branch of its plain negation, while a condition that merely mentions
the flag decides nothing); a relative import that climbs out of every
folder of the project is not followed; and the dotted name it gives,
whatever alias it binds, leads to this file and to no other file of the
project. Two
modules of the same name in different packages are told apart by that
path, and a name that could be either is not used; nor is the bare last
word of a file inside a folder, which an installed package may share. Nothing is imported or
run, only tracked files are read, and the look is bounded in files, bytes
and time; when it finds nothing, nothing is said.
"""
from __future__ import annotations

import ast
import io
import re
import subprocess
import time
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


#: Limits of the look for a test that imports an unchanged place: tracked paths listed, test files read,
#: bytes read of each, and seconds for the whole of it.
MAX_LISTED = 20000
MAX_TESTS_READ = 300
MAX_TEST_BYTES = 300_000
TEST_LINK_SECONDS = 2.0

Link = Tuple[str, int]  # the file among the tests, and the line of the import statement
_NAME = re.compile(r"[A-Za-z_]\w*")


def _tracked(root: Path, timeout: float) -> List[str]:
    """Paths the project tracks, or [] when that cannot be told (then nothing is claimed)."""
    try:
        proc = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "ls-files", "-z"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    listed = [p for p in proc.stdout.split("\0") if p]
    return [] if len(listed) > MAX_LISTED else listed    # too large to tell one module from another cheaply


def _import_names(path: str, tracked: List[str]) -> List[str]:
    """Dotted names that lead to this Python file and to no other file the
    project tracks. Each ending of its path that is made of identifiers is a
    candidate (`lib/pkg/mod.py` gives `lib.pkg.mod`, `pkg.mod`, `mod`): which
    of them a test can use depends on what the project puts on its import
    path, and that is not looked into. So a candidate counts only if no
    other tracked file could answer to the same name, and a single word
    counts only when it is the file's whole path: the last word alone of a
    file further down (`mod`) is a name an installed package may also have,
    which nothing here can see."""
    parts = path.replace("\\", "/").split("/")
    if not parts[-1].endswith(".py"):
        return []
    stem = parts[-1][:-3]
    tail = parts[:-1] if stem == "__init__" else parts[:-1] + [stem]
    names = []
    for start in range(len(tail)):
        chosen = tail[start:]
        if not all(_NAME.fullmatch(p) for p in chosen) or (len(chosen) == 1 and start):
            continue
        as_module, as_package = "/".join(chosen) + ".py", "/".join(chosen) + "/__init__.py"
        answering = [p for p in tracked
                     if p in (as_module, as_package) or p.endswith("/" + as_module) or p.endswith("/" + as_package)]
        if answering == [path.replace("\\", "/")]:
            names.append(".".join(chosen))
    return names


def _flag_names(tree: ast.AST) -> set:
    """Names the type-checking flag goes by in this file: its own, and any it was imported as."""
    names = {"TYPE_CHECKING"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in ("typing", "typing_extensions"):
            names.update(alias.asname for alias in node.names if alias.name == "TYPE_CHECKING" and alias.asname)
    return names


def _runs(node: ast.AST, flags: set) -> Optional[List[ast.AST]]:
    """The statements of an `if` on the type-checking flag that are there
    to run, or None when the node is not one. Only the flag itself (`if
    FLAG:` keeps its `else`) and its plain negation (`if not FLAG:` keeps
    its body) are read; a condition that combines the flag with anything
    else says nothing here about which branch runs."""
    if not isinstance(node, ast.If):
        return None

    def is_flag(test: ast.AST) -> bool:
        return ((isinstance(test, ast.Name) and test.id in flags)
                or (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"))

    if is_flag(node.test):
        return list(node.orelse)
    if isinstance(node.test, ast.UnaryOp) and isinstance(node.test.op, ast.Not) and is_flag(node.test.operand):
        return list(node.body)
    return None


def _imports(tree: ast.AST, own_dirs: List[str]) -> List[Tuple[str, int, bool]]:
    """(dotted name, line, written relative to the file) for every name the
    file's import statements bring in, whatever they bind it to. A relative
    import is resolved against the file's own place in the project."""
    found: List[Tuple[str, int, bool]] = []
    flags = _flag_names(tree)
    pending = [tree]
    while pending:
        node = pending.pop()
        kept = _runs(node, flags)
        if kept is not None:
            pending.extend(kept)            # the branch kept for type checking is not followed
            continue
        if isinstance(node, ast.Import):
            found.extend((alias.name, node.lineno, False) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = node.level - 1
                if up >= len(own_dirs):
                    continue    # it climbs out of every folder of the project: what it names is not under it
                base = ".".join(own_dirs[:len(own_dirs) - up] + ([base] if base else []))
            if base:
                found.append((base, node.lineno, bool(node.level)))
            found.extend(((base + "." if base else "") + alias.name, node.lineno, bool(node.level))
                         for alias in node.names if alias.name != "*")
        pending.extend(ast.iter_child_nodes(node))
    return found


def test_links(workspace: str, found: List[Pair], modified_paths: Optional[Iterable[str]] = None,
               timeout: float = TEST_LINK_SECONDS) -> Dict[str, Link]:
    """For each unchanged place, one file among the project's tests with an
    import statement that names the module it is in: `{unchanged path:
    (file, line of the statement)}`. Only what the module docstring calls
    shown; {} when nothing is."""
    started = time.monotonic()
    root = Path(workspace or "")
    wanted = sorted({pair[0].replace("\\", "/") for pair in found or [] if pair[0].endswith(".py")})
    if not workspace or not wanted or not root.is_dir():
        return {}
    tracked = _tracked(root, timeout)
    if not tracked:
        return {}
    names = {path: _import_names(path, tracked) for path in wanted}
    names = {path: found_names for path, found_names in names.items() if found_names}
    if not names:
        return {}
    touched = {str(p).replace("\\", "/") for p in (modified_paths or ())}
    tests = [p for p in tracked if p.endswith(".py") and _is_test_path(p) and p not in touched and p not in wanted]

    def nearness(test: str) -> Tuple[int, int, int, str]:
        # A file named as a test goes before any helper or shared setup kept among the tests,
        # however near: those are read only when no test file shows the import.
        base = test.rsplit("/", 1)[-1]
        named = 0 if re.match(r"test_.+\.py$|.+_test\.py$", base) else 1
        best = 0
        for path in names:
            shared = 0
            for a, b in zip(test.split("/")[:-1], path.split("/")[:-1]):
                if a != b:
                    break
                shared += 1
            stem = path.rsplit("/", 1)[-1][:-3]
            best = max(best, shared * 2 + (1 if stem != "__init__" and stem in test.rsplit("/", 1)[-1] else 0))
        return (named, -best, len(test), test)

    words = {path: {name.rsplit(".", 1)[-1] for name in found_names} for path, found_names in names.items()}
    links: Dict[str, Link] = {}
    read = 0
    for test in sorted(tests, key=nearness):
        if len(links) == len(names) or read >= MAX_TESTS_READ or time.monotonic() - started > timeout:
            break
        full = _inside(root, test)
        if full is None:
            continue
        try:
            with open(full, "rb") as handle:
                raw = handle.read(MAX_TEST_BYTES + 1)
        except OSError:
            continue
        read += 1
        if len(raw) > MAX_TEST_BYTES:
            continue    # not read whole: nothing is concluded from part of a file
        text = raw.decode("utf-8", errors="replace")
        open_paths = [path for path in names if path not in links and any(word in text for word in words[path])]
        if not open_paths:
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError):
            continue
        brought = _imports(tree, test.split("/")[:-1])
        for path in open_paths:
            whole = path[:-3].replace("/", ".")
            whole = whole[:-len(".__init__")] if whole.endswith(".__init__") else whole
            lines = [line for name, line, relative in brought
                     if (name == whole if relative else name in names[path])]
            if lines:
                links[path] = (test, min(lines))
    return links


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


_POINTER = (
    " An import statement found among the tests is somewhere to look for what is expected of that place. It "
    "was read from the file's text, not run: it does not show that the place is exercised, that this behaviour "
    "is covered, or that anything there must change."
)


def _listed(found: List[Pair], links: Optional[Dict[str, Link]] = None) -> str:
    """Each unchanged line with the replaced line it is tied to, so that each
    can be settled on its own and a check of one is not taken for all; and,
    where one was shown, a test of the project that imports its module."""
    reads = {"new": "what the replacement brought already appears in that statement",
             "earlier": "only what was replaced appears in that statement",
             "unknown": "whether it already carries what the replacement brought could not be determined"}

    def imported_by(path: str) -> str:
        link = (links or {}).get(path.replace("\\", "/"))
        return (f"; an import statement naming this module was found among the project's tests, in `{link[0]}` "
                f"line {link[1]}") if link else ""

    return "; ".join(f"`{path}` line {line} (with `{origin}` line {at}; {reads.get(status, reads['unknown'])}"
                     f"{imported_by(path)})"
                     for path, line, origin, at, status in found)


def _pointer(found: List[Pair], links: Optional[Dict[str, Link]]) -> str:
    return _POINTER if links and any(pair[0].replace("\\", "/") in links for pair in found) else ""


def audit_addendum(found: List[Pair], links: Optional[Dict[str, Link]] = None) -> str:
    """The extra audit step naming those places, or ""."""
    if not found:
        return ""
    return (
        "\n- Your own search also showed " + _listed(found, links) + ", which this request left unchanged next to the "
        "lines it replaced. " + _QUESTION + _pointer(found, links) + " State what was left unverified."
    )


def edit_note(found: List[Pair], links: Optional[Dict[str, Link]] = None) -> str:
    """The same question in the result of the edit that replaced the line,
    while the work is still open: asked only at the end, it is answered by
    defending what was already delivered."""
    if not found:
        return ""
    return (
        "\n[Harness note] Your search also showed " + _listed(found, links) + ", tied to the line this edit replaced and "
        "still as it was. " + _QUESTION + _pointer(found, links)
    )
