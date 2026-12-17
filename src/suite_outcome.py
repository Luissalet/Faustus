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
    re.compile(r"^(?:[\w ]+: )?=*\s*(?:\d+ \w+, )*[1-9]\d* (?:failed|errors?|exceptions?)\b[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M),
    re.compile(r"^Tests?:?\s+(?:[^\n]*?\s)?[1-9]\d* failed\b[^\n]*$", re.M),
    re.compile(r"^\s*[1-9]\d* failing\b[^\n]*$", re.M),
    re.compile(r"^FAIL\t\S+[^\n]*$", re.M),
    re.compile(r"^test result: FAILED\.[^\n]*$", re.M),
)
_PASSING = (
    re.compile(r"^OK(?: \([^)\n]*\))?\s*$", re.M),
    re.compile(r"^=*\s*[1-9]\d* passed\b[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M),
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


def _base(token: str) -> str:
    return re.sub(r"\.exe$", "", re.split(r"[\\/]", token.strip("\"'"))[-1], flags=re.I)


def _segments(command: str) -> List[List[str]]:
    """Token lists of the command's steps, without env assignments, output
    shaping after a pipe and redirections."""
    out: List[List[str]] = []
    for step in re.split(r"&&|\|\||;|\n", command or ""):
        first = step.split("|", 1)[0]
        first = _REDIRECT.sub(" ", " " + first + " ")
        tokens = re.findall(r"\"[^\"]*\"|'[^']*'|\S+", first)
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
    inline = _INLINE_RUN.search(command or "")
    if inline:
        # What it runs is written in code that is not read here: only the same command is the same run.
        import hashlib
        digest = hashlib.sha1(re.sub(r"\s+", " ", command.strip()).encode("utf-8", "replace")).hexdigest()[:10]
        return [f"{inline.group(1)}|-c={digest}" + (f" cd={str(cwd).replace(' ', '%20')}" if cwd else "")]
    found: List[str] = []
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
        here = where
        pending_flag = ""   # "" none, "skip" a value to drop, "num" a verbosity level, else a selecting flag
        for token in rest:
            if pending_flag == "num":
                pending_flag = ""
                if token.isdigit():
                    continue
            elif pending_flag == "skip":
                pending_flag = ""
                continue
            elif pending_flag:
                targets.append(f"{pending_flag}={token.strip(chr(34) + chr(39))}")
                pending_flag = ""
                continue
            if token in _SELECT_FLAGS:
                pending_flag = token
                continue
            if _VERBOSITY.match(token):
                pending_flag = "num" if token in ("-v", "--verbosity") else ""
                continue
            if token in _VALUE_FLAGS:
                pending_flag = "skip"
                continue
            if token.startswith("-"):
                if token.split("=", 1)[0] not in _VALUE_FLAGS:
                    targets.append(token)  # selecting, or of unknown effect: part of what ran
                continue
            targets.append(token.strip("\"'").replace(" ", "%20"))
        if here:
            targets.append("cd=" + here.replace(" ", "%20"))
        found.append(runner + "|" + " ".join(sorted(targets)))
    return found


def read(output: str) -> Tuple[Optional[bool], str, List[str]]:
    """(failed, line, names) from a run's output: True when any part reports a
    positive number of failures, False when parts report passes and none
    fails, None when it reports nothing."""
    body = (output or "")[-_SCAN:]
    line = ""
    for pattern in _FAILING:
        found = list(pattern.finditer(body))
        if found:
            line = found[-1].group(0).strip(" =")[:160]
            break
    if line:
        names: List[str] = []
        for pattern in _NAMES:
            for match in pattern.finditer(body):
                name = match.group(1).strip()
                if name and name not in names:
                    names.append(name)
        return True, line, names[:MAX_NAMES]
    for pattern in _PASSING:
        found = list(pattern.finditer(body))
        if found:
            return False, found[-1].group(0).strip(" =")[:160], []
    return None, "", []


def _covers(wider: str, narrower: str) -> bool:
    """A run of `wider` also ran everything `narrower` ran."""
    w_runner, _, w_targets = wider.partition("|")
    n_runner, _, n_targets = narrower.partition("|")
    if "compound" in (w_runner, n_runner):
        return wider == narrower  # several runs in one command: only the same command again
    if w_runner != n_runner:
        return False
    def parts(items: List[str]):
        where = [t for t in items if t.startswith("cd=")]
        flags = [t for t in items if t.startswith("-")]
        return where, set(flags), [t for t in items if not t.startswith(("cd=", "-"))]
    w_dir, w_flags, w_paths = parts(w_targets.split())
    n_dir, n_flags, n_paths = parts(n_targets.split())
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
            cwd: str = "") -> None:
    """Record what one executed command showed about the tests it ran."""
    key = scope(command or "", cwd)
    if key is None or not isinstance(result, dict):
        return
    output = str(result.get("output") or result.get("stdout") or "") + "\n" + str(result.get("stderr") or "")
    failed, line, names = read(output)
    piped = "|" in (command or "")
    exit_code = result.get("exit_code")
    if failed is None:
        # Nothing reported: a non-zero status that no pipe could have altered
        # is a run that did not complete; anything else says nothing.
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0 and not piped:
            failed, line = True, f"exit code {exit_code}, no test summary"
        else:
            return
    if failed:
        runs.pop(key, None)
        runs[key] = {"line": line, "names": names, "round": round_num, "asserted": bool(_ASSERTED.search(line))}
        while len(runs) > MAX_RUNS:
            runs.pop(next(iter(runs)))
        return
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
        return  # a summary of passes from a command that did not end well clears nothing
    for earlier in [k for k in runs if _covers(key, k)]:
        runs.pop(earlier, None)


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
    parts = []
    for key, run in open_runs[-3:]:
        named = (": " + ", ".join(f"`{n}`" for n in run.get("names") or [])) if run.get("names") else ""
        shown = " ".join(t for t in key.replace("|", " ").split() if not t.startswith("cd="))
        where = next((t[3:] for t in key.replace("|", " ").split() if t.startswith("cd=")), "")
        shown += f" (in {where})" if where else ""
        parts.append(f"`{shown}` ended with `{run.get('line')}`{named}")
    return (
        "\n- Failures remain unexplained in the checks this task ran: " + "; ".join(parts) + ". Review whether they "
        "come from your change and whether an equivalent comparison already exists. If it is allowed and needed, "
        "compare against an isolated reference without altering the existing work. Fix regressions within the "
        "request and state what was left unverified."
    )
