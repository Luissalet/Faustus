"""Surface possible failures in a successful shell chain.

Why it exists. Live, 16-12-2026 (persistence task frozen-tests): a command chained a check
and a test run; the check raised AssertionError on stderr, the test run then
printed "4 passed", and the tool reported exit code 0 and success. The exit
code of a chain is the last command's, so the result now carries a note
naming the failure line when the output holds a traceback or a failed
assertion and the exit code is 0. Reading a file that merely contains an old
traceback (cat, grep, tail of a log) is not a failed step and gets no note.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

_FAILURE_RE = re.compile(
    r"^(?:Traceback \(most recent call last\):"
    r"|(?:[\w.]+\.)?(?:AssertionError|[A-Z]\w*Error|[A-Z]\w*Exception)\b(?::.*)?"
    r"|FAILED \S+.*"
    r"|.*: command not found"
    r"|Segmentation fault.*)$",
    re.MULTILINE,
)
_READ_ONLY_RE = re.compile(r"^\s*(?:cd\s+\S+\s*(?:&&|;)\s*)?(?:cat|grep|rg|egrep|zgrep|tail|head|less|more|sed\s+-n|awk|jq|wc|ls|find|git\s+(?:log|show|diff))\b")
_SHELL_TOOLS = frozenset({"bash", "shell", "sh", "run_command", "terminal"})


def _command(arguments: Any) -> str:
    if isinstance(arguments, dict):
        return str(arguments.get("command") or arguments.get("cmd") or "")
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except (TypeError, ValueError):
            return arguments
        if isinstance(parsed, dict):
            return str(parsed.get("command") or parsed.get("cmd") or "")
    return ""


def hint(tool_name: str, arguments: Any, result: Any) -> Optional[str]:
    if str(tool_name or "").lower() not in _SHELL_TOOLS or not isinstance(result, dict):
        return None
    try:
        if int(result.get("exit_code")) != 0 or result.get("error"):
            return None
    except (TypeError, ValueError):
        return None
    command = _command(arguments)
    if not command or _READ_ONLY_RE.match(command):
        return None
    output = str(result.get("output") or "") + "\n" + str(result.get("stderr") or "")
    if "&&" not in command and ";" not in command and "\n" not in command.strip() and "|" not in command:
        return None
    match = _FAILURE_RE.search(output)
    if not match:
        return None
    line = match.group(0).strip()
    # A traceback header is less useful than the error it ends with.
    if line.startswith("Traceback"):
        tail = _FAILURE_RE.search(output, match.end())
        if tail and not tail.group(0).startswith("Traceback"):
            line = tail.group(0).strip()
    return (
        f"\n[Harness note: the chain exited with 0 but its output includes `{line[:200]}`. "
        "Check whether this was expected or a failed step masked by a later command. "
        "Verify the relevant step independently if needed.]"
    )
