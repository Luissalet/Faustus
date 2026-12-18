"""test_debt.py — persistent debt journal for tests exempted as "pre-existing"
(H5).

``src/project_tests.py::compare_with_baseline`` already tells a NEW failure
(caused by this turn) from a ``pre_existing`` one (failed at the checkpoint
too), and narrows further to ``exempt`` — a pre-existing failure in a test
file not tied by name to the files this turn changed. That machinery is
purely a per-turn comparison: nothing remembers that the SAME test has been
exempt for days. The silhouettes forensic analysis is the concrete case —
``test_real_end_to_end[star]`` (IoU 0.9755 < 0.98) went red on 14-09
(chat ``8ee5881b``), was still "pre-existing" on 15-09 (``9ca3273d``) and
again on 16-09 (``d20e933f``/``782b7d89``): three full days where the
regression was real and simply invisible, because "exempt" reads as
"forgiven" rather than "logged".

This module is the missing memory: a per-project, disk-persisted registry of
every test id seen as ``pre_existing``/``exempt``, how many turns it has been
seen for, and whether the user has explicitly dismissed it with a reason.
Once a test has been seen for ``agent_test_debt_turns`` turns (default 3) it
is :func:`overdue` and :func:`todo_items` surfaces it as a high-priority,
non-silent todo — merged into the SAME `todowrite` list the project already
persists (``src/agent_tools/coding_tools.py::save_project_todos`` /
``load_project_todos``), so it rides the existing Progress panel instead of
inventing a second one. ``H45_wiring.md`` has the exact diff to call
:func:`record` from the agent loop after ``project_tests.run_for_turn`` and
to merge :func:`todo_items` into the project's continue-turn working set; it
is not applied here (out of this lot's file ownership).

Which test an entry is about is settled on the test's whole name, values
included, read with the reader the project's own check uses
(``project_tests._failure_id``): two cases of one test are two entries even
when they are shown alike. What is kept and shown is something else: a key
made from that name with a value that stays in this project's journal, and
the name without the values the test was run with. The values are neither
kept nor handed to a later turn. A journal written before this is read into
the same form (see :func:`_load`).

Never raises on a best-effort path (record/overdue/todo_items degrade to
"nothing recorded" rather than breaking a turn); the two calls that mutate
state on the caller's explicit request (`record`, `dismiss`) can raise on a
real I/O failure, same posture as ``coding_tools.save_project_todos``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from src.constants import DATA_DIR

logger = logging.getLogger(__name__)

_DEBT_DIR = os.path.join(DATA_DIR, "test_debt")

DEFAULT_TURNS = 3
_RESULT_KEYS = ("pre_existing", "exempt")
_FORMAT = 2
# An entry carried from a journal kept before names were read whole, whose
# name does not say which case it was. It has a key of its own.
_OLD = "old:"
_SHOWN_MARK = re.compile(r"\[#[0-9a-f]{6}\]$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _project_hash(project_id: str) -> str:
    """A filesystem-safe, fixed-length name for `project_id` — the same
    purpose `coding_tools._safe_session_id` serves for todo files, done with
    a hash instead of a sanitized slug (CONTRATO.md's own naming:
    `DATA_DIR/test_debt/<project_hash>.json`) so an unusual project id (very
    long, or containing characters a filesystem dislikes) can never produce
    a bad path or collide after sanitization the way two different ids could
    if they were merely stripped of "unsafe" characters."""
    pid = str(project_id or "").strip() or "unknown"
    return hashlib.sha256(pid.encode("utf-8")).hexdigest()[:24]


def _registry_path(project_id: str) -> str:
    return os.path.join(_DEBT_DIR, f"{_project_hash(project_id)}.json")


def _whole_name(item: str) -> str:
    """`tests/test_a.py::test_x[v] — AssertionError` -> `tests/test_a.py::test_x[v]`:
    the test's name as the runner gave it, values included, without the
    message kept after it. Read by the reader the project's check uses, so
    the name settled here is the name compared there."""
    from src import project_tests
    return project_tests._failure_id(str(item or "")).strip()


def _shown(name: str) -> str:
    """A name as it is kept and shown: without the values the test was run with."""
    from src import project_tests
    return project_tests.shown_failure(str(name or ""))


def _key(salt: str, whole: str) -> str:
    """The key one case goes by in this project's journal. Made from the
    whole name with a value only the journal holds: it is the same on every
    read, it differs between two cases that are shown alike, and it tells
    whoever sees it nothing about the name."""
    return hashlib.sha256((str(salt) + "\n" + str(whole)).encode("utf-8", "replace")).hexdigest()[:16]


def _read_whole(text: str) -> bool:
    """Does `text`, a name kept by an earlier journal, still say which case
    it was? Not when it was cut inside its values, and not when it is
    already in the form names are shown in: several cases read like that."""
    text = str(text or "")
    return not (_shown(text).endswith("[...]") or _SHOWN_MARK.search(text))


def _empty(project_id: str) -> Dict[str, Any]:
    return {"project_id": str(project_id or ""), "salt": secrets.token_hex(16), "tests": {}}


def _load(project_id: str, *, settle: bool = True) -> Dict[str, Any]:
    """The journal: ``{"project_id", "salt", "tests": {key: entry}}``.

    A journal written before names were read whole is keyed by the name
    itself. It is read into this form with nothing lost: an entry whose name
    says which case it was keeps its turns and its dismissal under the key of
    that name; one whose name does not (see :func:`_read_whole`) is kept
    apart, with its name as it is shown, under a key of its own made from the
    text the earlier journal had. The text itself is not kept: it may hold
    part of the values. With `settle`, a journal read from the earlier form
    is written in this one at once, so the keys it gives are the same on the
    next read."""
    try:
        with open(_registry_path(project_id), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, TypeError):
        return _empty(project_id)
    if not isinstance(data, dict):
        return _empty(project_id)
    tests = data.get("tests")
    if not isinstance(tests, dict):
        tests = {}
    out = _empty(project_id)
    out["project_id"] = str(data.get("project_id") or project_id or "")
    salt = str(data.get("salt") or "")
    if data.get("format") == _FORMAT and salt:
        out["salt"] = salt
        out["tests"] = {str(k): dict(v) for k, v in tests.items() if isinstance(v, dict)}
        return out
    salt = salt or out["salt"]
    out["salt"] = salt
    for text, kept in tests.items():
        if not isinstance(kept, dict):
            continue
        text = str(text)
        key = _key(salt, text) if _read_whole(text) else _OLD + _key(salt, text)
        name = _shown(text)
        out["tests"][key] = {**kept, "key": key, "name": name, "test_id": name}
    if settle and out["tests"]:
        try:
            _save(project_id, out)
        except OSError as e:
            logger.debug("[test-debt] an earlier journal could not be written in the current form: %s", e)
    return out


def _save(project_id: str, data: Dict[str, Any]) -> None:
    os.makedirs(_DEBT_DIR, exist_ok=True)
    path = _registry_path(project_id)
    tmp = path + ".tmp"
    payload = {
        "project_id": str(project_id or ""),
        "format": _FORMAT,
        "salt": str(data.get("salt") or secrets.token_hex(16)),
        "tests": data.get("tests") or {},
        "updated_at": _now_iso(),
    }
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _turns_setting(turns: Optional[int]) -> int:
    if turns is not None:
        try:
            return max(1, int(turns))
        except (TypeError, ValueError):
            return DEFAULT_TURNS
    try:
        from src.settings import get_setting
        return max(1, int(get_setting("agent_test_debt_turns", DEFAULT_TURNS) or DEFAULT_TURNS))
    except Exception:
        return DEFAULT_TURNS


def _enabled() -> bool:
    try:
        from src.settings import get_setting
        return bool(get_setting("agent_test_debt", True))
    except Exception:
        return True


def _cases(tests_result: Optional[Dict[str, Any]], salt: str) -> List[Tuple[str, str, str]]:
    """``(key, name as shown, name as read)`` for every test this turn's run
    reported as pre_existing/exempt, each case once, in a stable order (exempt
    first — it is the narrower, higher-signal set — then any pre_existing case
    not already included). The key is made from the whole name: pass the
    result as the run gave it, not a copy made to be read, where two cases can
    read the same. A name the run could not read whole was matched with
    nothing, so it is nobody's debt."""
    if not isinstance(tests_result, dict):
        return []
    unclear = {str(u) for u in (tests_result.get("unclear_ids") or [])}
    out: List[Tuple[str, str, str]] = []
    seen = set()
    for group in ("exempt", "pre_existing"):
        for item in tests_result.get(group) or []:
            whole = _whole_name(str(item))
            if not whole or whole in unclear:
                continue
            key = _key(salt, whole)
            if key not in seen:
                seen.add(key)
                out.append((key, _shown(whole), whole))
    return out


