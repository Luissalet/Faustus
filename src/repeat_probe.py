"""Tell the agent when the exact same call keeps returning the exact same result.

Live, 15-12-2026 (terminal task db-wal-recovery): one query ran 38 times in a
turn, 36 of them with byte-identical output, while the loop breaker tripped 19
times and reset its own counters each time; the turn spent its hour and wrote
nothing. Other agents keep, per call signature, how often an idempotent read
returned the same thing and say so before it runs again. Here each tool
result carries a private signature and result hash, and from the fourth
identical repeat on, the result says how many times it has been seen.

Interleaved calls do not reset the count: if the state the call reads had
changed, its output would differ and the streak would end there.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Optional

#: Identical earlier results (same call, same output) before the note appears.
REPEAT_NOTE_AFTER = 3


def call_signature(tool_name: str, arguments: Any) -> str:
    if not isinstance(arguments, str):
        try:
            arguments = json.dumps(arguments, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            arguments = str(arguments)
    return hashlib.sha1(f"{tool_name}\x00{arguments.strip()}".encode("utf-8", "replace")).hexdigest()


def result_hash(text: Any) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8", "replace")).hexdigest()


#: Per-invocation identities, clocks and receipts the harness adds to a tool
#: result. Named one by one: a tool's own data can end in _id or _at (a
#: session id, an updated_at) and a change there is a real change.
_BOOKKEEPING_KEYS = frozenset({
    "attempt_id", "effect_id", "step_snapshot", "worker_reads_since_write",
    "schema_validation_receipt", "sequence", "round_num",
    "call_id", "trace_id", "step_id", "stream_id",
    "duration_ms", "elapsed_ms", "turn_elapsed_ms", "started_at", "finished_at",
})


def _is_bookkeeping(key: Any) -> bool:
    return str(key) in _BOOKKEEPING_KEYS


def observation_hash(result: Any, formatted: str) -> str:
    """Compare the returned data before clocks and advice decorate the model's copy."""
    if not isinstance(result, dict):
        return result_hash(formatted)
    # Receipt identities change on each invocation. Keep the actual outcome,
    # including error, exit code, execution target and structured tool data.
    # The argument-validation receipt carries the round number, so it changes
    # every round even when the call and its output do not (live, 16-12-2026:
    # one read ran 23 times with the same output and the note never showed).
    payload = {key: value for key, value in result.items()
               if not _is_bookkeeping(key)}
    if not payload:
        return result_hash(formatted)
    try:
        return result_hash(json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError, RecursionError):
        return result_hash(formatted)


def identical_streak(messages: Iterable[dict], signature: str, digest: str) -> int:
    """How many earlier results of this exact call, counting back from the
    latest, returned exactly this output."""
    streak = 0
    for message in reversed(list(messages or ())):
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        if message.get("_call_sig") != signature:
            continue
        if message.get("_result_hash") != digest:
            break
        streak += 1
    return streak


def repeat_note(streak: int) -> Optional[str]:
    if streak < REPEAT_NOTE_AFTER:
        return None
    return (
        f"\n[Harness note: this exact call has now returned this exact output {streak + 1} times in this task. "
        "Running it again will not show anything new. Use what it shows, change the approach (a different "
        "command, a different source, writing the result you can already derive), or finish with what you have.]"
    )
