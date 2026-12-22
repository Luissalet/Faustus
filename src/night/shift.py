"""The clock of the night: when it starts, when it gives way, when it stops, and the word in the morning.

`loop()` runs with the server and wakes up every few seconds. Inside the window it works through the night's choice,
one piece at a time; at the end of the window it says `night.ready` once. A server that was restarted in the middle
goes on where it was. Something ordered for now is made at once, at any hour, with the same rules.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import textwrap
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from src.hoard_link import modelq

from . import choose, family, make, offers, sources, store, targets
from .brain import Brain, Stopped, setting
from .sources import Candidate

logger = logging.getLogger(__name__)

TICK_S = 20.0
NOW_LIMIT_S = 3 * 3600
FINISHED = ("done", "empty", "budget", "stopped", "skipped")
_running: Dict[str, asyncio.Task] = {}
_stop: Dict[str, str] = {}


# -- settings ---------------------------------------------------------------------

def _clock(value: Any, default: str) -> Tuple[int, int]:
    for text in (str(value or ""), default):
        try:
            hour, minute = (int(x) for x in text.strip().split(":")[:2])
            if 0 <= hour < 24 and 0 <= minute < 60:
                return hour, minute
        except ValueError:
            continue
    return 1, 30


def _whole(key: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(setting(key, default))))
    except (TypeError, ValueError):
        return default


def config() -> Dict[str, Any]:
    start, end = _clock(setting("night_shift_start", "01:30"), "01:30"), _clock(setting("night_shift_end", "07:30"), "07:30")
    return {"enabled": bool(setting("night_shift_enabled", True)), "start": f"{start[0]:02d}:{start[1]:02d}", "end": f"{end[0]:02d}:{end[1]:02d}",
            "max_pieces": _whole("night_shift_max_pieces", 3, 1, 3), "max_tokens": _whole("night_shift_max_tokens", 2_000_000, 0, 100_000_000),
            "suggestions": bool(setting("night_shift_suggestions", True)), "hosted_models": bool(setting("night_shift_hosted_models", False)),
            "model": str(setting("night_shift_model", "") or "")}


_KEYS = {"enabled": "night_shift_enabled", "start": "night_shift_start", "end": "night_shift_end", "max_pieces": "night_shift_max_pieces",
         "max_tokens": "night_shift_max_tokens", "suggestions": "night_shift_suggestions", "hosted_models": "night_shift_hosted_models",
         "model": "night_shift_model"}


def configure(patch: Dict[str, Any]) -> Dict[str, Any]:
    changes: Dict[str, Any] = {}
    for name, value in patch.items():
        if name not in _KEYS:
            raise ValueError(f"unknown setting {name}")
        if name in ("start", "end"):
            hour, minute = _clock(value, "25:00")
            if f"{hour:02d}:{minute:02d}" != str(value).strip().zfill(5):
                raise ValueError(f"{name} is a time such as 01:30")
            value = f"{hour:02d}:{minute:02d}"
        elif name in ("max_pieces", "max_tokens"):
            value = int(value)
        elif name in ("enabled", "suggestions", "hosted_models"):
            value = value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on", "si", "sí")
        else:
            value = str(value or "").strip()
        changes[_KEYS[name]] = value
    if changes:
        from src.settings import update_settings
        update_settings(changes)
    return config()


def window(now: Optional[float] = None, conf: Optional[Dict[str, Any]] = None) -> Tuple[float, float, bool]:
    """`(start, end, inside)` of the current night, or of the next one."""
    conf, at = conf or config(), datetime.fromtimestamp(now or time.time())
    (sh, sm), (eh, em) = _clock(conf["start"], "01:30"), _clock(conf["end"], "07:30")
    for shift in (-1, 0, 1, 2):
        start = (at + timedelta(days=shift)).replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = start.replace(hour=eh, minute=em)
        if end <= start:
            end = (start + timedelta(days=1)).replace(hour=eh, minute=em)
        if at < end:
            return start.timestamp(), end.timestamp(), start <= at
    raise AssertionError("a window always has a next night")


def day_of(end: float) -> str:
    """A night has the date of its morning."""
    return datetime.fromtimestamp(end).strftime("%Y-%m-%d")


def owners() -> List[str]:
    """Whose night it is: the people of this server that may run work on the machine and have used it lately."""
    from src.owner_identity import auth_disabled
    if auth_disabled():
        return [""]
    try:
        from core.database import Session, get_db_session
        from src.tool_security import owner_is_admin_or_single_user
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
        with get_db_session() as db:
            names = {r[0] for r in db.query(Session.owner).filter(Session.last_message_at >= since).distinct() if r[0]}
        return sorted(n for n in names if owner_is_admin_or_single_user(n))
    except Exception:  # noqa: BLE001
        logger.warning("night: could not read whose night it is", exc_info=True)
        return []


# -- a night ------------------------------------------------------------------------

def _new_piece(owner: str, day: str, cand: Candidate) -> Dict[str, Any]:
    return store.save_piece({
        "id": store.new_id("p_"), "owner": store.owner_key(owner), "day": day, "state": "making", "created": time.time(), "key": cand.key, "source": cand.source,
        "title": cand.title, "source_title": cand.title, "kind": cand.kind, "ref": cand.ref, "missing": cand.missing[:1500], "why": cand.why, "due": cand.due,
        "due_title": cand.due_title, "touched": cand.touched, "mark_id": cand.mark_id, "score": cand.score, "language": cand.language})


async def _one(brain: Brain, owner: str, day: str, cand: Candidate) -> Dict[str, Any]:
    piece = _new_piece(owner, day, cand)
    before = brain.tokens
    try:
        with modelq.task("night-piece", need=modelq.current().get("need") or "night", work=piece["id"], title=cand.title[:80]):
            piece = await make.make(brain, owner, cand, piece)
    except (Stopped, asyncio.CancelledError) as exc:
        piece.update({"state": "interrupted", "reason": getattr(exc, "detail", "") or "se interrumpió"})
        if piece.get("proposal"):
            family.decide_proposal(piece["proposal"]["app"], piece["proposal"]["id"], {"discard": "all"})
        raise
    except Exception as exc:  # noqa: BLE001 - a piece that breaks does not take the night with it
        logger.exception("night: piece %s failed", piece["id"])
        piece.update({"state": "dropped", "reason": f"falló: {exc}"[:300]})
    finally:
        piece["tokens"] = brain.tokens - before
        store.save_piece(piece)
        if cand.mark_id and piece["state"] in ("ready", "dropped", "needs_you"):
            store.set_mark(owner, cand.mark_id, "done" if piece["state"] == "ready" else piece["state"], piece_id=piece["id"], reason=piece.get("reason"))
    return piece


async def run(owner: str, day: str, end: float, *, limit: int = 0, max_tokens: Optional[int] = None) -> Dict[str, Any]:
    with modelq.nobody(), modelq.task("night-choice", need="night"):
        return await _run(owner, day, end, limit=limit, max_tokens=max_tokens)


async def _run(owner: str, day: str, end: float, *, limit: int = 0, max_tokens: Optional[int] = None) -> Dict[str, Any]:
    """Work a night until there are enough good pieces, nothing is left worth it, or it has to stop.

    `day` names the night: its morning's date, or that and the hour when the person started it by hand, so one never takes the place of the other."""
    conf = config()
    night = store.night(owner, day) or {"owner": store.owner_key(owner), "day": day, "started": time.time(), "tokens": 0, "plan": [], "left_out": []}
    night.update({"state": "planning", "ends": end, "waiting_for": "", "reason": "", "started": night.get("started") or time.time(), "limit": limit})
    store.save_night(night)
    date = day[:10]
    await asyncio.to_thread(_let_go, owner)

    def waiting(why: str) -> None:
        night.update({"waiting_for": why})
        store.save_night(night)

    brain = Brain(owner, deadline=end, max_tokens=conf["max_tokens"] if max_tokens is None else max_tokens, spent=night.get("tokens") or 0,
                  still_on=lambda: owner not in _stop, on_wait=waiting)
    limit = limit or conf["max_pieces"]
    try:
        made = await _conversions(brain, owner, date)
        why = brain.usable()
        if why:
            raise Stopped("model", why)
        await brain.clear_way()
        ready = sum(p["created"] >= night["started"] for p in store.pieces(owner, day=date, states=("ready", "kept", "discarded", "continued")))
        plan = await choose.plan(owner, limit=limit, brain=brain)
        night.update({"state": "working", "plan": [c.public() for c in plan["chosen"]], "left_out": plan["left_out"], "failed_sources": plan["failed_sources"],
                      "tokens": brain.tokens})
        store.save_night(night)
        ready -= made                   # what the person had converted does not take the place of the night's own pieces
        for cand in plan["chosen"]:
            if ready >= limit and not cand.mark_id:
                break
            piece = await _one(brain, owner, date, cand)
            ready += piece["state"] == "ready"
            night["tokens"] = brain.tokens
            store.save_night(night)
        ready += made + len(await _visits(brain, owner, date))
        night["state"] = "done" if ready else "empty"
    except Stopped as exc:
        night.update({"state": {"window": "done", "off": _stop.get(owner, "stopped"), "budget": "budget"}.get(exc.reason, "waiting_model"), "reason": exc.detail})
        logger.info("night %s: stopped (%s): %s", day, exc.reason, exc.detail)
    except asyncio.CancelledError:
        night.update({"state": "interrupted"})
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("night %s failed", day)
        night.update({"state": "empty", "reason": str(exc)[:300]})
    finally:
        night.update({"tokens": brain.tokens, "calls": (night.get("calls") or 0) + brain.calls, "model": brain.model or night.get("model") or "", "waiting_for": "",
                      "finished": time.time()})
        store.save_night(night)
    return night


