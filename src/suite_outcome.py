"""Test runs of a request whose failures nothing later cleared, for the closing audit.

Why it exists. Measured 17-12-2026: a run changed a loader, ran the project's
suite, saw one existing test fail, called the failure expected because the
request changed nearby behaviour, and delivered. The test protected something
the request never asked to change. Nothing in the audit put the failing check
in front of the run again.

Evidence is taken when a test command is executed, never by re-reading text:
a transcript that was only read, or a line of data that happens to say
"1 failed", is not a run. Each run is kept under its scope: the runner, the
directory it ran in, what it was pointed at and every argument that is not
known to change only how the run is shown or scheduled. An argument whose
effect is unknown is kept, so two runs that differ by it are different runs.
A run fails when its output reports a positive number of failures in any of
its parts, whatever a pipe did to the exit code, or when it exits non-zero
without reporting anything. A failure is cleared only by a later run that
completed green and demonstrably covers it: the same scope, or the same
directory and arguments pointed at something that contains it. Another
tool's OK, another directory, another package or a run that leaves part out
clears nothing. Nothing is executed here and no cause is presumed.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

MAX_NAMES = 6
MAX_RUNS = 24
_SCAN = 60_000

# A positive count of failures, per runner family.
_FAILING = (
    re.compile(r"^FAILED \((?:failures|errors|unexpected successes)=[1-9]\d*[^)\n]*\)", re.M),
    re.compile(r"^(?:[\w ]+: )?=*\s*(?:[\w ]{1,40}: )?(?:\d+ \w+, )*[1-9]\d* (?:failed|errors?|exceptions?)\b[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M),
    re.compile(r"^Tests?:?\s+(?:[^\n]*?\s)?[1-9]\d* failed\b[^\n]*$", re.M),
    re.compile(r"^\s*[1-9]\d* failing\b[^\n]*$", re.M),
    re.compile(r"^FAIL\t\S+[^\n]*$", re.M),
    re.compile(r"^test result: FAILED\.[^\n]*$", re.M),
)
_PASSING = (
    re.compile(r"^OK(?: \([^)\n]*\))?\s*$", re.M),
    re.compile(r"^(?:[\w ]+: )?=*\s*(?:[\w ]{1,40}: )?[1-9]\d* passed\b[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M),
    re.compile(r"^Tests?:?\s+(?:[^\n]*?\s)?[1-9]\d* passed\b[^\n]*$", re.M),
    re.compile(r"^\s*[1-9]\d* passing\b[^\n]*$", re.M),
    re.compile(r"^ok  ?\t\S+[^\n]*$", re.M),
    re.compile(r"^test result: ok\.[^\n]*$", re.M),
)
_NAMES = (
    re.compile(r"^(?:FAIL|ERROR): (\S+(?: \([^)\n]+\))?)", re.M),
    re.compile(r"^(?:FAILED|ERROR) ([^\s(]\S*?)(?: - [^\n]*)?$", re.M),
    re.compile(r"^--- FAIL: (\S+)", re.M),
    re.compile(r"^test (\S+) \.\.\. FAILED$", re.M),
)

_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=\S*$")
_SHAPING = re.compile(r"^\s*(?:tail|head|grep|egrep|rg|tee|cat|less|more|sed|awk|sort|uniq|wc|cut|tr|findstr|select-string)\b", re.I)
_REDIRECT = re.compile(r"\s(?:\d?>>?\s*&?\d|\d?>>?\s*\S+|&>\s*\S+)")
_WRAPPERS = frozenset({"timeout", "time", "nice", "env", "sudo", "xvfb-run", "stdbuf", "poetry", "uv", "pipenv", "hatch",
                       "pdm", "conda", "run", "npx", "bundle", "exec", "command"})
_INTERPRETERS = re.compile(r"^(?:python[\d.]*|py|node|bash|sh|ruby|php|perl|deno|bun)$", re.I)
_RUNNERS = re.compile(r"^(?:pytest|py\.test|nosetests|nose2|tox|nox|jest|vitest|mocha|ava|ctest|phpunit|rspec|behave)$", re.I)
_SUBCOMMAND_RUNNERS = {
    "go": ("test",), "cargo": ("test", "nextest"), "npm": ("test", "t"), "pnpm": ("test",), "yarn": ("test",),
    "make": ("test", "tests", "check"), "dotnet": ("test",), "mvn": ("test", "verify"), "gradle": ("test", "check"),
    "gradlew": ("test", "check"), "rake": ("test", "spec"), "swift": ("test",), "mix": ("test",), "bazel": ("test",),
    "deno": ("test",), "bun": ("test",), "django-admin": ("test",),
}
#: Runners whose targets are dotted module paths, where a dot descends.
_DOTTED_RUNNERS = re.compile(r"^(?:unittest|nose2?|manage\.py test|django-admin test|(?:run[_-]?)?tests?(?:[_-]\w+)?\.py)$")
_TEST_SCRIPT = re.compile(r"^(?:run[_-]?)?tests?(?:[_-]\w+)?(?:\.\w+)?$", re.I)
_VERBOSITY = re.compile(r"^(?:-v+|-q+|--verbose|--quiet|--tb(?:=\S+)?|--color(?:=\S+)?|--no-header|-r\w*|--verbosity(?:=\S+)?"
                        r"|-s|-x|--exitfirst|--failfast|--no-fail-fast)$")
#: Flags whose value says how the run is scheduled, not what runs: both are left out of the scope.
_VALUE_FLAGS = frozenset({"-n", "-j", "--jobs", "--parallel", "--timeout", "--maxfail", "--durations"})
#: Flags that select which tests run: they are part of the scope.
_SELECT_FLAGS = frozenset({"-k", "-m", "-run", "--run", "-t", "--filter", "--tests", "--grep", "-g", "--testNamePattern"})
#: Flags whose value names something left OUT of the run: kept with their value as one item of the
#: scope, so the value is never read as something the run was pointed at.
_EXCLUDE_FLAGS = frozenset({"--ignore", "--ignore-glob", "--deselect", "--exclude", "--skip", "--exclude-dir"})
#: Options known to take exactly one value that is not something to run. Only how a run is shown uses
#: this: the word after one of them is its value, so the words after that are again what was run.
_ONE_VALUE_FLAGS = frozenset({"-p", "-o", "-c", "-W", "--rootdir", "--settings", "--config", "--basetemp", "--junitxml",
                              "--import-mode", "--confcutdir"})


def _base(token: str) -> str:
    return re.sub(r"\.exe$", "", re.split(r"[\\/]", token.strip("\"'"))[-1], flags=re.I)


def without_parameters(case: str) -> str:
    """A test case's name as it may be shown. A name is a file, `::`, and
    the case; what stands between brackets at the end of the case are the
    values it was run with, which may be anything, so a short mark takes
    their place. The mark is the same for the same values and differs for
    different ones, so two cases can still be told apart, here and in any
    other note that names them. When the case opens a bracket and does not
    end with its close (the line it was read from was cut inside the
    values), nothing from the bracket on is shown and no mark is made up
    from a piece of them. Brackets in the file's path are part of the path,
    and a name with no case part is left as it is. Comparing cases is done
    on the name as printed, never on this."""
    path, separator, name = str(case).partition("::")
    head, bracket, rest = name.partition("[")
    if not separator or not bracket:
        return str(case)
    if rest == "...]" or re.fullmatch(r"#[0-9a-f]{6}\]", rest):
        return str(case)        # already as it is shown: doing it twice changes nothing
    if not rest.endswith("]"):
        return f"{path}::{head}[...]"
    import hashlib
    return f"{path}::{head}[#{hashlib.sha1(rest[:-1].encode('utf-8', 'replace')).hexdigest()[:6]}]"


def _segments(command: str) -> List[List[str]]:
    """Token lists of the command's steps, without env assignments, output
    shaping after a pipe and redirections."""
    out: List[List[str]] = []
    for step in re.split(r"&&|\|\||;|\n", command or ""):
        first = step.split("|", 1)[0]
        first = _REDIRECT.sub(" ", " " + first + " ")
        tokens = re.findall(r"(?:\"[^\"]*\"|'[^']*'|[^\s\"']+|[\"'])+", first)
        while tokens and (_ENV_ASSIGN.match(tokens[0]) or _base(tokens[0]).lower() in _WRAPPERS
                          or re.fullmatch(r"-{1,2}[\w-]+(?:=\S+)?|\d+[smh]?", tokens[0])):
            tokens.pop(0)
        if tokens:
            out.append(tokens)
    return out


def _join_dir(base: str, step: str) -> str:
    step = step.strip("\"'")
    if not base or step.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:", step):
        return step
    return base.rstrip("/\\") + "/" + step


def scope(command: str, cwd: str = "") -> Optional[str]:
    """What a test command runs, in a form two runs of the same thing share,
    or None when the command is not a test run. A command that runs tests more
    than once has one scope for all of it: its output cannot be told apart, so
    it is evidence about the whole command and about nothing smaller."""
    found = _scopes(command, cwd)
    if not found:
        return None
    return found[0] if len(found) == 1 else "compound|" + " ;; ".join(found)


_PARTS = re.compile(r"&&|\|\||;|\n")
_REDIRECT = re.compile(r"(?:\d+|&)?>{1,2}\s*(\S*)")
_NOWHERE = frozenset({"/dev/null", "NUL", "nul", "$null"})
#: What a test run's output may be piped into and still be only read.
_READERS = frozenset({"tail", "head", "grep", "egrep", "fgrep", "wc", "cat"})


def targets(command: str, cwd: str = "") -> List[str]:
    """The files or folders a test command was pointed at, as the command
    gave them (joined to the directory it moved into), for whoever wants to
    check them against a project. Nothing is run and nothing is assumed to
    exist. A selection inside a file keeps its `::` part. Only a run known
    to have asked for what it names, whole, gives targets: one that chose
    cases by name, left something out, only collected, re-ran what failed
    last, or carried any option whose effect on what runs is not known
    (`-k`, `-kexpr`, `-m`, `--deselect`, `--ignore`, `--collect-only`,
    `--lf`...) names none. Options that only change how a run is shown or
    scheduled are not part of a scope and do not count."""
    found: List[str] = []
    for key in _scopes(command or "", cwd):
        items = key.partition("|")[2].split()
        if any(item.startswith("-") for item in items):
            continue    # an option that selects, leaves out, only collects, or whose effect is not known
        where = next((t[3:].replace("%20", " ") for t in items if t.startswith("cd=")), "")
        for item in items:
            if item.startswith(("cd=", "-")) or "=" in item.split("::", 1)[0]:
                continue
            path = item.replace("%20", " ")
            if where and not re.match(r"^(?:[A-Za-z]:)?[\\/]", path):
                path = where.rstrip("/\\") + "/" + path
            if path not in found:
                found.append(path)
    return found


def _sends_output_elsewhere(part: str) -> bool:
    """A redirection to anything but another stream or nowhere, or a pipe into
    anything but a filter that only reads."""
    for found in _REDIRECT.finditer(part):
        target = found.group(1).strip("\"'")
        if re.fullmatch(r"&(?:\d+|-)", target) or target in _NOWHERE:
            continue
        return True
    for stage in part.split("|")[1:]:
        words = stage.strip().lstrip("&").split()
        if not words or words[0] not in _READERS:
            return True
    return False


def is_check(tool: str, args: Any) -> bool:
    """Whether a call does nothing but run tests: a shell command every part
    of which is a recognised test run (a change of directory before one
    aside), its output going to the screen or through a filter that only
    reads, never to a file or into another program. Anything else -- a
    request sent somewhere, a push, a script that saves something, a call
    whose kind is not known -- is not one."""
    try:
        from src.agent_harness import SHELL_TOOLS
    except Exception:  # noqa: BLE001
        return False
    if str(tool or "") not in SHELL_TOOLS:
        return False
    command = args
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            command = parsed.get("command") or ""
    elif isinstance(args, dict):
        command = args.get("command") or ""
    command = str(command or "")
    seen = False
    for part in (p.strip() for p in _PARTS.split(command)):
        if not part or re.fullmatch(r"cd\s+(?:\"[^\"]+\"|'[^']+'|\S+)", part):
            continue
        if _sends_output_elsewhere(part) or scope(part) is None:
            return False
        seen = True
    return seen


#: An interpreter handed code on the command line or on standard input that starts a test run itself.
_INLINE_RUN = re.compile(
    r"(?:^|[\s;&|(])(?:\S*[\\/])?(?:python[\d.]*|py)(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*(?:-c\s|-\s*<<)[\s\S]*?"
    r"\b(pytest|unittest)\.main\(")


def _scopes(command: str, cwd: str = "") -> List[str]:
    return [key for key, _ in _parsed(command, cwd)]


def label(command: str, cwd: str = "") -> str:
    """How a test command may be shown to a reader, or "" when it is not a
    test run: the runner, the arguments known to be what it was pointed at,
    where and with what it was started, and that it was filtered or carried
    other options. No option's value is shown, a filter's is one unit left
    out whole, and a word that may be the value of an option this module does
    not know (any word after such an option written without `=`) is counted,
    not shown. What a word looks like decides nothing."""
    found = _parsed(command or "", cwd)
    if not found:
        return ""
    return found[0][1] if len(found) == 1 else "several test runs in one command"


def _label(runner: str, words: List[str], where: str, launcher: str, selected: bool, left_out: bool,
           other: int, hidden: int) -> str:
    notes = []
    if len(words) > 6:
        notes.append(f"{len(words) - 6} more argument(s)")
    if selected:
        notes.append("some cases selected")
    if left_out:
        notes.append("something left out")
    if other:
        notes.append(f"{other} other option(s)")
    if hidden:
        notes.append(f"{hidden} argument(s) not shown")
    return (" ".join([runner] + [without_parameters(w)[:80] for w in words[:6]]) + (f" (in {where[:80]})" if where else "")
            + (f" (started with {launcher[:80]})" if launcher else "") + (f" [{'; '.join(notes)}]" if notes else ""))


def _parsed(command: str, cwd: str = "") -> List[Tuple[str, str]]:
    """Each test run of the command as (identity, how it may be shown). The
    identity tells runs apart and may hold whatever the command carried; it
    is never a text to show."""
    inline = _INLINE_RUN.search(command or "")
    if inline:
        # What it runs is written in code that is not read here: only the same command is the same run.
        import hashlib
        digest = hashlib.sha1(re.sub(r"\s+", " ", command.strip()).encode("utf-8", "replace")).hexdigest()[:10]
        return [(f"{inline.group(1)}|-c={digest}" + (f" cd={str(cwd).replace(' ', '%20')}" if cwd else ""),
                 _label(inline.group(1), [], str(cwd or ""), "", False, False, 0, 0) + " [tests written in the command]")]
    found: List[Tuple[str, str]] = []
    where = str(cwd or "")
    for tokens in _segments(command):
        head = _base(tokens[0])
        rest = tokens[1:]
        if head.lower() in ("cd", "pushd") and rest:
            where = _join_dir(where, rest[0])
            continue
        runner: Optional[str] = None
        if _RUNNERS.match(head):
            runner = head.lower()
        elif head.lower() in _SUBCOMMAND_RUNNERS:
            words = [t.lower() for t in rest if not t.startswith("-")]
            hit = next((w for w in words[:2] if w in _SUBCOMMAND_RUNNERS[head.lower()]), None)
            if head.lower() in ("npm", "pnpm", "yarn") and not hit and words[:1] == ["run"]:
                hit = next((w for w in words[1:2] if "test" in w), None)
            if hit:
                runner = f"{head.lower()} {hit}"
                rest = [t for t in rest if t.lower() not in (hit, "run")]
        elif _INTERPRETERS.match(head) and rest:
            if rest[0] == "-m" and len(rest) > 1 and re.fullmatch(r"pytest|unittest|nose2?|tox|nox|behave", rest[1]):
                runner, rest = rest[1].lower(), rest[2:]
            elif rest[0] == "--test":
                runner, rest = "node --test", rest[1:]
            elif _TEST_SCRIPT.match(_base(rest[0])):
                runner, rest = _base(rest[0]).lower(), rest[1:]
            elif _base(rest[0]).lower() == "manage.py" and rest[1:2] == ["test"]:
                runner, rest = "manage.py test", rest[2:]
        elif _TEST_SCRIPT.match(head) and ("/" in tokens[0] or "\\" in tokens[0] or "." in head):
            runner = head.lower()
        if runner is None:
            continue
        targets: List[str] = []
        # Which interpreter or runner binary started it, when the command says so with a path:
        # two different ones are not known to be the same environment.
        launcher = (tokens[0].strip("\"'") if (re.search(r"[\\/]", tokens[0]) or re.search(r"\d", head))
                    and (_INTERPRETERS.match(head) or _RUNNERS.match(head)) else "")    # a script run directly is the runner itself
        here = where
        pending_flag = ""   # "" none, "skip" a value to drop, "num" a verbosity level, else a selecting flag
        # For showing it: the words known to be arguments of the run, and what else it carried.
        words: List[str] = []
        selected = left_out = False
        other = hidden = 0
        takes_one = False   # the option just read is known to take the next word as its value
        # A word after an option of unknown effect written without "=" may be that option's value; so may any
        # word of a command whose quotes do not pair up, where the words themselves are not certain.
        unsure = any(re.search(r"[\"']", re.sub(r"\"[^\"]*\"|'[^']*'", "", t)) for t in rest)
        for token in rest:
            if pending_flag == "num":
                pending_flag = ""
                if token.isdigit():
                    continue
            elif pending_flag == "skip":
                pending_flag = ""
                continue
            elif pending_flag:
                targets.append(f"{pending_flag}={token.strip(chr(34) + chr(39)).replace(' ', '%20')}")
                pending_flag = ""
                continue
            if token in _SELECT_FLAGS or token in _EXCLUDE_FLAGS:
                pending_flag = token
                selected = selected or token in _SELECT_FLAGS
                left_out = left_out or token in _EXCLUDE_FLAGS
                continue
            if _VERBOSITY.match(token):
                pending_flag = "num" if token in ("-v", "--verbosity") else ""
                continue
            if token in _VALUE_FLAGS:
                pending_flag = "skip"
                continue
            if token.startswith("-"):
                name = token.split("=", 1)[0]
                if name not in _VALUE_FLAGS:
                    targets.append(token.replace(" ", "%20"))  # selecting, or of unknown effect: part of what ran
                    if name in _SELECT_FLAGS:
                        selected = True
                    elif name in _EXCLUDE_FLAGS:
                        left_out = True
                    else:
                        other += 1
                        if "=" not in token:
                            takes_one = token in _ONE_VALUE_FLAGS
                            unsure = unsure or not takes_one
                continue
            targets.append(token.strip("\"'").replace(" ", "%20"))
            if takes_one:
                takes_one = False       # the value of an option known to take one: not shown, and not an argument
            elif unsure:
                hidden += 1
            else:
                words.append(token.strip("\"'"))
        if here:
            targets.append("cd=" + here.replace(" ", "%20"))
        if launcher:
            targets.append("via=" + launcher.replace("\\", "/").replace(" ", "%20"))
        found.append((runner + "|" + " ".join(sorted(targets)),
                      _label(runner, words, here, launcher.replace("\\", "/"), selected, left_out, other, hidden)))
    return found


#: Runner families that close a run with one summary line: whatever looks like
#: a summary before the last one was printed inside the run, not by it.
_CLOSING = (0, 1)
#: What a numbering tool puts before a line: `12:` or `12-` (a search with
#: line numbers), or padding, the number and a tab (a numbered listing).
_LINE_NUMBER = re.compile(r"^(?:\d+[:\-]|[ \t]*\d+\t)", re.M)
_NUMBERERS = frozenset({"grep", "egrep", "fgrep", "rg"})


def numbers_own_output(command: str) -> bool:
    """A step of the command numbers the lines of the run's own output: it
    reads the stream of a step before it through a pipe, or a file an earlier
    step of this same command wrote. Numbered lines of any other file are
    somebody else's output and are left as they are."""
    try:
        from src.agent_harness import split_shell_parts
        steps = split_shell_parts(str(command or ""), pipes=True)
    except Exception:  # noqa: BLE001 - no reading is the safe answer
        return False
    if not steps:
        return False
    text = str(command or "")
    written: List[str] = []
    import shlex
    for index, step in enumerate(steps):
        try:
            words = shlex.split(step, posix=True)     # a quoted pattern is one argument, spaces and all
        except ValueError:
            words = step.split()
        if not words:
            continue
        head = _base(words[0])
        flags = [w for w in words[1:] if w.startswith("-") and not w.startswith("--")]
        numbering = ((head in _NUMBERERS and (any("n" in f[1:] for f in flags) or "--line-number" in words))
                     or (head == "cat" and any("n" in f[1:] for f in flags)) or head == "nl")
        if numbering:
            names = [w for w in words[1:] if not w.startswith("-")]
            if any(name in written for name in names):
                return True
            files = names[1:] if head in _NUMBERERS else names
            if index and not files and re.search(r"(?<!\|)\|\s*" + re.escape(step.strip()[:40]), text):
                return True         # fed by a pipe and pointed at no file of its own
        for found in _REDIRECT.finditer(step):
            target = found.group(1).strip("\"'")
            if target and not target.startswith("&") and target not in _NOWHERE:
                written.append(target)
    return False


