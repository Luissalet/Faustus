"""What the person asked to see first is never written straight into their things.

«Déjame los cambios propuestos» is kept by the app: a proposal is opened and the writes of that conversation wait in it. Two
things break the promise, and neither of them shows in the answer: a connector that does not say which conversation is
calling, so the app writes at once, and an app without proposals, where there is nowhere to wait. Every call of a connector
goes through :func:`refusal` first and :func:`note` after (`MCPManager.call_tool`), so neither depends on each app.

A call is refused before it leaves, with what to do instead, in three cases:

* the person asked for proposed changes and no proposal has been opened yet in this turn;
* there is an open proposal whose app did not hear which conversation opened it: what is written there would not wait;
* the proposal about that same thing has already been handed over.

Reading, the proposal tools themselves and everything in a turn where nobody asked for proposals go through untouched."""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional

MAX_TALKS = 400
_THINGS = r"(?:cambios?|correccion(?:es)?|arreglos?|mejoras?|retoques?|ediciones|edicion|erratas)"
_CHANGES = r"(?:changes?|corrections?|edits?|fix(?:es)?|improvements?|typos)"
#: Without accents and in lower case. A commercial proposal, or somebody proposing a date, is not one of these.
_ASKED_RE = re.compile(rf"""
    \b(?:deja|pon|prepara|haz|pasa|manda)(?:me|nos)?(?:lo|la|los|las)?\b [^.?!\n]{{0,70}} \b(?:propuest[oa]s\b | (?:como|en|con\ una|en\ una)\ propuestas?\b)
  | \bpropon(?:me|nos)?(?:lo|la|los|las)\b
  | \bpropon(?:me|nos)?\s+(?:\w+\s+){{0,3}}?{_THINGS}\b
  | \bsugiere(?:me|nos)?\b [^.?!\n]{{0,60}} \bsin\ (?:tocar|cambiar)
  | \bpropose\b [^.?!\n]{{0,30}} \b(?:{_CHANGES}|it|them)\b
  | \bleave\b [^.?!\n]{{0,60}} \b(?:proposed\b | as\ (?:a\ )?(?:proposals?|suggestions?)\b)
  | \b{_CHANGES}\ as\ (?:a\ )?(?:proposals?|suggestions?)\b
  | \bsuggest\b [^.?!\n]{{0,60}} \bwithout\ (?:touching|changing)
""", re.X)
#: «Déjame la carta como propuesta comercial»: the thing itself is a proposal.
_BUSINESS_RE = re.compile(r"\bpropuestas?\s+(?:comercial(?:es)?|economicas?|de\s+(?:venta|servicios|colaboracion|presupuesto))\b")
_GO_ON_RE = re.compile(r"^\W*(?:sigue|continua|continue|keep going|go on)\b[^.?!\n]{0,20}\W*$")


@dataclass
class _Talk:
    asked: bool = False                                          # in this turn the person asked for proposed changes
    opened: bool = False                                         # and a proposal has been opened in it
    loose: Dict[str, str] = field(default_factory=dict)          # app -> open proposal that it does not tie to this conversation
    tied: Dict[str, str] = field(default_factory=dict)           # app -> open proposal that takes the writes of this conversation
    through: Dict[str, str] = field(default_factory=dict)        # app -> connector by which that one was opened
    about: Dict[str, str] = field(default_factory=dict)          # proposal -> the id of the thing it is about
    handed: Dict[str, set] = field(default_factory=dict)         # app -> ids of the things whose proposal was handed over in this turn


_talks: "OrderedDict[str, _Talk]" = OrderedDict()
_lock = threading.Lock()


def _plain(text: Any) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "").lower())
    return " ".join("".join(c for c in folded if not unicodedata.combining(c)).split(" "))


def asked_for_proposals(request: Any) -> bool:
    """Whether the person asks to be left the changes as proposals."""
    text = _plain(request)[:6000]
    return bool(_ASKED_RE.search(_BUSINESS_RE.sub(" ", text)))


def _talk(conversation: str) -> _Talk:
    with _lock:
        talk = _talks.setdefault(conversation, _Talk())
        _talks.move_to_end(conversation)
        while len(_talks) > MAX_TALKS:
            _talks.popitem(last=False)
        return talk


def turn(conversation: Any, request: Any) -> None:
    """A turn of this conversation starts with these words of the person. A proposal left open in it is still open."""
    if not conversation:
        return
    talk = _talk(str(conversation))
    if _GO_ON_RE.match(_plain(request)):
        return
    talk.asked, talk.opened = asked_for_proposals(request), False
    talk.handed.clear()


_READS = frozenset("get list search find read show view status info check validate preview estimate compare stats history query count".split())
_WRITES = frozenset("save create add update delete set remove edit move rename import publish send accept apply decide merge write log attach detach".split())