async def _conversions(brain: Brain, owner: str, date: str) -> int:
    """The conversions left for tonight, first: they need no model of ours, and a long one has the whole night."""
    from src.night import convert
    made = 0
    for mark in store.marks(owner, state="queued"):
        if not convert.wanted(mark):
            continue
        await brain.clear_way()
        cand = await asyncio.to_thread(convert.candidate, mark)
        if cand:
            made += (await _one(brain, owner, date, cand))["state"] == "ready"
    return made


def _let_go(owner: str) -> None:
    """What was being made when the server went down: the piece is started again from the beginning, and its proposal goes."""
    for piece in store.pieces(owner, states=("making",)):
        if piece.get("proposal"):
            family.decide_proposal(piece["proposal"]["app"], piece["proposal"]["id"], {"discard": "all"})
        store.save_piece({**piece, "state": "interrupted", "reason": "se interrumpió"})


def _by_hand(night: Dict[str, Any]) -> bool:
    return len(night["day"]) > 10


def _pick_up(owner: str, now: float) -> bool:
    """After a restart: orders for now go back to the queue, a turn started by hand goes on, and one whose hour came is closed."""
    for mark in store.marks(owner, state="making"):
        tries = int(mark.get("tries") or 0) + 1
        store.set_mark(owner, mark["id"], "queued" if tries < 3 else "dropped", tries=tries, reason="" if tries < 3 else "se interrumpió tres veces")
    for night in store.nights(owner, limit=3):
        if night["state"] not in ("planning", "working", "interrupted"):
            continue
        if (night.get("ends") or 0) > now:
            if _by_hand(night):
                _launch(owner, run(owner, night["day"], night["ends"], limit=int(night.get("limit") or 0)))
                return True
        else:
            _let_go(owner)
            made = [p for p in store.pieces(owner, day=night["day"][:10], states=("ready", "kept", "discarded", "continued")) if p["created"] >= (night.get("started") or 0)]
            store.save_night({**night, "state": "done" if made else "empty", "finished": night.get("finished") or night["ends"]})
    return False