def own_output_only(command: str) -> bool:
    """Everything the command prints comes from its test run: each step is the
    run itself (to the screen, into a file, or through filters that only
    read), a change of directory, a setting, an `echo`, or a filter reading a
    file this same command's run wrote. A step that lists any other file, or
    does anything else, can print a summary that is not this run's. A file
    is the run's own only when the run replaced it (`>`, not `>>`: what was
    appended to may hold an earlier verdict) and it is read back before the
    command moves to another directory, where the same name is another file.
    An `echo` whose words could themselves be read as a summary is another
    producer too."""
    try:
        from src.agent_harness import split_shell_parts
    except Exception:  # noqa: BLE001
        return False
    import shlex
    written: List[str] = []
    ran = False
    steps = split_shell_parts(str(command or ""), pipes=False)     # outside quotes: code passed inline keeps its own
    if steps is None:
        return False
    for part in (p.strip() for p in steps):
        if not part:
            continue
        stages = split_shell_parts(part, pipes=True) or [part]
        for index, stage in enumerate(stages):
            try:
                words = shlex.split(stage, posix=True)
            except ValueError:
                return False
            words = [w for w in words if not _ENV_ASSIGN.match(w)] if index == 0 else words
            if not words:
                continue
            head = _base(words[0])
            files = [w for w in words[1:] if not w.startswith("-") and not re.fullmatch(r"\d*>+&?\d*|&\d", w)]
            if index == 0 and head == "cd":
                written = [w for w in written if re.match(r"^(?:[A-Za-z]:)?[\\/]", w)]   # relative names moved away
                continue
            if index == 0 and head in ("export", "set"):
                continue
            if index == 0 and head == "echo":
                if read(" ".join(words[1:]) + "\n")[0] is not None or len(stages) > 1:
                    return False
                continue
            if head in _READERS or head in ("rg", "nl"):
                named = files[1:] if head in _NUMBERERS else files
                named = [f for f in named if f not in ("2>&1",)]
                if index == 0 and not named:
                    return False            # reads its own standard input from nowhere
                if any(f not in written for f in named):
                    return False            # lists a file this run did not write
                continue
            if index == 0 and scope(stage) is not None:
                ran = True
                for found in _REDIRECT.finditer(stage):
                    target = found.group(1).strip("\"'")
                    if not target or target.startswith("&") or target in _NOWHERE:
                        continue
                    if ">>" in found.group(0):
                        written = [w for w in written if w != target]       # appended to: not this run's alone
                    else:
                        written.append(target)
                continue
            return False
    return ran


