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
* What was looked up and what was shown belong to the repository and the
  local version they were read for. A different local version, or a
  different declaration, means what was opened no longer describes the
  workspace: it is opened again, and what was noted and viewed before is
  put away. Only the count of attempts stays.
* A limit of time is a moment, not a length: it is set before the workspace
  is read and holds through waiting for another caller, reading the
  workspace and resolving the address. Past it nothing is started.
* The store of fetched history lives under names made from the session,
  then the owner and the workspace, then the repository, each hashed:
  nothing a caller wrote is ever part of a path, and everything a session
  fetched can be found and removed from the session's id alone, which is
  all that is known where a session is deleted, also after a restart has
  forgotten what this module held in memory. A session that has ended
  opens nothing more, and an opening still under way when it ended leaves
  nothing behind. Each use marks the session's store; at start-up, stores
  not marked for a day are removed.
* Only a repository the workspace itself declares can be opened. When the
  declaration settles on one, that one; when it names several or only a
  home page, the caller must name one OF THOSE, and nothing is done unasked.
"""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import itertools
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, List, Optional, Sequence

from src import origin_reader as reader
from src import project_origin

#: Network attempts for one session and workspace, whether or not they worked.
ATTEMPTS = 8
#: Entries kept of the record.
MAX_LOG = 200
_USED = "used"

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
    closed: bool = False        #: the session was deleted: nothing more is opened for it
    #: Which life of the session id this record belongs to. Its store is a folder of its own under the id's:
    #: a session deleted and started again under the same id never shares a folder with the one before.
    life: str = "0"
    log: List[dict] = field(default_factory=list)
    viewed: Dict[str, dict] = field(default_factory=dict)   #: change id -> {"whole": [...], "partial": [...]}
    #: request -> change id -> files of it delivered to that request. `viewed` is the session's whole
    #: history of a change; this says which request was shown which part.
    shown: Dict[str, Dict[str, set]] = field(default_factory=dict)
    noted: set = field(default_factory=set)                 #: files already looked up unasked, for what is open now

    @property
    def remaining(self) -> int:
        return max(0, ATTEMPTS - self.attempts)


_SESSIONS: Dict[str, Session] = {}
_GUARD = threading.Lock()

#: The life of a session id nothing has ended: the same after a restart, so what was fetched is found again.
_STEADY = "0"
#: Lives given after an ending, by the folder name of the session id. Names no other process and no earlier
#: run of this one can have given, so whatever carries another name under that id is from before the ending.
_LIVES: Dict[str, str] = {}
_ALL_LIFE = [_STEADY]           #: the life of ids with no entry above; renewed when everything is ended
_PROCESS = uuid.uuid4().hex[:6]
_COUNT = itertools.count(1)


def _fresh_life() -> str:
    return f"{_PROCESS}-{next(_COUNT)}"


def _life_of(folder_name: str) -> str:
    """The life a session started now under this id gets. Call with `_GUARD` held."""
    return _LIVES.get(folder_name, _ALL_LIFE[0])


def _hashed(*parts: str) -> str:
    # Short on purpose: these are folder names, with a life's between them and git's own file names below,
    # and all of it has to fit where a path may not be long.
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "surrogatepass")).hexdigest()[:20]


def session_for(owner: str, session_id: str, workspace: str) -> Session:
    """The one record for this owner, session and workspace folder."""
    root = os.path.realpath(str(workspace))
    key = hashlib.sha256("\x1f".join((str(owner or ""), str(session_id or ""), os.path.normcase(root)))
                         .encode("utf-8", "surrogatepass")).hexdigest()
    with _GUARD:
        found = _SESSIONS.get(key)
        if found is None:
            found = _SESSIONS[key] = Session(key, str(owner or ""), str(session_id or ""), root,
                                             life=_life_of(_hashed(str(session_id or ""))))
        return found


def _root_folder() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "origin")


def _folder_of(session_id: str) -> str:
    return os.path.join(_root_folder(), _hashed(str(session_id or "")))


def _life_folder(session: Session) -> str:
    return os.path.join(_folder_of(session.session_id), session.life)


def store_of(session: Session) -> str:
    return os.path.join(_life_folder(session), _hashed(session.owner, os.path.normcase(session.root)))


def _sweep(folder: str) -> None:
    """Remove a session id's folder once no life is left in it. One that holds a life is left exactly as it is."""
    try:
        if set(os.listdir(folder)) <= {_USED}:
            try:
                os.remove(os.path.join(folder, _USED))
            except OSError:
                pass
            os.rmdir(folder)                # refuses if a life was started in it meanwhile
    except OSError:
        pass