async def _visits(brain: Brain, owner: str, day: str) -> List[Dict[str, Any]]:
    """What the test users found and mended tonight (src/test_users), as pieces beside the others."""
    try:
        from src.test_users import night as visits
    except ImportError:
        return []
    try:
        return await visits.work(brain, owner, day) or []
    except (Stopped, asyncio.CancelledError):
        raise
    except Exception:  # noqa: BLE001 - the person's own pieces are already there
        logger.exception("night: the visits failed")
        return []


async def run_now(owner: str, mark: Dict[str, Any]) -> Dict[str, Any]:
    with modelq.nobody(), modelq.task(need="back"):                              # asked for by day, and not waited for in front of the screen
        return await _run_now(owner, mark)


async def _run_now(owner: str, mark: Dict[str, Any]) -> Dict[str, Any]:
    """Make something ordered for now, outside the night."""
    conf = config()
    brain = Brain(owner, deadline=time.time() + NOW_LIMIT_S, max_tokens=conf["max_tokens"], still_on=lambda: owner not in _stop)
    store.set_mark(owner, mark["id"], "making")
    try:
        cand = await asyncio.to_thread(sources.from_mark, owner, mark)
        choose.score(cand)
        piece = await _one(brain, owner, day_of(time.time()), cand)
        if piece["state"] == "ready":
            await asyncio.to_thread(family.emit, "night.piece.ready", {"piece": piece["id"], "title": piece["title"], "kind": piece["kind"]})
            _notify(owner, "night_piece_ready", "Pieza terminada", piece["title"], {"piece": piece["id"]})
        return piece
    except Stopped as exc:
        store.set_mark(owner, mark["id"], "queued", when="tonight", reason=exc.detail)      # it waits for the night
        return {"state": "queued", "reason": exc.detail}
    except Exception as exc:  # noqa: BLE001
        logger.exception("night: order %s failed", mark["id"])
        store.set_mark(owner, mark["id"], "dropped", reason=str(exc)[:300])
        return {"state": "dropped", "reason": str(exc)[:300]}


