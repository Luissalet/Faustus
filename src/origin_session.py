"""One session's dealings with the published source of one workspace.

`src/project_origin.py` reads what a workspace declares, `src/origin_reader.py`
reads the declared repository. This module keeps what lies between them for
the length of a session: which repository was opened and for which local
version, how many times the network was tried, and a record of every
attempt that keeps five things apart, because each can be true without the
others:

* identity   what the workspace declared, and where;
* permission why the attempt was allowed (decided by the caller, before);
* attempt    what was asked, and when;
* response   whether it worked, and the ids it concerned;
* viewed     what text of a published change actually reached the reader of
             the result, file by file, after every cut. An attempt that
             failed, a list of subjects, an address merely written down or
             a comparison that found no difference viewed nothing.

Rules kept here:

* Attempts are counted for the session and the workspace, not for whichever
  object happens to hold the connection: a failed opening counts, opening
  again for a new local version does not start a fresh allowance, and two
  callers at once open once.
* The store of fetched history lives under names made from the owner and
  the session, then the workspace, then the repository, each hashed:
  nothing a caller wrote is ever part of a path, and everything a session
  fetched can be found and removed from the owner and session alone, also
  after a restart has forgotten what this module held in memory.
* Before every use the workspace is read again. A different local version,
  or a different declaration, means what was opened no longer describes it.
* Only a repository the workspace itself declares can be opened. When the
  declaration settles on one, that one; when it names several or only a
  home page, the caller must name one OF THOSE, and nothing is done unasked.
"""
from __future__ import annotations

import datetime
import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence

from src import origin_reader as reader
from src import project_origin

#: Network attempts for one session and workspace, whether or not they worked.
ATTEMPTS = 8
#: Entries kept of the record.
MAX_LOG = 200

#: Where requests go. Replaced in tests by a repository on the same disk.
_transport: Callable[[], object] = reader.Https

Refused = reader.Refused


@dataclass
class Session:
    key: str
    owner: str
    session_id: str
    root: str
    lock: threading.RLock = field(default_factory=threading.RLock)
    identity: Optional[project_origin.Identity] = None
    origin: Optional[reader.Origin] = None
    local_head: str = ""
    attempts: int = 0
    counted: int = 0            #: operations of `origin` already added to `attempts`
    stray: Optional[threading.Thread] = None
    log: List[dict] = field(default_factory=list)
    viewed: Dict[str, dict] = field(default_factory=dict)   #: change id -> {"whole": [...], "partial": [...]}

    @property
    def remaining(self) -> int:
        return max(0, ATTEMPTS - self.attempts)


_SESSIONS: Dict[str, Session] = {}
_GUARD = threading.Lock()


def _key(owner: str, session_id: str, root: str) -> str:
    return hashlib.sha256("\x1f".join((owner, session_id, os.path.normcase(root))).encode("utf-8", "surrogatepass")).hexdigest()


def session_for(owner: str, session_id: str, workspace: str) -> Session:
    """The one record for this owner, session and workspace folder."""
    root = os.path.realpath(str(workspace))
    key = _key(str(owner or ""), str(session_id or ""), root)
    with _GUARD:
        found = _SESSIONS.get(key)
        if found is None:
            found = _SESSIONS[key] = Session(key, str(owner or ""), str(session_id or ""), root)
        return found


def _hashed(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _folder_of(owner: str, session_id: str) -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "origin", _hashed(str(owner or ""), str(session_id or "")))


def store_of(session: Session) -> str:
    return os.path.join(_folder_of(session.owner, session.session_id), _hashed(os.path.normcase(session.root)))


def forget(owner: str, session_id: str) -> int:
    """End of a session: its records and everything fetched for it go, whether
    or not this process still remembers the session. An attempt still under way
    is given a moment to end first, so that it does not write into what is
    being removed; whatever it fetched is discarded when it does end."""
    with _GUARD:
        gone = [s for s in _SESSIONS.values() if s.owner == str(owner or "") and s.session_id == str(session_id or "")]
        for session in gone:
            _SESSIONS.pop(session.key, None)
    for session in gone:
        stray = session.stray
        if stray is not None and stray.is_alive():
            stray.join(10)
        with session.lock:
            session.origin = None
    reader._remove(reader.Path(_folder_of(owner, session_id)))
    return len(gone)