@dataclass
class DebtEntry:
    key: str
    name: str
    first_seen: str
    last_seen: str
    turns_seen: int
    last_turn: Optional[str]
    dismissed: bool
    dismiss_reason: Optional[str]
    dismissed_at: Optional[str]

    @classmethod
    def from_dict(cls, key: str, d: Dict[str, Any]) -> "DebtEntry":
        return cls(
            key=key,
            name=str(d.get("name") or d.get("test_id") or ""),
            first_seen=str(d.get("first_seen") or ""),
            last_seen=str(d.get("last_seen") or ""),
            turns_seen=int(d.get("turns_seen") or 0),
            last_turn=d.get("last_turn"),
            dismissed=bool(d.get("dismissed")),
            dismiss_reason=d.get("dismiss_reason"),
            dismissed_at=d.get("dismissed_at"),
        )

    def to_dict(self) -> Dict[str, Any]:
        # `test_id` is the name as it is shown, kept for whoever read it under that word.
        return {
            "key": self.key, "name": self.name, "test_id": self.name,
            "first_seen": self.first_seen, "last_seen": self.last_seen,
            "turns_seen": self.turns_seen, "last_turn": self.last_turn,
            "dismissed": self.dismissed, "dismiss_reason": self.dismiss_reason,
            "dismissed_at": self.dismissed_at,
        }


