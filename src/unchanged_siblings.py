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
and time; when it finds nothing, nothing is said. For a literal key
change, the same pointer can locate keys written in literal inputs to
calls with the reader's name. This is a comparison of spellings in one
file. Neither the identity of the callee nor coverage follows from it.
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

from src.process_hidden import run_hidden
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


def _statements(tree: ast.AST, source: str) -> Callable[[int], Optional[str]]:
    """line number -> the code of the one simple statement that holds it, for
    Python source that parses: its own extent, comments left out. A call or
    an assignment wrapped over several lines says one thing, so what it
    carries is read over the whole of it; a comment, or another statement on
    the same line, is not part of it. None where that cannot be told (not
    Python, does not parse, two statements share the line): the caller then
    claims nothing beyond the line it was shown."""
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


def _single_changes(lines: List[str], changed: set) -> Dict[tuple, List[int]]:
    """Index lines with one changed element by the exact text on either side.
    Preserve indentation and punctuation. Duplicate contexts cannot identify a pair."""
    locations: Dict[tuple, List[int]] = {}
    for i, line in enumerate(lines):
        hits = [m for m in _ELEMENT.finditer(line) if m.group() in changed]
        if len(hits) == 1:
            hit = hits[0]
            locations.setdefault((line[:hit.start()], line[hit.end():]), []).append(i)
    return locations


def _replaced_lines(diff: str) -> Dict[str, List[Tuple[str, set, int, Optional[set]]]]:
    """path -> (removed line, elements on it that its replacement dropped,
    line where the replacement now stands, elements the replacement brought).
    When the last field is None the line points only to the start of the block."""
    out: Dict[str, List[Tuple[str, set, int, Optional[set]]]] = {}
    path = ""
    start = 0
    removed: List[str] = []
    added: List[str] = []

    def flush() -> None:
        if path and removed and added:
            kept = set().union(*(_elements(line) for line in added))
            before = set().union(*(_elements(line) for line in removed))
            if len(removed) == 1 and (len(added) == 1 or len(kept - before) == 1):
                # A single replacement may wrap onto several lines.
                if before - kept:
                    out.setdefault(path, []).append((removed[0].strip(), before - kept, start, kept - before))
            else:
                # The order may have changed. Never credit a reader with an
                # element brought by another edit in the same block.
                old = _single_changes(removed, before - kept)
                new = _single_changes(added, kept - before)
                paired = {offsets[0]: new[key][0] for key, offsets in old.items()
                          if len(offsets) == 1 and len(new.get(key, [])) == 1}
                for offset, line in enumerate(removed):
                    gone = _elements(line) - kept
                    if gone:
                        index = paired.get(offset)
                        came = _elements(added[index]) - before if index is not None else None
                        out.setdefault(path, []).append((line.strip(), gone, start + (index or 0), came))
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

_Lookup = Tuple[str, Tuple[str, ...], str, str]  # function, mapping path, earlier and replacement keys


class _Findings(list):
    """Keep transient lookup details out of the public tuples and ledger marks."""
    def __init__(self):
        super().__init__()
        self.lookups: Dict[Pair, _Lookup] = {}


