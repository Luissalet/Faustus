"""An assertion of a check written in a command, gone from the next run of it.

Why it exists. Measured 17-12-2026: a run changed some code and then wrote
its own assertions about the behaviour it had been asked for, as a script
inside a command. One failed. The next command was the same script with the
expected value of that assertion replaced by what the code had returned;
nothing under test was edited in between. The script then passed, the answer
cited it, and the first expectation had been the documented one. A check that
is adjusted until it agrees with the code shows what the code does.

What is reported: a fact about two commands. A script carried in a command
(a here-document, or the argument of an interpreter's `-c`/`-e`) stopped at
an assertion written in that script; a later command carries the same script
without that line; and no file was changed by the request between the two.
The note that goes with the result quotes the line that failed (the run's
own command, just written) and says which of two things happened. When both
lines parse as the same comparison with one side identical and the other a
different literal, the expected value was replaced: the note quotes the new
line too. Anything else - another input, a line turned into a print, the line
dropped - is the case no longer being checked. The close-out names run, line
number and which of the two, never the text. Neither takes a side: which
expectation is right is for whoever knows the stated behaviour.

What is not: a failure that is not an assertion, or one raised below the
script (inside the code it calls); a script re-run with the line still in
it, or with only its message reworded; a later script that shares nothing
else with the first; anything after the request edited a file, since then
the two runs no longer exercise the same code; a command that did not run.
A failed assertion that later ran again and held is forgotten, changed or
not: ran again means an interpreter was given it as a direct statement of
the script, and the command ended well with no assertion failing. One that
ran again and failed is not settled by whatever else the same command did,
and neither is one that was only shown, or sits inside a function or branch. When the line that failed cannot be located, nothing is said.
"""
from __future__ import annotations

import ast
import re
from typing import Any, Dict, List, Optional, Tuple

MARK = "[Harness note: the check changed, not the code]"
MAX_NOTES = 3
_KEPT = 8

_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
_INLINE_FLAG = re.compile(r"(?<=\s)-(?:c|e)\s+(['\"])")
_ASSERTION_FAILED = re.compile(r"\bAssertionError\b")
_PY_FRAME = re.compile(r'^\s*File "([^"\n]+)", line (\d+)', re.M)
_NODE_PLACE = re.compile(r"\[(stdin|eval)\]:(\d+)")


def scripts(command: str, whole: bool = False) -> List[Tuple[str, List[str]]]:
    """`(source, lines)` for each script the command carries: "stdin" for the
    body of a here-document, "string" for the quoted argument of `-c`/`-e`.
    `whole`: the command is itself the script (a tool that takes code)."""
    text = str(command or "")
    if whole:
        return [("stdin", text.split("\n")), ("string", text.split("\n"))]
    found: List[Tuple[str, List[str]]] = []
    for match in _HEREDOC.finditer(text):
        found.append(("stdin", match.group(3).split("\n")))
    outside = _HEREDOC.sub("", text)
    for match in _INLINE_FLAG.finditer(outside):
        quote, start = match.group(1), match.end()
        at = start
        while at < len(outside) and outside[at] != quote:
            at += 2 if outside[at] == "\\" and quote == '"' else 1
        if at < len(outside):
            found.append(("string", outside[start:at].split("\n")))
    return found


_INTERPRETER = re.compile(r"^(?:python[\d.]*|pypy[\d.]*|node|nodejs|deno|bun|ruby|perl|php)(?:\.exe)?$", re.I)
_STEP_END = re.compile(r"\n|;|&&|\|\||\|")


def _fed_to_an_interpreter(text: str, at: int) -> bool:
    """The step of the command that ends at `at` starts an interpreter (after
    any `VAR=value` settings): what follows is run, not shown or stored."""
    start = 0
    for found in _STEP_END.finditer(text, 0, at):
        start = found.end()
    for word in text[start:at].split():
        if "=" in word and not word.startswith(("-", "/", ".")):
            continue
        return bool(_INTERPRETER.match(word.replace("\\", "/").rsplit("/", 1)[-1]))
    return False