def _notify(owner: str, kind: str, title: str, body: str, data: Dict[str, Any]) -> None:
    try:
        from src import notifications
        notifications.emit(kind, owner=owner or None, title=title, body=body, data=data)
    except Exception:  # noqa: BLE001
        logger.debug("night: notification not sent", exc_info=True)


def announce(owner: str, night: Dict[str, Any]) -> bool:
    """`night.ready`, once, when there is something to look at."""
    rows = [p for p in store.pieces(owner, day=night["day"][:10], states=("ready", "kept", "continued", "needs_you"))
            if not _by_hand(night) or p["created"] >= (night.get("started") or 0)]
    ready = [p for p in rows if p["state"] == "ready"]
    asked = [p for p in rows if p["state"] == "needs_you" and p.get("mark_id")]
    night["announced"] = time.time()
    store.save_night(night)
    if not ready and not asked:
        return False
    family.emit("night.ready", {"night": night["day"][:10], "count": len(ready), "pieces": [{"id": p["id"], "title": p["title"], "kind": p["kind"]} for p in ready],
                                "questions": [{"id": p["id"], "title": p["title"], "question": p.get("reason")} for p in asked]})
    return True         # no push: the pieces wait on the front page and nothing about them expires


# -- the clock ------------------------------------------------------------------------

def running(owner: str) -> bool:
    task = _running.get(owner)
    return task is not None and not task.done()


def _launch(owner: str, work: Any) -> None:
    _stop.pop(owner, None)
    _running[owner] = asyncio.ensure_future(work)


async def tick(now: Optional[float] = None) -> None:
    now, conf = now or time.time(), config()
    start, end, inside = window(now, conf)
    for owner in await asyncio.to_thread(owners):
        if not running(owner) and _pick_up(owner, now):
            continue
        orders = [m for m in store.marks(owner, state="queued") if m.get("when") == "now"]
        if orders and not running(owner):
            _launch(owner, run_now(owner, orders[0]))
            continue
        if inside and conf["enabled"] and not running(owner):
            night = store.night(owner, day_of(end))
            again = night and night["state"] == "waiting_model" and now - (night.get("finished") or 0) > 600      # the model may come back
            if night is None or again or night["state"] not in (*FINISHED, "waiting_model"):
                _launch(owner, run(owner, day_of(end), end))
                continue
        for night in [] if running(owner) else store.nights(owner, limit=3):
            over = night.get("finished") if _by_hand(night) and night["state"] in FINISHED else night.get("ends")
            if not night.get("announced") and (over or 0) <= now < (over or 0) + 14 * 3600:
                await asyncio.to_thread(announce, owner, night)
        if conf["suggestions"] and not inside and datetime.fromtimestamp(now).hour >= 7:
            await asyncio.to_thread(offers.today, owner, now=now, look=True)


async def loop() -> None:
    await asyncio.sleep(15)
    await asyncio.to_thread(prune)
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("night: the clock failed; it goes on")
        await asyncio.sleep(TICK_S)


def prune() -> int:
    """The files of pieces decided long ago go away; what was kept lives where it was kept."""
    gone, limit = 0, time.time() - store.KEEP_DAYS * 86400
    base = os.path.join(store.root(), "pieces")
    for name in os.listdir(base) if os.path.isdir(base) else []:
        path = os.path.join(base, name)
        if name.startswith("p_") and os.path.getmtime(path) < limit:
            shutil.rmtree(path, ignore_errors=True)
            gone += 1
    return gone


# -- what the routes and the tools use ---------------------------------------------------

_REFS = ("uri", "document_id", "note_id", "assignment_id", "session_id")