def record(project_id: str, tests_result: Optional[Dict[str, Any]], *,
           turn: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Fold this turn's pre_existing/exempt tests into the project's debt
    registry and persist it. Returns the full, current list of entries
    (dicts, see :class:`DebtEntry`). `tests_result` is the result as the run
    gave it (see :func:`_cases`).

    Idempotent per turn: passing the same `turn` value twice in a row for a
    case that was already recorded under it does not double-count —
    `turns_seen` only advances when `turn` changes (or is omitted, in which
    case every call counts, matching a caller that calls this exactly once
    per turn as CONTRATO.md's wiring point (b) does).

    A case NOT present in this turn's result is dropped from the registry
    — it stopped failing (fixed) or stopped being exempt (now a real new
    failure project_tests already charges a fix round for), and debt
    tracking has nothing further to say about it. A `dismissed` entry is an
    exception: it is kept (with its reason) even once the case is no longer
    reported, so a test someone explicitly accepted does not silently
    reappear as fresh debt if it starts failing again as the exact same
    case — that re-adds a NEW entry instead (turns_seen restarts at 1), which
    is deliberate: a test that comes back after being fixed is worth
    noticing again, not auto-forgiven by an old dismissal.

    An entry carried from an earlier journal whose name does not say which
    case it was: its count goes on with the one case of this run that could
    be it, when there is exactly one, no other earlier entry could be that
    case too, and that case is not tracked already. A case could be it when
    it is shown by that name, or when the earlier journal, which cut a name
    at the first dash, would have kept it under that text. Otherwise nobody
    takes it (the count would go to cases that may have started failing
    today), whatever order the journal lists its entries in. Its dismissal is never passed on
    this way: reading alike is not being the same test. The dismissed entry
    stays as the record it is, and the case reported now is counted as its
    own.
    """
    if project_id is None or not str(project_id).strip():
        return []
    if not _enabled():
        # read, and nothing written: not even an earlier journal in the current form
        return list(_load(project_id, settle=False).get("tests", {}).values())
    data = _load(project_id, settle=False)
    salt = data["salt"]
    cases = _cases(tests_result, salt)
    tests: Dict[str, Any] = dict(data.get("tests") or {})
    now = _now_iso()
    turn_key = None if turn is None else str(turn)
    seen_keys = {key for key, _, _ in cases}

    # Every earlier entry against every case of this run, looked at as they
    # stand before anything is moved, the cases already tracked included: what
    # comes out does not depend on the order the journal lists them in.
    could_be = {old_key: [key for key, name, whole in cases
                          if name == tests[old_key].get("name")
                          or _OLD + _key(salt, whole.split(" — ", 1)[0].strip()) == old_key]
                for old_key in tests if old_key.startswith(_OLD)}
    asked_for: Dict[str, int] = {}
    for keys in could_be.values():
        for key in keys:
            asked_for[key] = asked_for.get(key, 0) + 1
    heirs: Dict[str, Any] = {}
    for old_key, keys in could_be.items():
        # one entry, one case, and nobody else on either side; a case that is
        # tracked already has its own count
        if (len(keys) == 1 and asked_for[keys[0]] == 1 and keys[0] not in tests
                and not tests[old_key].get("dismissed")):
            heirs[keys[0]] = tests[old_key]
    for key, kept in heirs.items():
        tests.pop(next(k for k, v in tests.items() if v is kept), None)

    for key, name, _ in cases:
        raw = tests.get(key) or heirs.get(key)
        if raw is None:
            entry = DebtEntry(key=key, name=name, first_seen=now, last_seen=now,
                              turns_seen=1, last_turn=turn_key, dismissed=False,
                              dismiss_reason=None, dismissed_at=None)
        else:
            entry = DebtEntry.from_dict(key, raw)
            entry.name = name
            entry.last_seen = now
            if turn_key is None or entry.last_turn != turn_key:
                entry.turns_seen += 1
                entry.last_turn = turn_key
        tests[key] = entry.to_dict()

    # Drop everything this turn's result no longer reports, except a
    # dismissed entry (kept as a quiet historical record — see docstring).
    for key in list(tests.keys()):
        if key in seen_keys:
            continue
        if not bool((tests.get(key) or {}).get("dismissed")):
            tests.pop(key, None)

    data["tests"] = tests
    _save(project_id, data)
    return list(tests.values())


def all_entries(project_id: str) -> List[Dict[str, Any]]:
    return list(_load(project_id).get("tests", {}).values())


def overdue(project_id: str, *, turns: Optional[int] = None) -> List[Dict[str, Any]]:
    """Entries seen for >= `turns` (default: `agent_test_debt_turns`, 3)
    turns and not dismissed, most-seen first."""
    threshold = _turns_setting(turns)
    entries = [
        e for e in all_entries(project_id)
        if not e.get("dismissed") and int(e.get("turns_seen") or 0) >= threshold
    ]
    entries.sort(key=lambda e: int(e.get("turns_seen") or 0), reverse=True)
    return entries


_TODO_ID_PREFIX = "test_debt:"


def dismiss(project_id: str, test_id: str, reason: str) -> bool:
    """Mark one tracked case dismissed with `reason`, persistently — it stops
    appearing in `overdue()`/`todo_items()` from now on (unless the same case
    starts failing again after having been dropped from the registry and is
    recorded fresh, per `record`'s docstring). `test_id` says which: the
    entry's key, the id of its todo item, or a name (whole, or as it is
    shown) that fits exactly one tracked case. Two cases that are shown alike
    are not dismissed together: that takes the key of each.
    Returns False when nothing tracked is named that way, when the name fits
    more than one, or when `reason` is blank — an undismissable debt item
    without a stated reason defeats the point of the journal — True on
    success."""
    ref = str(test_id or "").strip()
    reason = str(reason or "").strip()
    if not project_id or not ref or not reason:
        return False
    if ref.startswith(_TODO_ID_PREFIX):
        ref = ref[len(_TODO_ID_PREFIX):]
    data = _load(project_id)
    tests: Dict[str, Any] = dict(data.get("tests") or {})
    key = ref
    if key not in tests:
        # by name: the case whose whole name this is, and every case shown by it
        fits = {k for k, e in tests.items() if not k.startswith(_OLD) and e.get("name") == ref}
        whole = _key(data["salt"], ref)
        if whole in tests:
            fits.add(whole)
        if len(fits) != 1:
            return False
        key = fits.pop()
    entry = DebtEntry.from_dict(key, tests[key])
    entry.dismissed = True
    entry.dismiss_reason = reason
    entry.dismissed_at = _now_iso()
    tests[key] = entry.to_dict()
    data["tests"] = tests
    _save(project_id, data)
    return True


def _todo_text(entry: Dict[str, Any], threshold: int, label: Optional[str] = None) -> Dict[str, str]:
    test_id = str(label or entry.get("name") or entry.get("test_id") or "")
    turns = int(entry.get("turns_seen") or 0)
    return {
        "es": (f"Deuda de tests: {test_id} lleva {turns} turnos exento "
               f"(umbral {threshold}) — arréglalo o descártalo con un motivo (dismiss)."),
        "en": (f"Test debt: {test_id} has been exempt for {turns} turns "
               f"(threshold {threshold}) — fix it or dismiss it with a reason."),
    }


def todo_items(project_id: str, *, turns: Optional[int] = None, language: str = "en") -> List[Dict[str, Any]]:
    """High-priority `todowrite`-shaped items for every overdue, undismissed
    test — ``[{"id", "content", "status": "pending", "priority": "high"}]``.

    Stable `id` (`test_debt:<key>`) and `content` (deterministic per case +
    turns_seen) make this idempotent across calls within the same turn
    count: merging it into an existing todo list twice — or once per turn
    while `turns_seen` has not changed — produces the same item, not a
    duplicate. The test is named without the values it was run with; when
    two overdue cases go by the same name, each item also carries the end of
    its key, so they can be told apart and dismissed one by one. `language`
    picks which of the bilingual pair goes into `content`; pass "es"/"en" or
    leave the default and let the caller re-render from
    `content_es`/`content_en` if it wants both.
    """
    threshold = _turns_setting(turns)
    lang = "es" if str(language or "").strip().lower().startswith("es") else "en"
    entries = overdue(project_id, turns=threshold)
    named: Dict[str, int] = {}
    for entry in entries:
        name = str(entry.get("name") or entry.get("test_id") or "")
        named[name] = named.get(name, 0) + 1
    out: List[Dict[str, Any]] = []
    for entry in entries:
        key = str(entry.get("key") or "")
        name = str(entry.get("name") or entry.get("test_id") or "")
        texts = _todo_text(entry, threshold, name if named[name] < 2 else f"{name} ({key[-8:]})")
        out.append({
            "id": _TODO_ID_PREFIX + key,
            "content": texts[lang],
            "content_es": texts["es"],
            "content_en": texts["en"],
            "status": "pending",
            "priority": "high",
            "source": "test_debt",
            "test_id": name,
            "key": key,
            "turns_seen": entry.get("turns_seen"),
        })
    return out


def merge_todo_items(existing: Iterable[Dict[str, Any]], debt_items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge `debt_items` (from :func:`todo_items`) into an already-loaded
    todo list without duplicating an item the previous turn already added —
    matched by the stable `id`. A todo list that predates the `id` field
    (e.g. one persisted by `coding_tools.TodoWriteTool`, whose normalized
    shape has no `id`) is matched by exact `content` instead, one item of it
    for one debt item. Two items with ids of their own are two items, whatever
    they read like: two cases that are shown alike are both listed."""
    existing_list = [dict(t) for t in existing if isinstance(t, dict)]
    have_ids = {t.get("id") for t in existing_list if t.get("id")}
    unnamed: Dict[str, int] = {}
    for t in existing_list:
        if not t.get("id"):
            content = str(t.get("content") or "").strip()
            unnamed[content] = unnamed.get(content, 0) + 1
    merged = list(existing_list)
    for item in debt_items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        content = str(item.get("content") or "").strip()
        if item_id and item_id in have_ids:
            continue
        if content and unnamed.get(content, 0) > 0:
            unnamed[content] -= 1
            continue
        merged.append(dict(item))
        if item_id:
            have_ids.add(item_id)
        elif content:
            unnamed[content] = unnamed.get(content, 0) + 1
    return merged