def _clear(folder: str) -> None:
    """Everything under a session id's folder except the life in use: the lives that ended, whatever a run
    before this one left, and the folder itself when nothing is left in it.

    Which life is in use is asked here, after the names were taken and not by whoever calls: an ending may
    have waited a long while for somebody, and another ending may have come in between. A life started
    after the names were taken is not among them; the one in use when asked is left out; and nothing is
    held while anything is removed."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    with _GUARD:
        keep = _life_of(os.path.basename(folder))
    for name in names:
        if name in (keep, _USED):
            continue
        path = os.path.join(folder, name)
        if os.path.isdir(path):
            reader._remove(reader.Path(path))
        else:
            try:
                os.remove(path)
            except OSError:
                pass
    _sweep(folder)


def _retire(session: Session) -> None:
    """A session that has ended keeps nothing. Whatever an operation of its own held, brought back or left
    behind goes: its own life's folder and nothing else, so a session started since under the same id keeps
    what is its own."""
    origin, session.origin, session.counted = session.origin, None, 0
    try:
        if origin is not None:
            origin._discard()
    except Exception:  # noqa: BLE001 - the folder goes below either way
        pass
    reader._remove(reader.Path(_life_folder(session)))
    _sweep(_folder_of(session.session_id))


def _mark_used(session: Session) -> None:
    """Say that this session's store is in use now, for whoever clears old ones."""
    folder = _folder_of(session.session_id)
    try:
        if os.path.isdir(folder):
            with open(os.path.join(folder, _USED), "w", encoding="utf-8"):
                pass
    except OSError:
        pass


def forget(session_id: str) -> int:
    """End of a session: its records and everything fetched for it go, whether
    or not this process still remembers the session. Whoever is using it is
    waited for, a moment; it opens nothing afterwards, and an opening that
    outlives this removes what it fetched when it ends."""
    folder = _folder_of(session_id)
    name = os.path.basename(folder)
    with _GUARD:
        gone = [s for s in _SESSIONS.values() if s.session_id == str(session_id or "")]
        for session in gone:
            _SESSIONS.pop(session.key, None)
            session.closed = True
        if gone or os.path.isdir(folder):
            # whoever starts under this id from here on starts a life of its own, in a folder of its own
            _LIVES[name] = _fresh_life()
    for session in gone:
        stray = session.stray
        if stray is not None and stray.is_alive():
            stray.join(10)
        if session.lock.acquire(timeout=10):
            try:
                session.origin, session.counted = None, 0
            finally:
                session.lock.release()
        # one still at work past that removes what it leaves when it lets go of the session (`_held`, `_open`)
    _clear(folder)
    return len(gone)


def forget_everything() -> None:
    """Every record and everything fetched, of every session. Not for a start-up:
    another process sharing the data folder may be in the middle of using its own."""
    root = _root_folder()
    with _GUARD:
        gone = list(_SESSIONS.values())
        _SESSIONS.clear()
        for session in gone:
            session.closed = True
        _LIVES.clear()
        _ALL_LIFE[0] = _fresh_life()
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for name in names:
        path = os.path.join(root, name)
        if not os.path.isdir(path):
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        _clear(path)                        # a session started since the ending keeps its own
    try:
        os.rmdir(root)                      # only when nothing was started under it meanwhile
    except OSError:
        pass


def forget_stale(hours: float = 24.0, limit: int = 500) -> int:
    """At start-up: remove what sessions fetched and nobody removed, once its
    mark of use is older than `hours`. At most `limit` stores are looked at,
    and each by one file's date, not by walking it. A store used since is left
    alone, whoever it belongs to; one removed from under a session still
    running is simply opened again, out of that session's allowance."""
    root = _root_folder()
    removed = 0
    try:
        names = sorted(os.listdir(root))[:max(0, int(limit))]
    except OSError:
        return 0
    oldest = time.time() - hours * 3600.0
    with _GUARD:
        mine = {os.path.basename(_folder_of(s.session_id)) for s in _SESSIONS.values()}
    for name in names:
        folder = os.path.join(root, name)
        if name in mine or not os.path.isdir(folder):
            continue
        try:
            mark = os.path.join(folder, _USED)
            used = os.path.getmtime(mark) if os.path.isfile(mark) else os.path.getmtime(folder)
        except OSError:
            continue
        if used < oldest:
            reader._remove(reader.Path(folder))
            removed += 1
    return removed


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