def queue(owner: str, body: Dict[str, Any]) -> Dict[str, Any]:
    """Mark something for tonight (or for now): any thing by its `uri`, or a chat, document, note or assignment of Faustus by its id."""
    if body.get("answers"):         # the front page's name for it, which leaves it for the night
        body = {**body, "answer_to": body["answers"], "when": body.get("when") or "tonight"}
    if body.get("answer_to"):
        return _answer(owner, str(body["answer_to"]), str(body.get("instruction") or "").strip(), "tonight" if body.get("when") == "tonight" else "now")
    ref = {k: str(body[k]).strip() for k in _REFS if str(body.get(k) or "").strip()}
    uri = ref.get("uri", "")
    if uri.startswith("hoard://faustus/assignment/"):
        ref = {"assignment_id": uri.rsplit("/", 1)[-1]}
    elif uri and not uri.startswith("hoard://"):
        raise ValueError("uri is a hoard:// address")
    when = "now" if body.get("when") == "now" else "tonight"
    ask = str(body.get("instruction") or body.get("ask") or body.get("note") or "").strip()
    title = str(body.get("title") or "").strip() or _name(owner, ref) or textwrap.shorten(ask, 80, placeholder="…")
    into = body.get("convert") if isinstance(body.get("convert"), dict) else {"to": body["convert"]} if isinstance(body.get("convert"), str) and body["convert"].strip() else {}
    into = {k: into[k] for k in ("to", "route", "args") if into.get(k)}
    if into:
        if not uri:
            raise ValueError("convert needs the uri of the thing")
        from src.night import convert
        way = convert.route_of(uri, into)
        if way is None and family.thing(uri):
            raise ValueError(f"There is no way to turn «{title or uri}» into {into.get('to') or into.get('route')}")
        into = {**into, "to": into.get("to") or (way or {}).get("to"), "label": (way or {}).get("to_label") or {}}
    return _mark(store.add_mark(owner, title=title, ask=ask, ref=ref, source=str(body.get("source") or "person")[:40], when=when, brief={"convert": into} if into else None))


def _name(owner: str, ref: Dict[str, str]) -> str:
    """What the marked thing is called."""
    try:
        if ref.get("document_id"):
            return (sources._document(owner, ref["document_id"]) or {}).get("title") or ""
        if ref.get("uri"):
            return str((family.thing(ref["uri"]) or {}).get("title") or "")
        found = sources._one_note(owner, ref["note_id"]) if ref.get("note_id") else sources._assignment(owner, ref["assignment_id"]) if ref.get("assignment_id") else None
        if found:
            return found.title
        return sources._session(owner, ref["session_id"])[0]["name"] if ref.get("session_id") else ""
    except Exception:  # noqa: BLE001 - the instruction names it then
        logger.debug("night: no name for %s", ref, exc_info=True)
        return ""


def _answer(owner: str, piece_id: str, answer: str, when: str) -> Dict[str, Any]:
    """The person answered what a piece needed: it is made again with that, at once unless they say tonight."""
    piece = store.piece(owner, piece_id)
    if piece is None or piece["state"] != "needs_you":
        raise ValueError("that piece is not waiting for an answer")
    if not answer:
        raise ValueError("instruction is the answer")
    mark = store.add_mark(owner, title=piece["title"], ask=f"{piece['missing']}\n\n{piece.get('reason')}\n{answer}", source="person", when=when,
                          ref={k: v for k, v in piece["ref"].items() if k in _REFS and v})
    store.save_piece({**piece, "state": "answered"})
    return _mark(mark)


def tonight(owner: str, action: str, *, minutes: int = 0, max_pieces: int = 0) -> Dict[str, Any]:
    """`start` a turn now, `stop` the one that is going, `skip` tonight, or `resume` it."""
    now = time.time()
    _start, end, _inside = window(now)
    day = day_of(end)
    going = store.night(owner, day) if running(owner) else None
    if running(owner) and (action == "stop" or action == "skip" and going and going["state"] in ("planning", "working")):
        _stop[owner] = "skipped" if action == "skip" else "stopped"          # the turn that goes on ends within seconds, and says so itself
    elif action in ("skip", "stop"):
        night = store.night(owner, day) or {"owner": store.owner_key(owner), "day": day, "started": None, "tokens": 0, "plan": [], "left_out": [], "ends": end}
        store.save_night({**night, "state": "skipped" if action == "skip" else "stopped"})
    elif action == "resume":
        night = store.night(owner, day)
        if night and night["state"] in ("skipped", "stopped"):
            store.save_night({**night, "state": "planning"})
    elif action == "start":
        if running(owner):
            raise ValueError("a turn is already going")
        until = now + 60 * max(5, min(600, int(minutes or 120)))
        _launch(owner, run(owner, f"{datetime.fromtimestamp(now):%Y-%m-%dT%H%M%S}", until, limit=max(0, min(3, int(max_pieces or 0)))))
    else:
        raise ValueError("action is start, stop, skip or resume")
    return overview(owner)