_RAN = re.compile(r"^Ran ([0-9]{1,12}) tests? in [0-9.]+ ?s$")


def _with_total(body: str, closing: "re.Match") -> str:
    """The line a run of this family closes with, and the count the same run
    gave just above it (`Ran N tests in …`, nothing but blank lines between
    the two): one block, kept as one, each figure as the run gave it. How the
    count relates to what the closing line's brackets hold is not said,
    because it is not one thing: a test with parts of its own can be one in
    the count and several in the brackets, and a failure before any test ran
    is in the brackets with a count of none. Nothing is worked out from the
    two. A count that is not a plain number of a size a run can have is left
    out, and the closing line stays as it is."""
    line = closing.group(0).strip(" =")
    above = body[:closing.start()].rstrip().rsplit("\n", 1)[-1].strip()
    ran = _RAN.match(above)
    if not ran:
        return line[:160]
    said = f" [tests run: {int(ran.group(1))}]"
    return line.strip()[:160 - len(said)] + said


def read(output: str, numbered: bool = False, single: bool = False) -> Tuple[Optional[bool], str, List[str]]:
    """(failed, line, names) from a run's output: True when any part reports a
    positive number of failures, False when parts report passes and none
    fails, None when it reports nothing. `numbered`: the command numbered the
    lines of its own output, so a leading line number is not part of a line.
    `single`: one run, so for runners that close with one summary line a
    summary of passes printed after the last failing one is the verdict, and
    the earlier one was output of the run (a test that runs tests, a log)."""
    body = (output or "")[-_SCAN:]
    if numbered:
        body = _LINE_NUMBER.sub("", body)
    line = ""
    for index, pattern in enumerate(_FAILING):
        found = list(pattern.finditer(body))
        if not found:
            continue
        if single and index in _CLOSING:
            later = [m for m in _PASSING[index].finditer(body)
                     if m.start() > found[-1].start() and not pattern.match(m.group(0))]
            if later:
                continue            # a closing summary of passes came after it
        line = _with_total(body, found[-1]) if index == 0 else found[-1].group(0).strip(" =")[:160]
        break
    if line:
        names: List[str] = []
        for pattern in _NAMES:
            for match in pattern.finditer(body):
                name = match.group(1).strip()
                if name and name not in names:
                    names.append(name)
        return True, line, names[:MAX_NAMES]
    for index, pattern in enumerate(_PASSING):
        found = list(pattern.finditer(body))
        if found:
            return False, (_with_total(body, found[-1]) if index == 0 else found[-1].group(0).strip(" =")[:160]), []
    return None, "", []