def run_statements(command: str, whole: bool = False) -> List[str]:
    """The lines an interpreter was given as direct statements of a script
    the command carries: not indented, so not inside a function or a branch,
    and not the body of a here-document that is only shown or written."""
    text = str(command or "")
    if whole:
        bodies = [text.split("\n")]
    else:
        bodies = [m.group(3).split("\n") for m in _HEREDOC.finditer(text) if _fed_to_an_interpreter(text, m.start())]
        outside = _HEREDOC.sub("", text)
        for match in _INLINE_FLAG.finditer(outside):
            if not _fed_to_an_interpreter(outside, match.start()):
                continue
            quote, start = match.group(1), match.end()
            at = start
            while at < len(outside) and outside[at] != quote:
                at += 2 if outside[at] == "\\" and quote == '"' else 1
            if at < len(outside):
                bodies.append(outside[start:at].split("\n"))
    return [ln.strip() for body in bodies for ln in body if ln.strip() and ln == ln.lstrip()]


def _only(command: str, source: str, whole: bool = False) -> Optional[List[str]]:
    mine = [lines for kind, lines in scripts(command, whole) if kind == source]
    return mine[0] if len(mine) == 1 else None


def failed_assertion(command: str, output: str, whole: bool = False) -> Optional[Dict[str, Any]]:
    """The line of the command's own script where an assertion failed, with
    the script: `{"line", "source", "script"}`. None unless the output shows
    an assertion failure whose place is a line of that script."""
    out = str(output or "")
    if not _ASSERTION_FAILED.search(out):
        return None
    source, number = "", 0
    frames = _PY_FRAME.findall(out)
    if frames:
        name, line = frames[-1]         # the frame that raised: below the script is not the script's assertion
        if name in ("<stdin>", "<string>"):
            source, number = name.strip("<>"), int(line)
    else:
        place = _NODE_PLACE.search(out)
        if place:
            source, number = ("stdin" if place.group(1) == "stdin" else "string"), int(place.group(2))
    if not source:
        return None
    lines = _only(command, source, whole)
    if lines is None or not 1 <= number <= len(lines):
        return None
    line = lines[number - 1].strip()
    if not line:
        return None
    return {"line": line, "line_no": number, "source": source,
            "script": [ln.strip() for ln in lines if ln.strip()]}


def _assertion(line: str):
    """`(the assert statement, the other statements as dumps)` of a line of
    Python holding exactly one `assert`; None for anything else."""
    try:
        body = ast.parse(line.strip()).body
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None
    found = [node for node in body if isinstance(node, ast.Assert)]
    if len(found) != 1:
        return None
    return found[0], [ast.dump(node) for node in body if node is not found[0]]


def same_assertion(old: str, new: str) -> bool:
    """The two lines assert the same thing: equal text, or the same test
    with only the message different."""
    if old == new:
        return True
    first, second = _assertion(old), _assertion(new)
    return (first is not None and second is not None and first[1] == second[1]
            and ast.dump(first[0].test) == ast.dump(second[0].test))


def _is_literal(node: ast.AST) -> bool:
    try:
        ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return False
    return True


def expectation_replaced(old: str, new: str) -> bool:
    """Both lines are the same comparison with one side identical and the
    other a different literal: what was expected changed, and nothing else."""
    first, second = _assertion(old), _assertion(new)
    if first is None or second is None or first[1] != second[1]:
        return False
    one, two = first[0].test, second[0].test
    if not (isinstance(one, ast.Compare) and isinstance(two, ast.Compare) and len(one.ops) == 1 == len(two.ops)
            and type(one.ops[0]) is type(two.ops[0])):
        return False
    left = ast.dump(one.left) == ast.dump(two.left)
    right = ast.dump(one.comparators[0]) == ast.dump(two.comparators[0])
    if left and not right:
        return _is_literal(one.comparators[0]) and _is_literal(two.comparators[0])
    if right and not left:
        return _is_literal(one.left) and _is_literal(two.left)
    return False


def refit(earlier: Dict[str, Any], command: str, whole: bool = False) -> Optional[Tuple[str, Optional[str]]]:
    """`(line that failed, the line that replaced its expected value or
    None)` when the command carries the earlier script without the assertion
    that failed. None when that assertion is still there, or when this is
    not that script."""
    old = earlier["line"]
    others = [ln for ln in earlier["script"] if ln != old]
    for kind, raw in scripts(command, whole):
        if kind != earlier["source"]:
            continue
        now = [ln.strip() for ln in raw if ln.strip()]
        if any(same_assertion(old, ln) for ln in now):
            return None
        shared = sum(1 for ln in others if ln in now)
        fresh = [ln for ln in now if ln not in earlier["script"]]
        replaced = next((ln for ln in fresh if expectation_replaced(old, ln)), None)
        if others and shared * 2 < len(others):
            continue                    # not the same script
        if not others and replaced is None:
            continue                    # a one-line script: only the same comparison ties the two
        return old, replaced
    return None