def overview(owner: str) -> Dict[str, Any]:
    """The plan: settings, when the next night is, what is queued and how the current or last one goes."""
    conf = config()
    start, end, inside = window(conf=conf)
    night = store.night(owner, day_of(end)) or None
    last = store.nights(owner, limit=1)
    making = store.pieces(owner, states=("making",), limit=1)
    return {"ok": True, "settings": conf, "next": {"start": start, "end": end, "day": day_of(end), "inside": inside, "skipped": bool(night and night["state"] == "skipped")},
            "running": running(owner), "night": _night(last[0] if last else None),
            "making": {"id": making[0]["id"], "title": making[0]["title"]} if making and running(owner) else None,
            "queue": [_mark(m) for m in store.marks(owner, state="queued")]}


def _night(night: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not night:
        return None
    keep = ("day", "state", "started", "finished", "ends", "tokens", "model", "reason", "waiting_for", "plan", "left_out", "failed_sources", "announced")
    return {k: night.get(k) for k in keep}


def _mark(mark: Dict[str, Any]) -> Dict[str, Any]:
    """A mark as it is shown: with ``convert``, what the thing is turned into (``to``, and its ``label`` in both languages)."""
    into = (mark.get("brief") or {}).get("convert") or {}
    if not into:
        from src.night import convert
        said = convert.named(mark)
        into = {"label": {"es": said, "en": said}} if said else {}
    return {**{k: mark.get(k) for k in ("id", "title", "ask", "ref", "source", "when", "state", "created", "reason", "piece_id")},
            "convert": {"to": into.get("to") or "", "label": into.get("label") or {}} if into else None}


def deliveries(owner: str, *, day: str = "") -> Dict[str, Any]:
    """What the front page shows: the last night's pieces, older ones nobody decided, questions and the suggestion."""
    conf = config()
    nights = store.nights(owner, limit=14)
    shown_states = ("ready", "kept", "discarded", "continued", "needs_you", "dropped")
    current = day or next((n["day"][:10] for n in nights if store.pieces(owner, day=n["day"][:10], states=shown_states, limit=1)), "") or (nights[0]["day"][:10] if nights else "")
    rows = list(reversed(store.pieces(owner, day=current, states=shown_states))) if current else []
    today_day = day_of(time.time())
    if not day and current != today_day:
        rows += reversed(store.pieces(owner, day=today_day, states=shown_states))
    ids = {p["id"] for p in rows}
    older = [] if day else [p for p in store.pieces(owner, states=("ready",), limit=30) if p["id"] not in ids and time.time() - p["created"] < 10 * 86400]
    night = next((n for n in nights if n["day"][:10] == current), None)
    pieces = [targets.settled(owner, p) for p in [*rows, *older] if p["state"] in ("ready", "kept", "discarded", "continued")]
    return {"ok": True, "night": current or None, "state": "off" if not conf["enabled"] and not rows else "working" if running(owner) else
            (night or {}).get("state") or "none", "ready_at": (night or {}).get("announced") or (night or {}).get("ends"),
            "enabled": conf["enabled"], "window": {"start": conf["start"], "end": conf["end"]},
            "pieces": [{**targets.view(p), "older": p["id"] not in ids} for p in pieces], "waiting": sum(p["state"] == "ready" for p in pieces),
            "questions": [{"id": p["id"], "title": p["title"], "question": p.get("reason"), "mark": p["mark_id"], "thing": targets.view(p)["thing"]} for p in rows
                          if p["state"] == "needs_you" and p.get("mark_id")],
            "not_delivered": [{"id": p["id"], "title": p["title"], "reason": p.get("reason"), "asked": bool(p.get("mark_id")), "mark": p.get("mark_id") or None} for p in rows if p["state"] == "dropped"],
            "suggestion": offers.view(offers.today(owner)) if conf["suggestions"] else None}