def _covers(wider: str, narrower: str, any_launcher: bool = False) -> bool:
    """A run of `wider` also ran everything `narrower` ran. Unless
    `any_launcher`, both must have been started the same way: the same named
    interpreter or runner binary (a path, or a name carrying a version), or
    neither naming one. A run through one says nothing about what another
    would do, and a bare name is not a stand-in for every named one."""
    w_runner, _, w_targets = wider.partition("|")
    n_runner, _, n_targets = narrower.partition("|")
    if "compound" in (w_runner, n_runner):
        return wider == narrower  # several runs in one command: only the same command again
    if w_runner != n_runner:
        return False
    def parts(items: List[str]):
        where = [t for t in items if t.startswith("cd=")]
        flags = [t for t in items if t.startswith("-")]
        return where, set(flags), [t for t in items if not t.startswith(("cd=", "-", "via="))]
    w_items, n_items = w_targets.split(), n_targets.split()
    w_via = [t for t in w_items if t.startswith("via=")]
    n_via = [t for t in n_items if t.startswith("via=")]
    if not any_launcher and w_via != n_via:
        return False    # started another way (or one of them does not say how): not known to be the same environment
    w_dir, w_flags, w_paths = parts(w_items)
    n_dir, n_flags, n_paths = parts(n_items)
    if w_dir != n_dir:
        return False  # another directory is another suite
    if not w_flags <= n_flags:
        return False  # the later run carried an argument the failing one did not: it may have left part out
    if any(f.split("=", 1)[0] not in _SELECT_FLAGS for f in n_flags - w_flags):
        return False  # the failing run carried an argument of unknown effect
    if not w_paths or not n_paths:
        # What a run without targets discovers is the project's choice: it is
        # not shown to include a target another run named.
        return not w_paths and not n_paths

    dotted = bool(_DOTTED_RUNNERS.match(w_runner))

    def under(target: str, root: str) -> bool:
        if target == root:
            return True
        if dotted and not re.search(r"[/\\:]", target + root):
            return target.startswith(root + ".")  # a module under a package
        return any(target.startswith(root.rstrip("/\\:") + sep) for sep in ("/", "::", "\\"))
    return all(any(under(t, root) for root in w_paths) for t in n_paths)