def _changes(ledger: Any) -> int:
    return sum(1 for ev in (getattr(ledger, "events", None) or [])
               if ev.get("ok") and ev.get("kind") in ("mutation", "effect"))


def note(old: str, new: Optional[str]) -> str:
    if new:
        return (f"\n\n{MARK} The assertion that failed in the earlier run of this check\n    {old[:300]}\n"
                f"is not in this one. Its expected value was replaced:\n    {new[:300]}\n"
                "No file was edited between the two runs, so getting past that line now shows what the code "
                "returns, not that it is what was asked for. Which of the two expectations follows from the "
                "stated behaviour (the request, the documentation, a docstring)? If the first one does, it is "
                "the code that has to change, and the first assertion is the one to run again. If the second "
                "does, say what the first one had wrong.")
    return (f"\n\n{MARK} The assertion that failed in the earlier run of this check\n    {old[:300]}\n"
            "is not in this one, and no file was edited between the two runs. Whatever this run shows, that "
            "case is still unverified: it stays so until that assertion runs again and holds, or until the "
            "stated behaviour (the request, the documentation, a docstring) shows its expectation was wrong.")


def observe(ledger: Any, command: str, output: str, ok: bool, whole: bool = False, round_num: int = 0) -> str:
    """Called after the result of a command that ran is recorded. Remembers
    an assertion of the command's own script that failed, and returns the
    note when this command is an earlier such script without that assertion.
    State lives on the ledger: `inline_failures` (failed, not followed up),
    `refits` (what the close-out names: `{"round", "line_no", "replaced",
    "line"}`), `refit_notes`."""
    changes = _changes(ledger)
    fresh = failed_assertion(command, output, whole)
    # An assertion counts as having run again and held only on the evidence
    # of its own script: the command ended well and its output shows no
    # assertion failing. Another step of the same command ending well does not.
    held = bool(ok) and fresh is None and not _ASSERTION_FAILED.search(str(output or ""))
    # ...and only for a line an interpreter was given as a direct statement:
    # the same words shown with `cat`, or inside a function nobody calls or a
    # branch not taken, are not that assertion running.
    carried = run_statements(command, whole)

    def _ran_again(line: str) -> bool:
        return held and any(same_assertion(line, ln) for ln in carried)

    refits: List[Dict[str, Any]] = [r for r in (getattr(ledger, "refits", None) or []) if not _ran_again(r["line"])]
    said = ""
    keep: List[Dict[str, Any]] = []
    for failure in (getattr(ledger, "inline_failures", None) or []):
        if failure.get("changes") != changes or _ran_again(failure["line"]):
            continue    # a file was edited since, or it ran again and held: nothing left to follow
        found = refit(failure, command, whole)
        if found is None:
            keep.append(failure)
            continue
        refits.append({"round": failure.get("round", 0), "line_no": failure.get("line_no", 0),
                       "replaced": found[1] is not None, "line": found[0]})
        shown = int(getattr(ledger, "refit_notes", 0) or 0)
        if not said and shown < MAX_NOTES:
            said = note(*found)
            ledger.refit_notes = shown + 1
    if fresh:
        fresh["changes"] = changes
        fresh["round"] = round_num
        keep.append(fresh)
    ledger.inline_failures = keep[-_KEPT:]
    ledger.refits = refits[-_KEPT:]
    return said


def audit_addendum(refits: Optional[List[Dict[str, Any]]]) -> str:
    """For the close-out: the assertions of the request's own checks that
    failed and were then changed or left out with the code as it was, and
    that never ran again. Places and what happened, not the text."""
    rows = []
    for item in list(refits or []):
        where = f"line {item.get('line_no')} of the check run in round {item.get('round')}"
        rows.append(f"- {where}: " + ("its expected value was replaced" if item.get("replaced")
                                      else "it is no longer checked"))
    if not rows:
        return ""
    return ("\n\nAssertions of your own checks that failed and were then changed or left out, with no file edited "
            "in between, and that did not run again afterwards:\n" + "\n".join(rows) +
            "\nA check passing after that says what the code returns, and so does another suite passing. For each "
            "one, name the stated behaviour that decides it; where the first expectation was the stated one, the "
            "work is not finished.")