def forget_everything() -> None:
    """Nothing fetched outlives the process that fetched it: called when the application starts."""
    from src.constants import DATA_DIR
    with _GUARD:
        _SESSIONS.clear()
    reader._remove(reader.Path(os.path.join(DATA_DIR, "origin")))


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def record(session: Session, what: str, permission: str, ok: bool, detail: str = "",
           ids: Sequence[str] = (), viewed: Optional[dict] = None) -> dict:
    ident = session.identity
    entry = {
        "identity": {"status": ident.status if ident else "none", "url": ident.url if ident else "",
                     "declared_in": sorted({c.declared_in for c in ident.candidates}) if ident else []},
        "permission": permission,
        "attempt": {"what": what, "at": _now()},
        "response": {"ok": bool(ok), "detail": reader._clean(str(detail or ""), 200), "ids": [str(i) for i in ids][:20]},
        "viewed": viewed,
    }
    session.log.append(entry)
    del session.log[:-MAX_LOG]
    return entry


def declared(session: Session) -> project_origin.Identity:
    """What the workspace declares now. A changed declaration drops what was opened under the old one."""
    with session.lock:
        fresh = project_origin.identify(session.root)
        before = session.identity
        if before is not None and (before.status, before.url) != (fresh.status, fresh.url):
            session.origin = None
        session.identity = fresh
        return fresh


def _target(ident: project_origin.Identity, url: Optional[str]) -> str:
    """The declared repository to open, or a refusal that says what can be asked."""
    asked = project_origin.normalise(url) if url else None
    if url and asked is None:
        raise Refused("that is not the address of a repository")
    if ident.status == "established":
        if asked and asked != ident.url:
            raise Refused("only the repository this workspace declares can be read: " + ident.url)
        return ident.url
    if ident.status in ("possible", "ambiguous"):
        named = sorted({c.url for c in ident.candidates})
        if asked in named:
            return asked
        raise Refused("this workspace does not settle on one repository; name one of the addresses it declares: "
                      + ", ".join(named))
    raise Refused("this workspace declares no repository to read" if ident.status == "none"
                  else "this workspace's package is marked private; nothing is read on its behalf")


def _open(session: Session, target: str, budget: reader.Budget, deadline: Optional[float]) -> reader.Origin:
    """Open, within `deadline` seconds in all when one is given. An opening that
    outlives it is left to end by its own limits; what it fetched is discarded
    and nothing else is started for this session until it has ended."""
    transport = _transport()
    store = store_of(session)
    if deadline is None:
        return reader.open_origin(target, session.root, store, budget=budget, transport=transport)
    box: dict = {}
    # The reader is told the moment itself: it reads the workspace and resolves the address before it
    # asks anything, and whoever waits here may have stopped waiting by then.
    not_after = time.monotonic() + float(deadline)

    def work() -> None:
        try:
            box["origin"] = reader.open_origin(target, session.root, store, budget=budget, transport=transport,
                                               not_after=not_after)
        except Exception as exc:  # noqa: BLE001 - carried to whoever waits, if anyone still does
            box["error"] = exc
        if box.get("abandoned") and box.get("origin") is not None:
            box["origin"]._discard()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(max(0.1, float(deadline)))
    if thread.is_alive():
        box["abandoned"] = True
        session.stray = thread
        raise Refused("the origin did not answer within the time allowed here")
    if "error" in box:
        if isinstance(box["error"], Refused):
            raise box["error"]
        raise Refused("the declared origin could not be read")
    return box["origin"]


def origin_for(session: Session, permission: str, *, url: Optional[str] = None,
               deadline: Optional[float] = None) -> reader.Origin:
    """The declared repository, opened for the workspace's present version.
    `permission` is the reason the caller was allowed; it is recorded, not judged here."""
    began = time.monotonic()
    with session.lock:
        ident = declared(session)
        target = _target(ident, url)
        local = reader._local_commits(session.root)
        head = local[0][0] if local else ""
        held = session.origin
        if held is not None and held.url == target and held.status != "unavailable" and session.local_head == head:
            return held
        if session.stray is not None:
            if session.stray.is_alive():
                raise Refused("an earlier attempt to reach the origin has not ended yet")
            session.stray = None
        if session.remaining <= 0:
            raise Refused("this session's allowance of attempts to reach the origin is spent")
        left = None
        if deadline is not None:
            # the time allowed covers reading the workspace too; once it is gone nothing is asked late
            left = float(deadline) - (time.monotonic() - began)
            if left <= 0:
                raise Refused("the time allowed here ran out before the origin was asked")
        allowance = session.remaining
        session.attempts += 1                   # counted before it is made, so a failure counts too
        session.origin, session.counted = None, 0
        # The time allowed bounds the opening alone, through the reader; the opened origin keeps the
        # ordinary time for whatever is asked of it afterwards.
        budget = reader.Budget(operations=allowance)
        try:
            origin = _open(session, target, budget, left)
        except Refused as exc:
            record(session, "open " + target, permission, False, str(exc))
            raise
        if origin.operations == 0:
            session.attempts -= 1               # nothing was asked of the network: no history of its own to compare
        session.origin, session.local_head, session.counted = origin, head, origin.operations
        record(session, "open " + target, permission, True, origin.status, ids=[i for i in (origin.base, origin.head) if i])
        return origin