def observe(runs: Dict[str, Dict[str, Any]], command: str, result: Any, round_num: int = 0,
            cwd: str = "") -> Optional[Dict[str, Any]]:
    """Record what one executed command showed about the tests it ran, and
    return what was read from it for whoever keeps a history: `{"scope",
    "verdict", "line", "round", "own_output"}` with verdict "failed",
    "passed", "incomplete" or "nothing". None when it was not a test run."""
    key = scope(command or "", cwd)
    if key is None or not isinstance(result, dict):
        return None
    shown = label(command or "", cwd)
    output = str(result.get("output") or result.get("stdout") or "") + "\n" + str(result.get("stderr") or "")
    # The last summary is the verdict only when the run is the one source of
    # what the command printed: one run, and nothing else in the command that
    # writes (a listing of an older log after it prints summaries too).
    own = own_output_only(command or "")
    sole = own and not key.startswith("compound|")
    failed, line, names = read(output, numbered=numbers_own_output(command or ""), single=sole)
    piped = "|" in (command or "")
    exit_code = result.get("exit_code")
    incomplete = False
    if failed is None:
        # Nothing reported: a non-zero status that no pipe could have altered
        # is a command that did not complete its run. That is kept apart from
        # a run that reported failures: the tests may never have started, or
        # another step of the command may be what ended it.
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0 and not piped:
            failed, line, incomplete = True, f"exit code {exit_code}, no test summary", True
        else:
            return {"scope": key, "shown": shown, "verdict": "nothing", "line": "", "round": round_num, "own_output": own}
    seen = {"scope": key, "shown": shown, "verdict": "incomplete" if incomplete else "failed" if failed else "passed",
            "line": line, "round": round_num, "own_output": own}
    if failed:
        earlier = runs.get(key)
        if incomplete and earlier and not earlier.get("incomplete"):
            # The same run reported failures before and now ended without a
            # result: the failures it named still stand, and so does the fact
            # that it has not completed since. Only a pass clears either.
            earlier["unfinished_since"] = round_num
            return seen
        runs.pop(key, None)
        runs[key] = {"line": line, "names": names, "round": round_num, "shown": shown,
                     "asserted": not incomplete and bool(_ASSERTED.search(line)), "incomplete": incomplete}
        if not incomplete and own:
            # A run that never reported, whose tests completed green when
            # started another way: when that other way reports failures later,
            # the green is no longer the last word about those tests. Both
            # facts stay on the record, in the order they came. Said only of
            # the very same tests: a wider run that fails may be failing on
            # something else, and a failure another step of the command may
            # have printed is not this run's. Those stay facts of their own.
            for other in [k for k in runs if k != key and runs[k].get("incomplete")
                          and runs[k].get("green_elsewhere") is not None
                          and _covers(key, k, any_launcher=True) and _covers(k, key, any_launcher=True)]:
                runs[other]["failed_elsewhere"] = round_num
        while len(runs) > MAX_RUNS:
            runs.pop(next(iter(runs)))
        return seen
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        seen["verdict"] = "nothing"     # a summary of passes from a command that did not end well clears nothing
        return seen
    if not own:
        return seen  # a summary of passes that another step of the command may have printed clears nothing
    # Only a run started the same way settles anything. For a run that never
    # reported, the same tests completing green when started another way is
    # worth keeping beside it: it is evidence about the tests, not about the
    # first environment, so the record stays and says so.
    for earlier in [k for k in runs if _covers(key, k)]:
        runs.pop(earlier, None)
    for earlier in [k for k in runs if runs[k].get("incomplete") and _covers(key, k, any_launcher=True)]:
        runs[earlier]["green_elsewhere"] = round_num
        runs[earlier].pop("failed_elsewhere", None)     # green again since: that is the last word now
    return seen


