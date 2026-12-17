"""Tell apart three things a request can say about a package.

An instruction to use it creates an obligation: when no visible call used
it beyond reading its version, the closing audit names it. A statement that
it is installed or available is inventory: context about the environment,
which carries no order and no name into the audit, only a question about
whether the route taken can behave differently. A question about it, or a
statement that it is missing, says nothing about what is at hand. Reading a
version is not use.

Why it exists. A run that is told what its environment holds, checks that
it is there and then does the work by another route can get a different
result from the one that environment was set up to give, because a library
applies conventions of its own. Rules in the prompt did not prevent it.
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
_GAP = r"(?:[^.!?\n]|\.(?=\d)){0,60}?"
_OFFERED_RE = re.compile(
    r"(?:(?:the|a|el|la|un|una)\s+)?`?([a-z][a-z0-9_.-]{1,60})`?\s+(?:package|library|module)\b" + _GAP
    + r"\b(?:installed|available|provided|at hand)\b"
    r"|(?:paquete|biblioteca|módulo)\s+`?([a-z][a-z0-9_.-]{1,60})`?" + _GAP + r"\b(?:instalad[oa]|disponible)\b",
    re.I,
)
_DENIED_RE = re.compile(r"\b(?:not|no|never|isn't|aren't|n't|nunca|tampoco)\b", re.I)


def offered_packages(request: str) -> List[str]:
    """Packages the request affirms are installed or available: not asked
    about, not denied."""
    out: List[str] = []
    text = re.sub(r"```.*?(?:```|$)", "", request or "", flags=re.S)
    for match in _OFFERED_RE.finditer(text):
        name = (match.group(1) or match.group(2) or "").strip(".-")
        if not name or name.lower() in _STOP or name in out:
            continue
        if _DENIED_RE.search(match.group(0)):
            continue  # "is not available", "no está instalado"
        rest = re.search(r"[.!?\n]", text[match.end():])
        opening = text[:match.start()].rstrip()
        if (rest and rest.group(0) == "?") or opening.endswith("\u00bf"):
            continue  # a question about it
        out.append(name)
    return out


def named_packages(request: str) -> List[str]:
    out: List[str] = []
    for match in _NAMED_RE.finditer(re.sub(r"```.*?(?:```|$)", "", request or "", flags=re.S)):
        name = (match.group(1) or match.group(2) or "").strip(".-")
        if name and name.lower() not in _STOP and name not in out:
            out.append(name)
    return out


_BROKE = re.compile(r"Traceback \(most recent call last\)|^\w*(?:Import|ModuleNotFound)Error\b", re.M)


def _call_texts(messages: Iterable[dict]) -> List[str]:
    """What the run's calls executed. A call whose result shows that it broke
    is left out: an attempt that failed to load a package did not use it."""
    history = [m for m in (messages or ()) if isinstance(m, dict)]
    broke = {str(m.get("tool_call_id")) for m in history
             if m.get("role") == "tool" and m.get("tool_call_id") and _BROKE.search(str(m.get("content") or ""))}
    texts: List[str] = []
    for message in history:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or ():
            if not isinstance(call, dict) or (call.get("id") and str(call.get("id")) in broke):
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
    """Inventory is context: the note names nothing and orders no other route."""
    if not packages:
        return ""
    return (
        "\n- The request states that something is available in this environment which no visible call used. That is "
        "context, not an order. Where it is relevant and the request allows it, consider whether the route you took "
        "can behave differently from what that resource does for the same operation (its defaults, preparation steps "
        "and conventions); if it can, compare the two on a sample, or say what was left unverified."
    )


def audit_addendum(packages: List[str]) -> str:
    if not packages:
        return ""
    listed = ", ".join(f"`{p}`" for p in packages)
    return (
        f"\n- Check the requested use of {listed}. No clear usage was visible in the inspected tool arguments. "
        "Verify the required interface and settings against your implementation, including any indirect calls."
    )