@contextlib.contextmanager
def _held(session: Session, not_after: Optional[float] = None) -> Iterator[None]:
    """The session, to one caller at a time. With a limit, waiting for the others counts against it."""
    if not_after is None:
        session.lock.acquire()
    else:
        left = not_after - time.monotonic()
        if left <= 0 or not session.lock.acquire(timeout=left):
            raise Refused("the time allowed here ran out before the origin was asked")
    try:
        if session.closed:
            raise Refused("this session has ended")
        yield
    finally:
        try:
            if session.closed:
                _retire(session)            # ended while this was at work: what it brought or left does not stay
        finally:
            session.lock.release()


def _put_away(session: Session) -> None:
    """What was opened, noted and viewed described another repository or another local version."""
    session.origin, session.counted = None, 0
    session.noted.clear()
    session.viewed.clear()
    session.shown.clear()


def declared(session: Session) -> project_origin.Identity:
    """What the workspace declares now. A changed declaration puts away what was read under the old one."""
    with session.lock:
        fresh = project_origin.identify(session.root)
        before = session.identity
        if before is not None and (before.status, before.url) != (fresh.status, fresh.url):
            _put_away(session)
        session.identity = fresh
        return fresh


def settle_version(session: Session) -> None:
    """Put away what was opened for a local version the workspace has left.
    Nothing is opened here: whoever asks next opens for the present one."""
    with session.lock:
        if session.origin is None and not session.noted and not session.viewed:
            return
        local = reader._local_commits(session.root)
        if (local[0][0] if local else "") != session.local_head:
            _put_away(session)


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


def _open(session: Session, target: str, budget: reader.Budget, not_after: Optional[float]) -> reader.Origin:
    """Open, by the moment `not_after` when one is given. An opening that
    outlives it is left to end by its own limits; what it fetched is discarded
    and nothing else is started for this session until it has ended."""
    transport = _transport()
    store = store_of(session)
    if not_after is None:
        origin = None
        try:
            origin = reader.open_origin(target, session.root, store, budget=budget, transport=transport)
        finally:
            if session.closed:              # ended while it was being opened, whether or not the opening worked
                if origin is not None:
                    origin._discard()
                _retire(session)
        if session.closed:
            raise Refused("this session has ended")
        return origin
    box: dict = {}
    # Who answers for what the opening did is settled once, under this: either whoever waited takes its
    # result, or it was left to itself and counts and clears after itself. Never both, never neither.
    handed = threading.Lock()

    def work() -> None:
        try:
            # The reader is told the moment itself: it reads the workspace and resolves the address
            # before it asks anything, and whoever waits here may have stopped waiting by then.
            box["origin"] = reader.open_origin(target, session.root, store, budget=budget, transport=transport,
                                               not_after=not_after)
        except Exception as exc:  # noqa: BLE001 - carried to whoever waits, if anyone still does
            box["error"] = exc
        with handed:
            box["ended"] = True
            left = bool(box.get("abandoned"))
        if left:
            # Nobody waited for it to end, so nobody counted what it went on to ask: one was counted
            # when it began, and whatever it made beyond that is added here.
            made = (box["origin"].operations if box.get("origin") is not None
                    else int(getattr(box.get("error"), "operations", 0) or 0))
            with session.lock:
                session.attempts += max(0, made - 1)
        if left or session.closed:
            if box.get("origin") is not None:
                box["origin"]._discard()
            if session.closed:
                # its own life's folder only: the id may belong to a session started since
                reader._remove(reader.Path(_life_folder(session)))
                _sweep(_folder_of(session.session_id))

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(max(0.05, not_after - time.monotonic()))
    with handed:
        if not box.get("ended"):
            box["abandoned"] = True
    if box.get("abandoned"):
        session.stray = thread
        raise Refused("the origin did not answer within the time allowed here")
    if session.closed:
        # ended while it was being opened: what came back is not given to anybody, and does not stay
        if box.get("origin") is not None:
            box["origin"]._discard()
        _retire(session)
        raise Refused("this session has ended")
    if "error" in box:
        if isinstance(box["error"], Refused):
            raise box["error"]
        raise Refused("the declared origin could not be read")
    return box["origin"]


def _moment(deadline: Optional[float], not_after: Optional[float]) -> Optional[float]:
    if not_after is None and deadline is not None:
        return time.monotonic() + float(deadline)
    return not_after