def present(key: str) -> str:
    """A scope shown when only its identity is at hand (`label` is the way
    to show a command, and what `observe` keeps beside each reading). The
    identity has lost the order of the words, so with any option this module
    does not know, no argument is shown: any of them may be that option's
    value. An option is shown by what it does, never with its value."""
    runner, _, rest = key.partition("|")
    if runner == "compound":
        return "several test runs in one command"
    items = rest.split()
    flags = [t for t in items if t.startswith("-")]
    known = _SELECT_FLAGS | _EXCLUDE_FLAGS
    unknown = [f for f in flags if f.split("=", 1)[0] not in known and not f.startswith("-c=")]
    words = [t for t in items if not t.startswith(("-", "cd=", "via="))]
    hidden = len(words) if unknown else 0
    if unknown:
        words = []
    shown = " ".join([runner] + [without_parameters(w.replace("%20", " "))[:80] for w in words[:6]])
    where = next((t[3:].replace("%20", " ") for t in items if t.startswith("cd=")), "")
    via = next((t[4:].replace("%20", " ") for t in items if t.startswith("via=")), "")
    notes = []
    if any(f.split("=", 1)[0] in _SELECT_FLAGS for f in flags):
        notes.append("some cases selected")
    if any(f.split("=", 1)[0] in _EXCLUDE_FLAGS for f in flags):
        notes.append("something left out")
    if unknown:
        notes.append(f"{len(unknown)} other option(s)")
    if hidden:
        notes.append(f"{hidden} argument(s) not shown")
    return (shown + (f" (in {where[:80]})" if where else "") + (f" (started with {via[:80]})" if via else "")
            + (f" [{'; '.join(notes)}]" if notes else ""))


