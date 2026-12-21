"""Changes to a text that exists: each one a stretch with what was there, what goes there and why, applied one by one.

A change remembers the words around it, so it can still be applied when the rest of the text has moved, and is refused
when its place is no longer there or there are two like it.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import gaps
from .gaps import Gap

CONTEXT = 48
WINDOW = 90_000


def marked(text: str, found: List[Gap]) -> str:
    """The text with each gap marked and numbered, to show it to the model. Very long texts keep what surrounds the gaps."""
    out, last = [], 0
    for n, gap in enumerate(found, 1):
        inside = text[gap.start:gap.end]
        out += [text[last:gap.start], f"⟦GAP {n}⟧", inside if inside.strip() else "", f"⟦/GAP {n}⟧", "\n" if not inside.strip() else ""]
        last = gap.end
    out.append(text[last:])
    whole = "".join(out)
    if len(whole) <= WINDOW:
        return whole
    room = max(2500, WINDOW // (2 * max(1, len(found))))
    spans: List[List[int]] = [[0, 3000]]
    for m in re.finditer(r"⟦GAP \d+⟧", whole):
        start, end = max(0, m.start() - room), min(len(whole), m.end() + room)
        if start <= spans[-1][1]:
            spans[-1][1] = max(end, spans[-1][1])
        else:
            spans.append([start, end])
    return "\n[…]\n".join(whole[a:b] for a, b in spans)


_CHANGE = re.compile(r"<change>(.*?)</change>", re.S | re.I)


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}>(.*?)</{name}>", block, re.S | re.I)
    return m.group(1) if m else ""


def _unique(text: str, needle: str) -> Optional[Tuple[int, int]]:
    needle = needle.strip("\n")
    if not needle.strip():
        return None
    for probe in (needle, needle.strip()):
        if text.count(probe) == 1:
            at = text.index(probe)
            return at, at + len(probe)
    loose = r"\s+".join(re.escape(w) for w in needle.split())
    hits = list(re.finditer(loose, text))
    return (hits[0].start(), hits[0].end()) if len(hits) == 1 else None


def _fill(base: str, gap: Gap, new: str) -> Tuple[int, int, str]:
    new = new.strip()
    if gap.kind == "empty_section":
        first = new.split("\n", 1)
        if re.match(r"^#{1,6}\s", first[0]) and first[0].lstrip("# ").strip().lower() == gap.text.strip().lower():
            new = first[1].strip() if len(first) > 1 else ""
        return gap.start, gap.end, f"\n\n{new}\n" + ("\n" if gap.end < len(base) else "")
    if gap.kind == "cut_ending":
        last = base[gap.start:gap.end]
        if new.startswith(last[: min(30, len(last))]):
            return gap.start, gap.end, new
        return gap.start, gap.end, last + (" " if not new[:1] in ",.;:" else "") + new
    return gap.start, gap.end, new


def parse(answer: str, base: str, found: List[Gap]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """`(changes, problems)` from the model's answer. A change whose place cannot be found is a problem, never a guess."""
    out: List[Dict[str, Any]] = []
    problems: List[str] = []
    for block in _CHANGE.findall(answer):
        where, new, why = _tag(block, "where").strip(), _tag(block, "text"), _tag(block, "why").strip()
        if not new.strip():
            problems.append(f"the change at «{where[:80]}» has no text")
            continue
        gap = re.match(r"gap\s*(\d+)", where, re.I)
        if gap:
            n = int(gap.group(1))
            if not 1 <= n <= len(found):
                problems.append(f"there is no gap {n}")
                continue
            start, end, after = _fill(base, found[n - 1], new)
        elif re.match(r"end\b", where, re.I):
            start = end = len(base)
            after = ("" if base.endswith("\n\n") else "\n" if base.endswith("\n") else "\n\n") + new.strip() + "\n"
        else:
            how, _, quote = where.partition(":")
            place = _unique(base, quote)
            if place is None or how.strip().lower() not in ("after", "before", "replace"):
                problems.append(f"the place «{(quote or where).strip()[:120]}» is not in the text exactly once")
                continue
            if how.strip().lower() == "replace":
                start, end, after = place[0], place[1], new.strip("\n")
            elif how.strip().lower() == "after":
                line_end = base.find("\n", place[1])
                start = end = len(base) if line_end < 0 else line_end
                after = "\n\n" + new.strip() if "\n" in new.strip() or not re.match(r"\s*(?:[-*+|]|\d+[.)])\s?", new) else "\n" + new.strip()
            else:
                start = end = base.rfind("\n", 0, place[0]) + 1
                after = new.strip() + "\n\n"
        if base[start:end] == after:
            continue
        out.append(make(base, start, end, after, why))
    out.sort(key=lambda e: (e["start"], e["end"]))
    kept: List[Dict[str, Any]] = []
    for change in out:
        if kept and change["start"] < kept[-1]["end"]:
            problems.append(f"two changes touch the same stretch, under «{change['where']}»")
            continue
        change["n"] = len(kept) + 1
        kept.append(change)
    return kept, problems


