"""Surface operation-specific clauses together when a tool identifies a category."""
from __future__ import annotations

import re


_BLOCK = re.compile(r"<(policy|policies|política)>((?:(?!<\1>)[\s\S])*?)</\1>", re.I)
_LABEL = re.compile(r'\*\*([^*\n]+)\*\*|`([^`\n]+)`|"([^"\n]+)"|'
                    r'\b(?:including|incluyendo|incluid[oa]s?)\s+([^,.;:\n]+),', re.I)
_MODAL = re.compile(r"\b(cannot|can['’]t|can not|may not|must not|not allowed|no pueden?|"
                    r"can|may|allowed|pueden?)\b", re.I)
_VALUE = re.compile(r'"[^"\n]+"\s*:\s*"([^"\n]+)"')
_OTHERWISE = re.compile(r"^(?:in other cases|otherwise|en los demás casos|en otro caso)\b", re.I)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold().replace("_", " ")))


def _contrasts(body: str):
    """Keep the original headings and conditions. Never infer a decision."""
    labels = {_words(next(part for part in m.groups() if part)) for m in _LABEL.finditer(body)}
    labels.discard("")
    if not labels:
        return {}
    # Match the most specific named category, not another label inside its name.
    names = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(labels, key=len, reverse=True))) + r")\b")
    clauses = {}
    heading = previous = ""
    for line in body.splitlines():
        line = line.strip().lstrip("- ").strip()
        if not line:
            continue
        title = line.strip("*").rstrip()
        if title.startswith("#") or title.endswith(":"):
            heading, previous = title.strip("#: ").strip(), ""
            continue
        # A permission qualified by the preceding exception needs both lines.
        excerpt = f"{previous} {line}" if previous and _OTHERWISE.match(line) else line
        previous = line
        modal = _MODAL.search(line)
        if not heading or not modal:
            continue
        allowed = modal[0].casefold() in {"can", "may", "allowed", "puede", "pueden"}
        for label in names.findall(_words(line)):
            clauses.setdefault(label, {}).setdefault((heading, allowed), []).append(excerpt)

    pairs = {}
    for label, rules in clauses.items():
        for (operation, allowed), lines in rules.items():
            if any(other != operation and sign != allowed for other, sign in rules):
                pairs.setdefault(label, []).extend(f"{operation}: {line}" for line in lines)
    return pairs


class PolicyScope:
    """One request's undisplayed clauses, derived only from its explicit policy."""

    def __init__(self, request: str):
        self._pending = {}
        if isinstance(request, str) and "<" in request:
            for block in _BLOCK.finditer(request):
                for label, lines in _contrasts(block[2]).items():
                    self._pending.setdefault(label, []).extend(lines)

    def note(self, result: dict) -> str:
        if not self._pending or not isinstance(result, dict):
            return ""
        if result.get("error") or result.get("exit_code") or result.get("blocked") or result.get("approval_required"):
            return ""
        text = result.get("stdout") or result.get("output") or result.get("content")
        if not isinstance(text, str):
            return ""
        lines = []
        for match in _VALUE.finditer(text):
            lines.extend(self._pending.pop(_words(match[1]), ()))
        if not lines:
            return ""
        return "[Declared policy by operation]\n" + "\n".join(dict.fromkeys(lines))
