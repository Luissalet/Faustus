"""Flag explicit library requirements without assuming the implementation or its defaults.

Why it exists. Live, 16-12-2026 (terminal task mteb-retrieve): the request said "You have
the mteb package at version 1.36.8 installed" and asked for an embedding
ranking. Twice the run imported the package only to print its version and
then ranked with the underlying model directly, which skips the query prompt
the library applies, and the fifth place came out different. Rules in the
prompt did not stop it. The closing audit now names a package the request
mentions when no tool call of the run used it beyond reading its version.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, List

# Restrict suggestions to direct instructions. A package inventory, a quoted
# example or a comparison alone is not evidence that the user requires it.
_NAMED_RE = re.compile(
    r"(?:^|[.!?]\s+)\s*(?:[-*]\s+)?(?:please\s+)?(?:use|you must use|usa|utiliza|debes usar)\s+"
    r"(?:(?:the|el|la)\s+)?(?:`?([a-z][a-z0-9_.-]{0,60})`?\s+(?:package|library|module)"
    r"|(?:package|library|module|paquete|biblioteca|módulo)\s+`?([a-z][a-z0-9_.-]{0,60})`?)"
    r"(?=[ \t]*(?:[.!?]|$|\b(?:to|for|para)\b))", re.I | re.M,
)
_STOP = frozenset({
    "python", "the", "a", "an", "this", "that", "same", "standard", "installed", "following", "provided",
    "given", "required", "correct", "right", "new", "existing", "main", "whole", "entire", "your", "my",
    # A description of a library is not its name.
    "internal", "external", "local", "own", "official", "default", "current", "native", "shared", "common",
    "interna", "interno", "externa", "externo", "propia", "propio", "oficial", "nativa", "nativo", "local",
    "nueva", "nuevo", "misma", "mismo", "siguiente", "indicada", "indicado", "adecuada", "adecuado",
    "compartida", "compartido", "habitual", "actual", "principal",
})


#: The request states that a package is at hand, without telling to use it.
_OFFERED_RE = re.compile(
    r"(?:(?:the|a|el|la|un|una)\s+)?`?([a-z][a-z0-9_.-]{1,60})`?\s+(?:package|library|module)\b(?:[^.!?\n]|\.(?=\d)){0,60}?"
    r"\b(?:installed|available|provided|at hand)\b"
    r"|(?:paquete|biblioteca|módulo)\s+`?([a-z][a-z0-9_.-]{1,60})`?[^.!?\n]{0,40}?\b(?:instalad[oa]|disponible)\b",
    re.I,
)


#: The request limits the means to something: what else is at hand is not the intended way.
_ONLY_RE = re.compile(r"\b(?:use only|only use|using only|nothing but|exclusively|usa solo|usa sólo|usa únicamente|"
                      r"solo con|únicamente con|exclusivamente)\b", re.I)


def _set_aside(text: str, name: str) -> bool:
    """The request refuses `name`, or limits the means in a sentence that does not name it."""
    n = re.escape(name)
    if re.search(rf"\b(?:do not|don't|never|without|avoid|no uses|no usar|sin|evita)\s+(?:us(?:e|ing|ar)\s+)?"
                 rf"(?:(?:the|el|la)\s+)?`?{n}`?(?![\w-])", text, re.I):
        return True
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
        if _ONLY_RE.search(sentence) and not re.search(rf"(?<![\w-]){n}(?![\w-])", sentence, re.I):
            return True
    return False


def offered_packages(request: str) -> List[str]:
    """Packages the request says are installed or available. Being told a
    resource is at hand is information about the intended means, not an order;
    a request that refuses it, or limits the means to something else, takes
    it off the table."""
    out: List[str] = []
    text = re.sub(r"```.*?(?:```|$)", "", request or "", flags=re.S)
    for match in _OFFERED_RE.finditer(text):
        name = (match.group(1) or match.group(2) or "").strip(".-")
        if name and name.lower() not in _STOP and name not in out and not _set_aside(text, name):
            out.append(name)
    return out


def named_packages(request: str) -> List[str]:
    out: List[str] = []
    for match in _NAMED_RE.finditer(re.sub(r"```.*?(?:```|$)", "", request or "", flags=re.S)):
        name = (match.group(1) or match.group(2) or "").strip(".-")
        if name and name.lower() not in _STOP and name not in out:
            out.append(name)
    return out


def _call_texts(messages: Iterable[dict]) -> List[str]:
    texts: List[str] = []
    for message in messages or ():
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            function = (call or {}).get("function") or call or {}
            if not isinstance(function, dict):
                continue
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False, default=str)
            try:
                parsed: Any = json.loads(arguments)
            except (TypeError, ValueError):
                parsed = arguments
            if isinstance(parsed, dict):
                texts.extend(parsed[k] for k in ("command", "cmd", "content", "code", "patch", "new_string")
                             if isinstance(parsed.get(k), str))
            else:
                texts.append(str(parsed))
    return texts


def _used(module: str, texts: List[str]) -> bool:
    mod = re.escape(module)
    imports = re.compile(rf"(?:^|[^\w.])(?:import\s+{mod}\b(?:\s+as\s+(\w+))?|from\s+{mod}(?:\.\w+)*\s+import\s+([\w\s,()*]+))")
    for text in texts:
        for match in imports.finditer(text):
            alias = match.group(1) or module
            imported = [n.strip(" ()") for n in (match.group(2) or "").split(",") if n.strip(" ()")]
            if imported and any(n not in ("__version__", "version") for n in imported):
                return True
            uses = re.findall(rf"\b{re.escape(alias)}\.(\w+)", text)
            if any(u not in ("__version__", "version", "__file__") for u in uses):
                return True
        # Command-line use: `python -m pkg ...` or the package's own CLI.
        if re.search(rf"(?:^|[;&|\n])\s*(?:python3?\s+-m\s+)?{mod}(?=\s|$)(?!\s+--version\b)", text):
            return True
    return False


def unused_named_packages(request: str, messages: Iterable[dict]) -> List[str]:
    names = named_packages(request)
    if not names:
        return []
    history = list(messages or ())
    for index in range(len(history) - 1, -1, -1):
        m = history[index]
        if isinstance(m, dict) and m.get("role") == "user" and not (m.get("_agent_injected") or m.get("_harness_note")):
            history = history[index + 1:]
            break
    texts = _call_texts(history)
    return [n for n in names if not _used(n.replace("-", "_").lower(), texts)]


def unused_offered_packages(request: str, messages: Iterable[dict]) -> List[str]:
    """Offered packages (not already required by name) that no visible call used."""
    required = set(named_packages(request))
    names = [n for n in offered_packages(request) if n not in required]
    if not names:
        return []
    history = list(messages or ())
    for index in range(len(history) - 1, -1, -1):
        m = history[index]
        if isinstance(m, dict) and m.get("role") == "user" and not (m.get("_agent_injected") or m.get("_harness_note")):
            history = history[index + 1:]
            break
    texts = _call_texts(history)
    return [n for n in names if not _used(n.replace("-", "_").lower(), texts)]


def offered_addendum(packages: List[str]) -> str:
    if not packages:
        return ""
    listed = ", ".join(f"`{p}`" for p in packages)
    return (
        f"\n- The request says {listed} is at hand and nothing visible used it. What a request says is available is "
        "usually part of the intended way. Check, on a sample, whether doing the task through it gives the same result "
        "as the route you took; if the two differ, find out why before choosing, and if it does not apply, say why."
    )


def audit_addendum(packages: List[str]) -> str:
    if not packages:
        return ""
    listed = ", ".join(f"`{p}`" for p in packages)
    return (
        f"\n- Check the requested use of {listed}. No clear usage was visible in the inspected tool arguments. "
        "Verify the required interface and settings against your implementation, including any indirect calls."
    )