def make(base: str, start: int, end: int, after: str, why: str = "") -> Dict[str, Any]:
    heads = gaps.headings(base)
    where = ""
    for h_start, _h_end, _level, title in heads:
        if h_start > start:
            break
        where = title
    return {"n": 0, "start": start, "end": end, "before": base[start:end], "after": after, "where": where, "why": why[:300],
            "prefix": base[max(0, start - CONTEXT):start], "suffix": base[end:end + CONTEXT]}


def apply(base: str, changes: List[Dict[str, Any]]) -> str:
    for change in sorted(changes, key=lambda e: (-e["start"], -e["end"])):
        if base[change["start"]:change["end"]] != change["before"]:
            raise ValueError(f"the text is not the one change {change['n']} was made for")
        base = base[: change["start"]] + change["after"] + base[change["end"]:]
    return base


def untouched(base: str, result: str, changes: List[Dict[str, Any]]) -> bool:
    """Everything outside the changes is the same, character by character."""
    at_base = at_new = 0
    for change in sorted(changes, key=lambda e: (e["start"], e["end"])):
        same = base[at_base:change["start"]]
        if result[at_new:at_new + len(same)] != same:
            return False
        at_new += len(same)
        if result[at_new:at_new + len(change["after"])] != change["after"]:
            return False
        at_new += len(change["after"])
        at_base = change["end"]
    return result[at_new:] == base[at_base:]


def place(text: str, change: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    """Where a change goes in a text that may have moved since, or None."""
    before, prefix, suffix = change["before"], change["prefix"], change["suffix"]
    if text[change["start"]:change["end"]] == before and text[max(0, change["start"] - CONTEXT):change["start"]] == prefix:
        return change["start"], change["end"]
    for left, right in ((prefix, suffix), (prefix[-20:], suffix[:20]), (prefix, ""), ("", suffix)):
        if not before.strip() and len((left + right).strip()) < 12:
            continue
        probe = left + before + right
        if probe.strip() and text.count(probe) == 1:
            at = text.index(probe) + len(left)
            return at, at + len(before)
    if before.strip() and text.count(before) == 1:
        at = text.index(before)
        return at, at + len(before)
    return None


def merge(text: str, changes: List[Dict[str, Any]]) -> Tuple[str, List[int], List[int]]:
    """Put the changes in a text that may have moved. `(new text, placed, not placed)` by number."""
    placed: List[Tuple[int, int, Dict[str, Any]]] = []
    lost: List[int] = []
    for change in changes:
        spot = place(text, change)
        if spot is None or any(spot[0] < e and s < spot[1] for s, e, _ in placed):
            lost.append(change["n"])
        else:
            placed.append((*spot, change))
    for start, end, change in sorted(placed, key=lambda p: (-p[0], -p[1])):
        text = text[:start] + change["after"] + text[end:]
    return text, sorted(c["n"] for _, _, c in placed), lost


def _woven(base: str, changes: List[Dict[str, Any]], dress: Callable[[Dict[str, Any]], str]) -> str:
    out, last = [], 0
    for change in sorted(changes, key=lambda e: (e["start"], e["end"])):
        out += [base[last:change["start"]], dress(change)]
        last = change["end"]
    return "".join([*out, base[last:]])


def shown(base: str, changes: List[Dict[str, Any]]) -> str:
    """The new text with each changed stretch between marks, for the rereading."""
    return _woven(base, changes, lambda c: f"⟦NEW {c['n']}⟧{c['after']}⟦/NEW {c['n']}⟧")


#: Private characters that say where the new text starts and ends until the page is written.
NEW, END = "\ue000", "\ue001"
_LINE = re.compile(r"^([ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?|#{1,6}[ \t]+|>[ \t]*)?)(?=[^\s|`~])", re.M)


def dressed(base: str, changes: List[Dict[str, Any]]) -> str:
    """The new Markdown with the start of every new line marked, so that the page can show what was written."""
    def dress(change: Dict[str, Any]) -> str:
        parts = re.split(r"(^(?:```|~~~).*?^(?:```|~~~)[ \t]*$)", change["after"], flags=re.M | re.S)
        text = "".join(p if i % 2 else _LINE.sub(rf"\1{NEW}", p) for i, p in enumerate(parts))
        body = text.rstrip()
        return body + (END if NEW in body else "") + text[len(body):]
    return _woven(base, changes, dress)
