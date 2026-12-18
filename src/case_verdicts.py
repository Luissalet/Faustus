"""A test case a request's own run reported as passed, reported as failed by a later one.

Why it exists. A request runs tests more than once, pointed at different
things each time: a whole file, then one class, then the output through a
filter. A summary line says how a run went as a whole, and two runs that
selected different cases cannot be compared by their summaries. What can be
compared is what the runner said about one case, when it said it: the same
case named as passed in one run and as failed in a later one is a fact of
the request's own record, whatever else each run contained.

Evidence, not inference.
- Only a verdict the runner printed about that case counts: a line of a
  detailed run that names the case and says how it went. A green summary,
  of a file, a folder or a whole suite, is never read as a pass of any one
  case: the case may not have been collected, may have been added later, or
  may have been skipped. Summaries stay where they are (src/suite_outcome.py).
- The reading is of output that is the run's alone, of a command that ran
  tests once. A leading line number is taken off only when the command
  itself numbered that output.
- A case is its whole printed identity. Parameters tell two cases apart and
  are part of it; they are never shown (a short mark stands for them) and
  never kept: the record holds a digest of the identity, not its text.
- An error loading a file or setting a class up is not a verdict about a
  case, and a skip or an expected failure is neither a pass nor a failure.
- Two readings are compared only when the two commands started their run
  the same way, as written (the launcher, the runner with its path, how one
  was handed to the other) and from the same directory, and the note says
  what that was. Two scripts of the same name in different folders are two
  runners; a runner called directly, through an interpreter or through a
  wrapper are three ways. What the run was pointed at is not part of it,
  and neither is any value given to it through the environment. The note
  does not call the two the same environment: that is more than it knows.
- Whether files were edited between the two readings is said as the record
  has it. No edit on record is not a claim that nothing changed.

What it does with it. The command whose output showed the change gets one
note stating it. If the change still stands when the work is audited, the
audit states it again, and says so when later runs gave no verdict about
that case (its absence from a run decides nothing, and neither does a green
summary). A later run that names the case as passed, run the same way,
withdraws it. Nothing here asks for an edit, opens a round or judges a
change to the test itself (src/edited_checks.py, src/refitted_checks.py).
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List

from src import suite_outcome

#: Cases kept per request, readings kept per case, cases named in one note.
MAX_CASES = 2000
MAX_READINGS = 4
MAX_SHOWN = 3
_SCAN = 400_000
_SEP = "\x1f"


def _digest(text: str, length: int = 32) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:length]

_WORDS = {"PASSED": "passed", "FAILED": "failed", "ERROR": "failed", "ok": "passed", "FAIL": "failed"}
_CASE = r"(?P<id>[^\s:\[\]][^\s\[\]]*\.py(?:::[^\s:\[\]]+)+(?:\[[^\n]*?\])?)"
#: A detailed line of a run: the case, then how it went (the progress share may follow).
_PY_LINE = re.compile(r"^" + _CASE + r" (?P<word>PASSED|FAILED|ERROR)(?:\s+\[\s*\d+%\])?\s*$", re.M)
#: The same from a run split over workers, and the short summary: how it went, then the case.
_PY_WORD_FIRST = re.compile(
    r"^(?:\[gw\d+\]\s+\[\s*\d+%\]\s+)?(?P<word>PASSED|FAILED|ERROR) " + _CASE + r"(?: - [^\n]*)?\s*$", re.M)
_UT_HEAD = r"(?P<name>test\w*) \((?P<where>[A-Za-z_][\w.]*)\)"
#: `test_x (pkg.mod.Class) ... ok`, with the case's first line of description on a line between when it has one.
#: The line between is never another case's own line: that one is read by itself.
_UT_LINE = re.compile(
    r"^" + _UT_HEAD + r"(?:\n(?!\w+ \([A-Za-z_][\w.]*\))(?P<doc>[^\n]{1,300}))? \.\.\. (?P<word>ok|FAIL|ERROR)\s*$", re.M)
#: The heading of a failure's report: `FAIL: test_x (pkg.mod.Class)`.
_UT_REPORT = re.compile(r"^(?P<word>FAIL|ERROR): " + _UT_HEAD, re.M)


def cases(output: str, numbered: bool = False) -> Dict[str, str]:
    """{case: "passed" | "failed"} for every case the output names with a
    verdict of its own. A case named more than once in one run (its line and
    its report, its call and its teardown) has one verdict: failed if any
    line says so."""
    body = (output or "")[-_SCAN:]
    if numbered:
        body = suite_outcome._LINE_NUMBER.sub("", body)
    found: Dict[str, str] = {}

    def note(case: str, word: str) -> None:
        verdict = _WORDS[word]
        if found.get(case) != "failed":
            found[case] = verdict

    for pattern in (_PY_LINE, _PY_WORD_FIRST):
        for match in pattern.finditer(body):
            note(match.group("id"), match.group("word"))
    for match in _UT_LINE.finditer(body):
        if "_FailedTest" in match.group("where"):
            continue    # a file that could not be loaded
        note(f"{match.group('name')} ({match.group('where')})", match.group("word"))
    for match in _UT_REPORT.finditer(body):
        if "_FailedTest" in match.group("where"):
            continue
        note(f"{match.group('name')} ({match.group('where')})", match.group("word"))
    return found


def shown(case: str) -> str:
    """A case as it may be shown: its parameters, which may hold anything,
    replaced by the same short mark every other note uses for them."""
    return suite_outcome.without_parameters(case)[:200]


#: Words in front of a command that limit or time it and choose nothing about what runs it.
_PASSIVE = frozenset({"timeout", "time", "nice", "stdbuf", "command"})
_TOKEN = re.compile(r"(?:\"[^\"]*\"|'[^']*'|[^\s\"']+|[\"'])+")


def _started_as(command: str) -> str:
    """How the command started its one test run, as it was written: any
    wrapper that may choose what runs it (not one that only limits or times
    it), the interpreter or runner as named (with its path), and what
    makes it a test run (`-m` and the module, the script with its path, the
    subcommand). Nothing after that: not what it was pointed at, no option.
    Values set in front of the command are left out. "" when the command
    does not have exactly one such start."""
    so = suite_outcome
    forms: List[str] = []
    for step in re.split(r"&&|\|\||;|\n", command or ""):
        first = so._REDIRECT.sub(" ", " " + step.split("|", 1)[0] + " ")
        tokens = _TOKEN.findall(first)
        lead: List[str] = []
        while tokens and (so._ENV_ASSIGN.match(tokens[0]) or so._base(tokens[0]).lower() in so._WRAPPERS
                          or re.fullmatch(r"-{1,2}[\w-]+(?:=\S+)?|\d+[smh]?", tokens[0])):
            token = tokens.pop(0)
            name = so._base(token).lower()
            if not so._ENV_ASSIGN.match(token) and name in so._WRAPPERS and name not in _PASSIVE:
                lead.append(name)
        if not tokens:
            continue
        tokens = [t.strip("\"'").replace("\\", "/") for t in tokens]
        head, rest = so._base(tokens[0]), tokens[1:]
        form: List[str] = []
        if so._RUNNERS.match(head):
            form = [tokens[0]]
        elif head.lower() in so._SUBCOMMAND_RUNNERS:
            words = [t.lower() for t in rest if not t.startswith("-")]
            hit = next((w for w in words[:2] if w in so._SUBCOMMAND_RUNNERS[head.lower()]), None)
            if head.lower() in ("npm", "pnpm", "yarn") and not hit and words[:1] == ["run"]:
                hit = next((w for w in words[1:2] if "test" in w), None)
            if hit:
                form = [tokens[0], hit]
        elif so._INTERPRETERS.match(head) and rest:
            if rest[0] == "-m" and len(rest) > 1 and re.fullmatch(r"pytest|unittest|nose2?|tox|nox|behave", rest[1]):
                form = [tokens[0], "-m", rest[1]]
            elif rest[0] == "--test":
                form = [tokens[0], "--test"]
            elif so._TEST_SCRIPT.match(so._base(rest[0])):
                form = [tokens[0], rest[0]]
            elif so._base(rest[0]).lower() == "manage.py" and rest[1:2] == ["test"]:
                form = [tokens[0], rest[0], "test"]
        elif so._TEST_SCRIPT.match(head) and ("/" in tokens[0] or "." in head):
            form = [tokens[0]]
        if form:
            forms.append(" ".join(lead + form))
    return forms[0] if len(forms) == 1 else ""


def _described(ran: Dict[str, str]) -> str:
    """What the two commands had in common, said as that and no more."""
    where = f"in the directory `{ran['cd'][:80]}`" if ran["cd"] else "with no directory given"
    return f"both commands started it as `{ran['started'][:120]}`, {where}"


def observe(book: Dict[str, Any], command: str, result: Any, round_num: int = 0, epoch: int = 0,
            cwd: str = "") -> str:
    """Record what one executed command's output says about each case it
    names, and return the note for that command's result when a case an
    earlier reading had as passed is failed here; else ""."""
    if not isinstance(book, dict) or not isinstance(result, dict):
        return ""
    parsed = suite_outcome._parsed(command or "", cwd)
    if len(parsed) != 1 or not suite_outcome.own_output_only(command or ""):
        return ""    # not one test run, or output that is not the run's alone: nothing is read
    output = str(result.get("output") or result.get("stdout") or "") + "\n" + str(result.get("stderr") or "")
    found = cases(output, numbered=suite_outcome.numbers_own_output(command or ""))
    started = _started_as(command or "")
    if not started:
        return ""    # how the run was started cannot be told apart from another: nothing is compared
    ran = {"started": started,
           "cd": next((t[3:].replace("%20", " ") for t in parsed[0][0].partition("|")[2].split() if t.startswith("cd=")), "")}
    way = _digest(_SEP.join((ran["started"], ran["cd"])), 16)
    history: Dict[str, List[Dict[str, Any]]] = book.setdefault("history", {})
    turns: Dict[str, Dict[str, Any]] = book.setdefault("turns", {})
    ways: Dict[str, int] = book.setdefault("ways", {})
    if not found:
        # A run made that way that names no case (a summary alone, or nothing) withdraws nothing. It is
        # remembered only as a later run, so that a change still standing can say no verdict came after it.
        code = result.get("exit_code")
        if way in ways and isinstance(code, int) and not isinstance(code, bool):
            ways[way] = round_num
        return ""
    ways[way] = round_num
    new: List[Dict[str, Any]] = []
    for case, verdict in found.items():
        key = way + ":" + _digest(case)     # the identity is compared, never kept: it may hold anything
        readings = history.get(key) or []
        previous = readings[-1] if readings else None
        if verdict == "passed":
            turns.pop(key, None)        # named as passed again, run the same way: the change no longer stands
        elif key in turns:
            turns[key]["last_failed_round"] = round_num
        elif previous and previous["verdict"] == "passed":
            turn = {"case": shown(case), "ran": ran, "way": way, "passed_round": previous["round"],
                    "failed_round": round_num, "last_failed_round": round_num,
                    "edited": int(previous.get("epoch") or 0) != int(epoch or 0)}
            turns[key] = turn
            new.append(turn)
        history.pop(key, None)          # most recently read last
        history[key] = (readings + [{"verdict": verdict, "round": round_num, "epoch": int(epoch or 0)}])[-MAX_READINGS:]
    for key in [k for k in history if k not in turns][:max(0, len(history) - MAX_CASES)]:
        history.pop(key, None)
    kept = {key.split(":", 1)[0] for key in history} | {key.split(":", 1)[0] for key in turns}
    for gone in [w for w in ways if w not in kept]:
        ways.pop(gone, None)            # a way of running with no case left on record
    if not new:
        return ""
    return "\n[Harness note] On record from this task's own runs: " + _listed(new, book, here=True) + "."


def _edits(turn: Dict[str, Any]) -> str:
    return ("files were edited between the two" if turn.get("edited")
            else "no edit is on record between the two, which does not show that nothing changed")


def _listed(found: List[Dict[str, Any]], book: Dict[str, Any], here: bool = False) -> str:
    parts = []
    for turn in found[:MAX_SHOWN]:
        if here:
            said = (f"`{turn['case']}` was reported as passed in round {turn['passed_round']} and is reported as "
                    f"failed by this run (round {turn['failed_round']})")
        else:
            said = (f"`{turn['case']}` was reported as passed in round {turn['passed_round']} and as failed in round "
                    f"{turn['failed_round']}")
            if turn.get("last_failed_round", turn["failed_round"]) != turn["failed_round"]:
                said += f" (and again in round {turn['last_failed_round']})"
        said += f" ({_described(turn['ran'])}; {_edits(turn)}"
        if not here and int((book.get("ways") or {}).get(turn["way"]) or 0) > int(turn.get("last_failed_round") or 0):
            said += "; no verdict of its own since, in later runs made that way"
        parts.append(said + ")")
    more = len(found) - MAX_SHOWN
    return "; ".join(parts) + (f"; and {more} more case(s) in the same situation" if more > 0 else "")


def pending(book: Any) -> List[Dict[str, Any]]:
    turns = (book or {}).get("turns") if isinstance(book, dict) else None
    return sorted((turns or {}).values(), key=lambda turn: (turn.get("failed_round") or 0, turn.get("case") or ""))


def audit_addendum(book: Any) -> str:
    """The audit's line for the cases whose change still stands, or ""."""
    found = pending(book)
    if not found:
        return ""
    return ("\n- On record from this task's own runs: " + _listed(found, book) + ". Say in your answer what is known "
            "about each: what explains the change, or that it was not established.")
