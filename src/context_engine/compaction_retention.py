"""How much of the work survives a compaction: instructions, citations and tool exchanges, before and after.

Each compaction (the deterministic fold in ``compact_with_integrity`` and the model or extractive summary in
``maybe_compact``) measures what it kept with :func:`measure` and stores the result next to its event
(``compaction_pins.record_event(..., retention=...)``):

* **instructions** — the constraint sentences of the user's messages (``_extract_constraints``: «no …», «always …»,
  «nunca …»…) and the first user request; one counts as kept when its text is still present, verbatim, in a kept message,
  the summary or the preserve block;
* **citations** — URLs and the identifiers ``extract_protected_strings`` finds (paths, ids, hashes); kept the same way;
* **tool exchanges** — an assistant tool call and its result, matched by call id; an exchange is kept only when both
  halves are still there, and a half without the other is an orphan;
* **tokens** before and after, and the milliseconds the compaction took.

``measure_session`` runs the deterministic fold on a message list without recording anything, so the same long task can
be measured on demand, and compared after a change.
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_SPACE = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _SPACE.sub(" ", text or "").strip()


def _text(msg: Any) -> str:
    from src.context_compactor import _content_as_text
    if not isinstance(msg, dict):
        return ""
    parts = [_content_as_text(msg.get("content"))]
    for call in msg.get("tool_calls") or []:
        fn = (call or {}).get("function") or {}
        parts.append(f"{fn.get('name', '')} {fn.get('arguments', '')}")
    return "\n".join(p for p in parts if p)


def _instructions(messages: Sequence[Any]) -> List[str]:
    from src.context_compactor import _extract_constraints, _is_user_instruction_message
    found: List[str] = []
    first = True
    for msg in messages:
        if not _is_user_instruction_message(msg):
            continue
        metadata = msg.get("metadata")
        if isinstance(metadata, dict) and metadata.get("compacted"):
            continue
        text = _text(msg)
        if first:
            found.append(_norm(text)[:300])
            first = False
        found += [_norm(c) for c in _extract_constraints(text)]
    return [item for item in dict.fromkeys(found) if len(item) >= 8]


def _citations(messages: Sequence[Any]) -> List[str]:
    from src.context_compactor import extract_protected_strings
    found: List[str] = []
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") == "system":
            continue
        text = _text(msg)
        found += [u.rstrip(".,;:") for u in _URL.findall(text)]
        found += [s for s in extract_protected_strings(text) if len(s) >= 6]
    return list(dict.fromkeys(found))


def _exchanges(messages: Iterable[Any]) -> Dict[str, int]:
    calls, results = set(), set()
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                calls.add(str(call["id"]))
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            results.add(str(msg["tool_call_id"]))
    return {"pairs": len(calls & results), "orphans": len(calls ^ results)}


def measure(before: Sequence[Any], after: Sequence[Any], *, tokens_before: int = 0, tokens_after: int = 0,
            ms: Optional[float] = None) -> Dict[str, Any]:
    """Measure whole prompts with the same estimator as a session preview.

    The legacy token arguments are still accepted for existing callers. They
    describe the folded span or a model-specific estimate on the parent event,
    not comparable totals for the two complete message lists.
    """
    from src.model_context import estimate_tokens
    kept_text = _norm("\n".join(_text(m) for m in after))
    instructions = _instructions(before)
    citations = _citations(before)
    was, now = _exchanges(before), _exchanges(after)
    out: Dict[str, Any] = {
        "instructions": {"before": len(instructions), "kept": sum(1 for i in instructions if i in kept_text)},
        "citations": {"before": len(citations), "kept": sum(1 for c in citations if c in kept_text)},
        "tool_pairs": {"before": was["pairs"], "kept": now["pairs"]},
        "orphans": {"before": was["orphans"], "after": now["orphans"]},
        "messages": {"before": len(before), "after": len(after)},
        "tokens": {"before": estimate_tokens(before), "after": estimate_tokens(after)},
    }
    if ms is not None:
        out["ms"] = round(float(ms), 2)
    return out


def measure_session(messages: List[Dict[str, Any]], *, keep_recent: int = 4, owner_id: str = "system",
                    session_id: str = "") -> Dict[str, Any]:
    """Run the deterministic fold on ``messages`` without recording an event and say what it would keep."""
    from src.context_compactor import compact_with_integrity
    started = time.perf_counter()
    after, refs = compact_with_integrity(messages, owner_id=owner_id, session_id=session_id,
                                         keep_recent=keep_recent, record=False)
    ms = (time.perf_counter() - started) * 1000
    report = measure(messages, after, ms=ms)
    report["folded"] = bool(refs)
    report["keep_recent"] = keep_recent
    return report


__all__ = ["measure", "measure_session"]