def origin_for(session: Session, permission: str, *, url: Optional[str] = None,
               deadline: Optional[float] = None, not_after: Optional[float] = None) -> reader.Origin:
    """The declared repository, opened for the workspace's present version.
    `permission` is the reason the caller was allowed; it is recorded, not
    judged here. `not_after` (or `deadline`, seconds from now) bounds an
    opening made here; it is a moment fixed before anything else is done."""
    not_after = _moment(deadline, not_after)
    with _held(session, not_after):
        ident = declared(session)
        target = _target(ident, url)
        local = reader._local_commits(session.root)
        head = local[0][0] if local else ""
        held = session.origin
        if (held is not None and held.url == target and held.status != "unavailable" and session.local_head == head
                and held.repo.exists()):
            if held.gaps and held.again and not_after is None and session.remaining > 0:
                # It was opened inside the short time of a look nobody asked for, which does not wait
                # for a whole history. This time something is asked by name, with the ordinary time.
                before = (held.base, held.gaps)
                try:
                    reader.mend(held, local)
                finally:
                    _settle(session)
                if (held.base, held.gaps) != before:
                    # What was noted and viewed was measured against the history with gaps: a file with
                    # nothing listed then may have changes now, and a change seen then may lie before
                    # the version found now. None of it is carried over.
                    session.noted.clear()
                    session.viewed.clear()
                    session.shown.clear()
            _mark_used(session)
            return held
        if session.stray is not None:
            if session.stray.is_alive():
                raise Refused("an earlier attempt to reach the origin has not ended yet")
            session.stray = None
        if session.remaining <= 0:
            raise Refused("this session's allowance of attempts to reach the origin is spent")
        if not_after is not None and time.monotonic() >= not_after:
            # the time allowed covered waiting and reading the workspace too; once it is gone nothing is asked late
            raise Refused("the time allowed here ran out before the origin was asked")
        allowance = session.remaining
        session.attempts += 1                   # counted before it is made, so a failure counts too
        if held is not None:
            _put_away(session)                  # it described another repository or another local version
        session.origin, session.counted = None, 0
        # The time allowed bounds the opening alone, through the reader; the opened origin keeps the
        # ordinary time for whatever is asked of it afterwards.
        budget = reader.Budget(operations=allowance)
        try:
            origin = _open(session, target, budget, not_after)
        except Refused as exc:
            # one was counted before it was made; an opening may have made more before it gave up
            session.attempts += max(0, int(getattr(exc, "operations", 0) or 0) - 1)
            record(session, "open " + target, permission, False, str(exc))
            raise
        if origin.operations == 0:
            session.attempts -= 1               # nothing was asked of the network: no history of its own to compare
        else:
            session.attempts += origin.operations - 1   # an opening that had to fetch twice is two attempts
        session.origin, session.local_head, session.counted = origin, head, origin.operations
        _mark_used(session)
        record(session, "open " + target, permission, True, origin.status, ids=[i for i in (origin.base, origin.head) if i])
        return origin


def _settle(session: Session) -> None:
    """Add to the session's count what the opened origin asked of the network since last time."""
    origin = session.origin
    if origin is not None and origin.operations > session.counted:
        session.attempts += origin.operations - session.counted
        session.counted = origin.operations


def later_changes(session: Session, permission: str, paths: Sequence[str], limit: int = 12, *,
                  url: Optional[str] = None, deadline: Optional[float] = None,
                  not_after: Optional[float] = None) -> dict:
    not_after = _moment(deadline, not_after)
    with _held(session, not_after):
        origin = origin_for(session, permission, url=url, not_after=not_after)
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
    with _held(session):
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
    with _held(session):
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
                partial: Sequence[str], request: str = "") -> None:
    """What of a published change was delivered, after every cut: files shown
    whole, files cut short. `entry` is the record of the call that showed it,
    `request` the request it was shown to."""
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
        if whole or partial:
            session.shown.setdefault(str(request or ""), {}).setdefault(change_id, set()).update([*whole, *partial])
        if isinstance(entry, dict):
            entry["viewed"] = {"change": change_id, "whole": list(whole), "partial": list(partial)}


def standing(session: Session) -> dict:
    """Where things are, without asking anything of the network."""
    with session.lock:
        origin = session.origin
        local = reader._local_commits(session.root) if origin is not None else []
        return {"attempts": session.attempts, "remaining": session.remaining,
                "opened": None if origin is None else {"url": origin.url, "status": origin.status,
                                                       "base": origin.base[:12], "behind": origin.behind, "gaps": origin.gaps, "again": origin.again,
                                                       "head": origin.head[:12],
                                                       # opened for the version the workspace is at now?
                                                       "for_this_version": bool(local) and local[0][0] == session.local_head},
                "viewed": {k: {"whole": list(v["whole"]), "partial": list(v["partial"])} for k, v in session.viewed.items()},
                "shown": {request: {change: sorted(paths) for change, paths in changes.items()}
                          for request, changes in session.shown.items()}}