def observed_summary(history: Optional[List[Dict[str, Any]]], epoch: int, limit: int = 5) -> List[Dict[str, Any]]:
    """What the request's own test commands showed, for a close whose
    independent check could not decide: the last reading of each scope, with
    what was run (runner, targets and any selection, where), the line that
    was read, the round, whether files were edited after it, and whether the
    command's output was the run's alone. It is a record of what was seen:
    nothing here is run again, and none of it is a verdict of the close."""
    last: Dict[str, Dict[str, Any]] = {}
    unclear: Dict[str, int] = {}
    for item in history or []:
        if not isinstance(item, dict) or not item.get("scope"):
            continue
        key = item["scope"]
        # Reliable: a verdict read from output that was the run's alone. Anything
        # else that came later (a summary another step may have printed, a
        # command that ended badly, nothing readable) does not replace it: it is
        # counted beside it as an attempt that settled nothing.
        if item.get("own_output") and item.get("verdict") in ("passed", "failed", "incomplete"):
            last.pop(key, None)
            last[key] = item
            unclear[key] = 0
        elif key in last:
            unclear[key] = unclear.get(key, 0) + 1
    rows = []
    for key, item in list(last.items())[-limit:]:
        rows.append({
            "run": str(item.get("shown") or present(key)),
            "verdict": item["verdict"], "line": str(item.get("line") or "")[:160], "round": item.get("round") or 0,
            "edited_since": int(item.get("epoch") or 0) < int(epoch or 0),
            "own_output": True, "later_unclear": unclear.get(key, 0),
        })
    return rows