def _lookup(tree: ast.AST, number: int, gone: set, came: set) -> Optional[_Lookup]:
    """One literal key read with .get from the first parameter, possibly through nested mappings."""
    if len(gone) != 1 or len(came) != 1:
        return None
    try:
        old, new = (ast.literal_eval(next(iter(tokens))) for tokens in (gone, came))
    except (SyntaxError, ValueError):
        return None
    if not isinstance(old, str) or not isinstance(new, str) or old == new:
        return None
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.lineno <= number <= n.end_lineno]
    if len(functions) != 1:
        return None
    func = functions[0]
    params = func.args.posonlyargs + func.args.args
    if params and params[0].arg in ('self', 'cls'):
        params = params[1:]
    if not params:
        return None
    reads = [n.func.value for n in ast.walk(func) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == 'get' and n.args
             and isinstance(n.args[0], ast.Constant) and n.args[0].lineno == number and n.args[0].value == old]
    if len(reads) != 1:
        return None
    mapping = reads[0]
    path = []
    while isinstance(mapping, ast.Subscript) and isinstance(mapping.slice, ast.Constant):
        if not isinstance(mapping.slice.value, str):
            return None
        path.append(mapping.slice.value)
        mapping = mapping.value
    if isinstance(mapping, ast.Name) and mapping.id == params[0].arg:
        return func.name, tuple(reversed(path)), old, new
    return None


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
        proc = run_hidden(
            ["git", "--no-optional-locks", "-C", str(root), "diff", "--no-color", "--no-ext-diff", "--relative",
             "-U0", "HEAD", "--", *changed],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    anchors: List[Tuple[str, set, str, int, Optional[set]]] = []
    for path, lines in _replaced_lines(proc.stdout).items():
        anchors.extend((text, gone, path, at, came) for text, gone, at, came in lines if text in seen.get(path, {}))
    if not anchors:
        return []
    already = set(shown or ())
    found = _Findings()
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
        try:
            tree = ast.parse(source) if path.endswith((".py", ".pyi")) else None
        except (SyntaxError, ValueError, RecursionError):
            tree = None
        statement = _statements(tree, source) if tree else lambda number: None
        where = {}
        for number, line in enumerate(current, 1):
            where.setdefault(line.strip(), number)
        hits: Dict[Pair, Tuple[set, set]] = {}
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
                    if code is None or came is None:
                        state = "unknown"
                    else:
                        state = "new" if came & _elements(code) else "earlier"
                    pair = (path, where[text], origin, at, state)
                    if mark(pair) not in already:
                        hits[pair] = gone, came or set()
        if hits:
            selected = sorted(hits, key=lambda p: p[1])[:MAX_PER_FILE]
            found.extend(selected)
            for pair in selected:
                if tree and pair[-1] != 'unknown':
                    lookup = _lookup(tree, pair[1], *hits[pair])
                    if lookup:
                        found.lookups[pair] = lookup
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
        proc = run_hidden(["git", "--no-optional-locks", "-C", str(root), "ls-files", "-z"],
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


def _walk(tree: ast.AST, *, tests_only: bool = False) -> Iterable[ast.AST]:
    """Skip type-only branches. For input examples look inside test bodies
    only, excluding nested definitions, decorators and default arguments."""
    flags = _flag_names(tree)
    pending = [(tree, False)]
    while pending:
        node, inside = pending.pop()
        kept = _runs(node, flags)
        if kept is not None:
            pending.extend((child, inside) for child in kept)
            continue
        if tests_only:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not inside and node.name.startswith("test"):
                    pending.extend((child, True) for child in node.body)
                continue
            if isinstance(node, ast.Lambda) or (inside and isinstance(node, ast.ClassDef)):
                continue
        if inside or not tests_only:
            yield node
        pending.extend((child, inside) for child in ast.iter_child_nodes(node))


def _imports(tree: ast.AST, own_dirs: List[str]) -> List[Tuple[str, int, bool]]:
    """(dotted name, line, written relative to the file) for every name the
    file's import statements bring in, whatever they bind it to. A relative
    import is resolved against the file's own place in the project."""
    found: List[Tuple[str, int, bool]] = []
    for node in _walk(tree):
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
    return found


class _Links(dict):
    def __init__(self):
        super().__init__()
        self.inputs: Dict[Pair, str] = {}


def _literal_keys(arg: ast.AST, path: Tuple[str, ...]) -> Dict[str, int]:
    """Locations only in a literal mapping with unambiguous keys at every level."""
    for step in (*path, None):
        if not isinstance(arg, ast.Dict):
            return {}
        keys = {k.value: (k.lineno, v) for k, v in zip(arg.keys, arg.values)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        if len(keys) != len(arg.keys):
            return {}  # duplicate, dynamic or unpacked keys
        if step is None:
            return {key: line for key, (line, _) in keys.items()}
        if step not in keys:
            return {}
        arg = keys[step][1]
    return {}


def _input_note(tree: ast.AST, lookup: _Lookup) -> str:
    name, path, old, new = lookup
    sites: Dict[str, int] = {}
    together = False
    for call in _walk(tree, tests_only=True):
        if not isinstance(call, ast.Call) or not call.args:
            continue
        if not ((isinstance(call.func, ast.Name) and call.func.id == name)
                or (isinstance(call.func, ast.Attribute) and call.func.attr == name)):
            continue
        keys = _literal_keys(call.args[0], path)
        together |= old in keys and new in keys
        for key, line in keys.items():
            if key in (old, new):
                sites[key] = min(line, sites.get(key, line))
    if not sites:
        return ""

    def location(key: str) -> str:
        return f"at line {sites[key]}" if key in sites else "unseen in those inputs"

    combination = ""
    if len(sites) == 2:
        combination = ", seen together" if together else ", seen only separately in those inputs"
    return ("; in unambiguous literal first arguments here at the same mapping path in test calls "
            f"named like the reader, earlier key {location(old)}, replacement key {location(new)}{combination}")


def _test_rank(test: str, path: str) -> Tuple[int, int, int, str]:
    """Spend the bounded reads on conventional names first. A name never proves an import."""
    parts = test.split("/")
    source = path.split("/")
    shared = 0
    for a, b in zip(parts[:-1], source[:-1]):
        if a != b:
            break
        shared += 1
    stem = source[-1][:-3]
    if stem == "__init__" and len(source) > 1:
        stem = source[-2]
    base = parts[-1][:-3]
    subjects = []
    if base.startswith("test_") and len(base) > 5:
        subjects.append(base[5:])
    if base.endswith("_test") and len(base) > 5:
        subjects.append(base[:-5])
    if stem in subjects:
        tier = 0
    elif any(f"_{stem}_" in f"_{subject}_" for subject in subjects):
        tier = 1
    else:
        tier = 2 if subjects else 3  # helpers kept among the tests come last
    return tier, -shared, len(test), test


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

    # Read a file only once even if it imports several modules. Its best rank
    # determines when to read it, but each module keeps its own best import.
    order = sorted(min(_test_rank(test, path) for path in names) for test in tests)
    chosen = {}
    words = {path: {name.rsplit(".", 1)[-1] for name in found_names} for path, found_names in names.items()}
    links = _Links()
    read = 0
    for rank in order:
        if read >= MAX_TESTS_READ or time.monotonic() - started > timeout:
            break
        if len(chosen) == len(names) and rank >= max(chosen.values()):
            break  # no remaining file can improve any module's link
        test = rank[-1]
        candidates = [p for p in names if p not in chosen or _test_rank(test, p) < chosen[p]]
        if not candidates:
            continue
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
        open_paths = [path for path in candidates if any(word in text for word in words[path])]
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
                chosen[path] = _test_rank(test, path)
                links[path] = (test, min(lines))
                for pair, lookup in getattr(found, 'lookups', {}).items():
                    if pair[0].replace("\\", "/") == path:
                        links.inputs.pop(pair, None)
                        if time.monotonic() - started <= timeout:
                            links.inputs[pair] = _input_note(tree, lookup)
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
             "unknown": "the edit location may be the start of the block; whether the statement already "
                        "carries what the replacement brought could not be determined"}

    def describe(pair: Pair) -> str:
        path, line, origin, at, status = pair
        link = (links or {}).get(path.replace("\\", "/"))
        detail = reads.get(status, reads["unknown"])
        if link:
            detail += (f"; an import statement naming this module was found among the project's tests, "
                       f"in `{link[0]}` line {link[1]}")
            detail += getattr(links, 'inputs', {}).get(pair, '')
        return f"`{path}` line {line} (with `{origin}` line {at}; {detail})"

    return "; ".join(map(describe, found))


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
