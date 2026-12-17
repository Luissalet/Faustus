"""Say that a missing module is a fact about the interpreter, not about the code.

Why it exists. Measured 17-12-2026 over a dozen runs of two tasks: the run
executed the project's code with the first interpreter on the path, got
"No module named ...", and split in two. Some looked for the environment
the project was meant to run in, found it in three or four rounds and went
on to test real behaviour. The others wrote "tests could not be run because
a dependency is not installed", compiled the file and delivered unverified
work; one installed packages into the wrong interpreter. The error says the
interpreter lacks a module. It does not say the code cannot be run here.

The note goes in the result of a shell command whose output shows a module
or package that could not be loaded, the first time in a turn (the caller
checks it has not already been given). Reading a log that contains such a
line is not a failed attempt and gets no note.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from src.chain_failure_hint import _READ_ONLY_RE, _SHELL_TOOLS, _command

MARK = "[Harness note: missing module]"
_MISSING = re.compile(
    r"^(?:ModuleNotFoundError: No module named \S+"
    r"|ImportError: No module named \S+"
    r"|Error: Cannot find module \S+"
    r"|.*cannot load such file -- \S+.*"
    r"|.*\bpackage \S+ is not in (?:GOROOT|std).*"
    r"|.*: No module named \S+)$",
    re.MULTILINE,
)


def hint(tool_name: str, arguments: Any, result: Any) -> Optional[str]:
    if str(tool_name or "").lower() not in _SHELL_TOOLS or not isinstance(result, dict):
        return None
    command = _command(arguments)
    if not command or _READ_ONLY_RE.match(command):
        return None
    output = str(result.get("output") or "") + "\n" + str(result.get("stderr") or "")
    if not _MISSING.search(output[-20000:]):
        return None
    return (
        f"\n{MARK} The interpreter that ran this lacks a module the code needs. That is a fact about this "
        "interpreter, not yet about the code or the machine: before concluding that it cannot be run, or installing "
        "anything, look for the environment the project is meant to run in (other interpreters on this machine, a "
        "virtual or managed environment, the project's own runner or its setup notes) and run it there. If none "
        "exists, say which you looked for."
    )
