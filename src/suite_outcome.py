"""What the run's own last test run reported, for the closing audit.

Why it exists. Measured 17-12-2026: a run changed a loader, ran the project's
suite, saw one existing test fail, called the failure expected because the
request changed nearby behaviour, and delivered. The test protected something
the request never asked to change, and a slightly different change kept both.
Nothing in the audit put the failing test in front of the run again.

The summary line of the common runners is read from tool results (unittest,
pytest, jest/vitest, mocha, go test, cargo test). Only the last result that
carries a summary counts: a failure fixed and re-run leaves nothing to say.
Nothing is executed here and no cause is presumed.
"""
from __future__ import annotations

import re
from typing import Iterable, List, NamedTuple, Optional

MAX_NAMES = 6
_SCAN = 60_000


class Outcome(NamedTuple):
    failed: bool
    line: str
    names: List[str]


# (failing summary, passing summary), one pair per runner family.
_SUMMARIES = (
    (re.compile(r"^FAILED \((?:failures|errors|unexpected successes)=\d+[^)\n]*\)", re.M),
     re.compile(r"^OK(?: \([^)\n]*\))?\s*$", re.M)),
    (re.compile(r"^=*\s*(?:\d+ \w+, )*\d+ (?:failed|errors?)\b[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M),
     re.compile(r"^=*\s*\d+ passed\b(?![^\n]*\b(?:failed|errors?)\b)[^\n]*\bin [\d.]+ ?s[^\n]*$", re.M)),
    (re.compile(r"^Tests?:?\s+(?:[^\n]*?\s)?\d+ failed\b[^\n]*$", re.M),
     re.compile(r"^Tests?:?\s+\d+ passed\b(?![^\n]*\bfailed\b)[^\n]*$", re.M)),
    (re.compile(r"^\s*\d+ failing\b[^\n]*$", re.M),
     re.compile(r"^\s*\d+ passing\b[^\n]*$", re.M)),
    (re.compile(r"^FAIL\t\S+[^\n]*$", re.M),
     re.compile(r"^ok  ?\t\S+[^\n]*$", re.M)),
    (re.compile(r"^test result: FAILED\.[^\n]*$", re.M),
     re.compile(r"^test result: ok\.[^\n]*$", re.M)),
)
_NAMES = (
    re.compile(r"^(?:FAIL|ERROR): (\S+(?: \([^)\n]+\))?)", re.M),
    re.compile(r"^(?:FAILED|ERROR) ([^\s(]\S*?)(?: - [^\n]*)?$", re.M),
    re.compile(r"^--- FAIL: (\S+)", re.M),
    re.compile(r"^test (\S+) \.\.\. FAILED$", re.M),
    re.compile(r"^\s*[✕×✗] ([^\n]{1,120})$", re.M),
)


def read(text: str) -> Optional[Outcome]:
    """The outcome a tool result reports, or None when it holds no test summary.
    With several summaries in one result, the last one stands."""
    body = (text or "")[-_SCAN:]
    if not body:
        return None
    best = None  # (position, failed, line)
    for failing, passing in _SUMMARIES:
        for failed, pattern in ((True, failing), (False, passing)):
            for match in pattern.finditer(body):
                if best is None or match.start() >= best[0]:
                    best = (match.start(), failed, match.group(0).strip(" ="))
    if best is None:
        return None
    names: List[str] = []
    if best[1]:
        for pattern in _NAMES:
            for match in pattern.finditer(body):
                name = match.group(1).strip()
                if name and name not in names:
                    names.append(name)
    return Outcome(best[1], best[2][:160], names[:MAX_NAMES])


def _tool_texts(messages: Iterable[dict]) -> Iterable[str]:
    for message in messages or ():
        if not isinstance(message, dict):
            continue
        source = str((message.get("metadata") or {}).get("source") or "")
        if message.get("role") == "tool" or "_tool_round" in message or source.startswith("tool result"):
            content = message.get("content")
            if isinstance(content, list):
                content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
            if isinstance(content, str):
                yield content


def last_outcome(messages: Iterable[dict]) -> Optional[Outcome]:
    """The outcome of the last tool result of this request that reports one."""
    history = list(messages or ())
    try:
        from src.turn_reasoning import current_turn_start
        history = history[current_turn_start(history):]
    except Exception:  # noqa: BLE001 - the whole history is a safe superset
        pass
    found = None
    for text in _tool_texts(history):
        outcome = read(text)
        if outcome is not None:
            found = outcome
    return found


def audit_addendum(outcome: Optional[Outcome]) -> str:
    """Extra closing-audit step when the last test run left failures, else ""."""
    if outcome is None or not outcome.failed:
        return ""
    named = (": " + ", ".join(f"`{n}`" for n in outcome.names)) if outcome.names else ""
    return (
        f"\n- The last test run in this task ended with failures (`{outcome.line}`{named}). A test that passed "
        "before your change and fails after it is a regression of that change, even when the request changes "
        "behaviour nearby. Run it on the unchanged tree to see which it is (for example `git stash`, run it, "
        "`git stash pop`). If it passed there, find what it protects and change the implementation so that the "
        "request and that test both hold. Rewrite a test only when the request itself contradicts what it asserts, "
        "and say so in the final answer."
    )