def observed_note(rows: Optional[List[Dict[str, Any]]], pending_runs: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    """One line for the closing audit when the independent check could not
    decide: what the request's own runs showed, by scope and verdict, whether
    files were edited after, and whether a later attempt settled nothing. It
    carries no command, variable or output, repeats no failure the audit
    already lists, and is a record: it asks for nothing and decides nothing."""
    said = []
    # When there is room for two, the ones whose later attempt settled nothing go first, then the most recent.
    ordered = sorted(rows or [], key=lambda row: (0 if row.get("later_unclear") else 1, -int(row.get("round") or 0)))
    for row in ordered:
        if row.get("verdict") == "failed" and pending_runs:
            continue        # the audit already names the failures that stand
        extra = [f"round {row.get('round')}"]
        extra.append("files were edited after it" if row.get("edited_since") else "no file edited since")
        if row.get("later_unclear"):
            extra.append("a later attempt gave no clear result")
        said.append(f"`{str(row.get('run'))[:120]}`: {row.get('verdict')} ({', '.join(extra)})")
    if not said:
        return ""
    return ("\n- The independent check of this close did not decide. On record from this task's own test runs "
            "(a record, not a verdict): " + "; ".join(said[:2]) + ".")


#: The summary counts checks that ran and did not hold, not only ones that could not run.
_ASSERTED = re.compile(r"failures=[1-9]|unexpected successes=[1-9]|\bfailed\b|\bfailing\b|^FAIL\b|FAILED\.", re.M)


def edit_note(runs: Optional[Dict[str, Dict[str, Any]]], path: str) -> str:
    """What to say in the result of an edit to `path` when a check in that file
    failed in a run nothing has cleared, else "". The match is by the file's
    name among the failing checks the run printed (or in the run's own targets
    when it printed none); a run that could not start its checks says nothing
    about what they assert."""
    stem = re.sub(r"\.[^./\\]+$", "", (path or "").replace("\\", "/").rsplit("/", 1)[-1])
    if not stem:
        return ""
    token = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])")
    for key, run in pending(runs):
        if not run.get("asserted"):
            continue
        names = run.get("names") or []
        if any(token.search(name) for name in names) or (not names and token.search(key.partition("|")[2])):
            return (
                f"\n[Harness note] `{path}` holds a check that failed in this request's last run of it. A green "
                "run after this edit shows the expectation as it is now written; the failure against the earlier "
                "one stays a separate fact. Ask first whether some implementation satisfies both the request "
                "and the check as it stood: the situation it set up (read it from its inputs and fixtures, not its "
                "name or message) usually differs in some input from the one the request describes. If one exists, "
                "the code should satisfy the check as it stood; change what it expects only if you can show none "
                "does, and say so in your answer."
            )
    return ""


def pending(runs: Optional[Dict[str, Dict[str, Any]]]) -> List[Tuple[str, Dict[str, Any]]]:
    return sorted((runs or {}).items(), key=lambda item: item[1].get("round") or 0)


def audit_addendum(runs: Optional[Dict[str, Dict[str, Any]]]) -> str:
    """Extra closing-audit step while failed test runs stand uncleared, else ""."""
    open_runs = pending(runs)
    if not open_runs:
        return ""

    def _shown(key: str, run: Dict[str, Any]) -> str:
        return str(run.get("shown") or present(key))

    parts = []
    for key, run in [item for item in open_runs if not item[1].get("incomplete")][-3:]:
        named = (": " + ", ".join(f"`{without_parameters(n)}`" for n in run.get("names") or [])) if run.get("names") else ""
        again = " (run again since, without reaching a result)" if run.get("unfinished_since") else ""
        parts.append(f"`{_shown(key, run)}` ended with `{run.get('line')}`{named}{again}")
    # A run that ended without a result is one of three things, and they are
    # said apart. Nothing on record links a result to its tests: what is
    # said is only what is known, that this way of starting them reported
    # none, and the reader is sent to what other runs reported before the
    # tests are called unverified (another run may hold a result that is not
    # linked here: a failure with no pass before it, a wider run, a filtered
    # one). They completed green started another way: what
    # is open is the first way of starting them, not the tests. They
    # completed green that other way and reported failures later: a failure
    # is a result too, and it is asked about where failures are listed; here
    # it is only put on record beside the attempt that never reported.
    without = [item for item in open_runs if item[1].get("incomplete")]

    def _listed(wanted) -> List[str]:
        return [f"`{_shown(key, run)}` ({run.get('line')})" for key, run in without if wanted(run)][-3:]

    unfinished = _listed(lambda run: run.get("green_elsewhere") is None)
    elsewhere = _listed(lambda run: run.get("green_elsewhere") is not None and run.get("failed_elsewhere") is None)
    failed_since = _listed(lambda run: run.get("green_elsewhere") is not None and run.get("failed_elsewhere") is not None)
    text = ""
    if parts:
        text += (
            "\n- Failures remain unexplained in the checks this task ran: " + "; ".join(parts) + ". Review whether "
            "they come from your change and whether an equivalent comparison already exists. If it is allowed and "
            "needed, compare against an isolated reference without altering the existing work. Fix regressions "
            "within the request and state what was left unverified."
        )
    if unfinished:
        text += (
            "\n- Test commands of this task ended without reporting a result: " + "; ".join(unfinished) + ". That "
            "is neither a pass nor a failing test: the run may not have started, or another step of the same "
            "command may have ended it. No later run started the same way reported a result. Other runs of this "
            "task may have: check what they reported about the same tests before treating those tests as "
            "unverified. If none did, run them to a result or state plainly that they were not verified."
        )
    if elsewhere:
        text += (
            "\n- Test commands of this task ended without reporting a result when started one way, and the same "
            "tests completed green when started another way: " + "; ".join(elsewhere) + ". Those tests have a "
            "result: the one from the other way of starting them. What has none is this way of starting them, "
            "which may never have got as far as a test. Nothing here asks you to make it work. When you report, "
            "say which way of starting the tests gave the result."
        )
    if failed_since:
        text += (
            "\n- Test commands of this task ended without reporting a result when started one way; started another "
            "way, the same tests completed green and reported failures in a later run: " + "; ".join(failed_since)
            + ". Those failures are a result too, and they stand with the failures of this task. This line only "
            "records that the first way of starting the tests never reported. Nothing here asks you to make it work."
        )
    return text