def _settle(session: Session) -> None:
    """Add to the session's count what the opened origin asked of the network since last time."""
    origin = session.origin
    if origin is not None and origin.operations > session.counted:
        session.attempts += origin.operations - session.counted
        session.counted = origin.operations


def later_changes(session: Session, permission: str, paths: Sequence[str], limit: int = 12, *,
                  url: Optional[str] = None, deadline: Optional[float] = None) -> dict:
    with session.lock:
        origin = origin_for(session, permission, url=url, deadline=deadline)
        try:
            out = reader.later_changes(origin, paths, limit)
        except Refused as exc:
            record(session, "later changes", permission, False, str(exc))
            raise
        record(session, "later changes of " + ", ".join(out["paths"]), permission, True,
               f"{out['total']} later", ids=[c["id"] for c in out["changes"]])
        return out


def change(session: Session, permission: str, commit: str, paths: Sequence[str], max_chars: int = 12_000, *,
           url: Optional[str] = None) -> dict:
    with session.lock:
        origin = origin_for(session, permission, url=url)
        try:
            out = reader.change(origin, commit, paths, max_chars)
        except Refused as exc:
            record(session, "change " + reader._clean(str(commit), 40), permission, False, str(exc))
            raise
        finally:
            _settle(session)
        # the record of THIS call travels with its result: what it showed is written there, not on
        # whichever record happens to be the latest when that is known
        out["record"] = record(session, "change " + out["id"], permission, True, "patch read", ids=[out["id"]])
        return out


def current(session: Session, permission: str, path: str, local_text: str, max_chars: int = 12_000, *,
            url: Optional[str] = None) -> dict:
    with session.lock:
        origin = origin_for(session, permission, url=url)
        try:
            out = reader.current(origin, path, local_text, max_chars)
        except Refused as exc:
            record(session, "latest published " + reader._clean(str(path), 120), permission, False, str(exc))
            raise
        finally:
            _settle(session)
        record(session, "latest published " + out["path"], permission, True,
               "not published under that name" if not out["published"] else ("no difference" if out["same"] else "differs"))
        return out


def mark_viewed(session: Session, entry: Optional[dict], change_id: str, whole: Sequence[str],
                partial: Sequence[str]) -> None:
    """What of a published change was delivered, after every cut: files shown
    whole, files cut short. `entry` is the record of the call that showed it."""
    with session.lock:
        seen = session.viewed.setdefault(change_id, {"whole": [], "partial": []})
        for path in whole:
            if path not in seen["whole"]:
                seen["whole"].append(path)
            if path in seen["partial"]:
                seen["partial"].remove(path)
        for path in partial:
            if path not in seen["whole"] and path not in seen["partial"]:
                seen["partial"].append(path)
        if isinstance(entry, dict):
            entry["viewed"] = {"change": change_id, "whole": list(whole), "partial": list(partial)}


def standing(session: Session) -> dict:
    """Where things are, without asking anything of the network."""
    with session.lock:
        origin = session.origin
        local = reader._local_commits(session.root) if origin is not None else []
        return {"attempts": session.attempts, "remaining": session.remaining,
                "opened": None if origin is None else {"url": origin.url, "status": origin.status,
                                                       "base": origin.base[:12], "behind": origin.behind,
                                                       "head": origin.head[:12],
                                                       # opened for the version the workspace is at now?
                                                       "for_this_version": bool(local) and local[0][0] == session.local_head},
                "viewed": {k: {"whole": list(v["whole"]), "partial": list(v["partial"])} for k, v in session.viewed.items()}}