def sounds_like_reading(tool: Mapping[str, Any]) -> bool:
    """Whether a tool whose server does not say if it writes only reads, going by all the words of its name."""
    hints = tool.get("annotations")
    said = hints.get("readOnlyHint") if isinstance(hints, dict) else getattr(hints, "readOnlyHint", None)
    words = set(re.split(r"[^a-z]+", str(tool.get("name") or "").lower()))
    return said is None and bool(words & _READS) and not words & _WRITES


def _proposal_tool(tool: str) -> bool:
    return tool.startswith("proposal_") or tool.startswith("hub_proposal") or tool in ("skill_read", "skills_list")


def _no(message: str) -> Dict[str, Any]:
    return {"error": message + " Nothing has been changed.", "error_code": "PROPOSAL_FIRST", "status": "failed",
            "effect_not_dispatched": True, "exit_code": 1}


def refusal(conversation: Any, app: str, tool: str, arguments: Mapping[str, Any], *, through: str, reads: bool, proposes: bool, name: str) -> Optional[Dict[str, Any]]:
    """The answer to a call that would write now what the person asked to see first, or None when it can go.

    ``through``: the connector of the call. ``reads``: the tool only reads. ``proposes``: that connector offers the proposal
    tools. ``name``: how the app is called."""
    if not conversation or reads or _proposal_tool(tool):
        return None
    with _lock:
        talk = _talks.get(str(conversation))
    if talk is None:
        return None
    if app in talk.tied and talk.through.get(app) != through and not proposes:
        return _no(f"The open proposal {talk.tied[app]} would not take this: this connector of {name} does not say which conversation is "
                   "writing. Make the call the same way the proposal was opened, or put the change in it with `proposal_add`.")
    if app in talk.loose:
        return _no(f"The open proposal {talk.loose[app]} would not take this: {name} does not know which conversation is writing. "
                   "Put the change in it with `proposal_add`, or hand it over first with `proposal_ready`.")
    if not talk.asked:
        return None
    if not talk.opened:
        if proposes:
            return _no("The person asked to see the changes before they are made, and this would make them now. Open a proposal with "
                       f"`proposal_open` of {name} (the thing's address and what was asked) and repeat the call: it waits there.")
        return _no(f"The person asked to see the changes before they are made, and {name} has no proposals where they can wait. "
                   "Say in the answer what you would change, and make it when they agree.")
    given = json.dumps(dict(arguments or {}), ensure_ascii=False, default=str)
    if app not in talk.tied and any(ident and ident in given for ident in talk.handed.get(app, ())):
        return _no("The proposal about this has already been handed over, and this would change the original. "
                   "Open another one with `proposal_open` for what is missing.")
    return None


def _answer(result: Any) -> Dict[str, Any]:
    if not isinstance(result, dict) or result.get("exit_code"):
        return {}
    said = result.get("structured_content")
    if not isinstance(said, dict):
        try:
            said = json.loads(result.get("stdout") or "")
        except (TypeError, ValueError, RecursionError):
            return {}
    inner = said.get("result") if isinstance(said, dict) and isinstance(said.get("result"), dict) else said
    return inner if isinstance(inner, dict) else {}


def note(conversation: Any, app: str, tool: str, result: Any, *, through: str, reads: bool, name: str) -> None:
    """What an answer says about the proposals of this conversation. Marks a write that an open proposal should have taken."""
    if not conversation:
        return
    said = _answer(result)
    if tool == "proposal_open" and said.get("id"):
        talk, proposal = _talk(str(conversation)), str(said["id"])
        talk.opened = True
        talk.about[proposal] = str(said.get("uri") or "").split("#")[0].rsplit("/", 1)[-1]
        mine = str(said.get("session") or "") == str(conversation)
        (talk.tied if mine else talk.loose)[app] = proposal
        (talk.loose if mine else talk.tied).pop(app, None)
        talk.through[app] = through
        return
    with _lock:
        talk = _talks.get(str(conversation))
    if talk is None:
        return
    if tool == "proposal_ready" and said:
        proposal = talk.tied.pop(app, "") or talk.loose.pop(app, "")
        if proposal:
            talk.handed.setdefault(app, set()).add(talk.about.pop(proposal, ""))
        return
    if app in talk.tied and said and not reads and not _proposal_tool(tool) and "proposal" not in said:
        result["not_in_the_proposal"] = (f"{name} made this change at once: it is not in proposal {talk.tied[app]}. "
                                         "Tell the person, or take it back with the app's undo.")


def forget(conversation: Any = None) -> None:
    """Drop what is known of one conversation, or of all."""
    with _lock:
        _talks.clear() if conversation is None else _talks.pop(str(conversation), None)
