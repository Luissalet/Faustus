"""Which procedure a request asks for, if any.

A request that reads as one of a procedure's phrases, with believable values in its holes, runs it. One that only resembles it
is left to the model, with the procedure offered as a tool. What decides to run one is always its words; the meaning (the
tool router's encoder, when there is one) only serves to offer it when no word matched.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from src.hoard_link.text import fold as fold_keep
from src.procedures import store
from src.procedures.program import ProcedureError, Unresolved, fold, inputs_for, number, spoken_day
from src.procedures.trace import STOP, request_text

_HOLE = re.compile(r"\{(\w+)\}")
_COURTESY = r"(?:(?:oye|hola|por favor|porfa|venga|please|hey|hi|faustus)\W+)*"
_THANKS = r"(?:\W+(?:por favor|porfa|gracias|please|thanks|thank you))*"
_BY_NAME = re.compile(r"^\W*(?:ejecuta|lanza|corre|haz|usa|run|launch|start|use)\s+(?:el procedimiento\s+|the procedure\s+|procedure\s+)?(.+?)\W*$", re.I | re.S)
_ABOUT = re.compile(r"\b(?:haz(?:me|lo)?|hacer|repite|repiteme|repetir|do|repeat)\s+(?:otra vez\s+|again\s+)?(?:lo\s+(?:mismo\s+)?(?:de|del|con)|the|that)\s+(.+)", re.S)
_PLURAL = re.compile(r"(?<=[lrndzj])es$|(?<=[aeiou])s$")
_JOINS = re.compile(r"[;\n]|\b(?:y luego|y despues|y manda|y envia|y dime|and then|then|pero|but|ademas|also)\b")


#: What is said about something instead of naming it. A procedure that writes does not take it for a value.
_CLAUSE = re.compile(r"\b(?:que|si|no|cuando|como|porque|pero|that|if|not|when|because)\b")


@dataclass
class Match:
    proc: Dict[str, Any]
    inputs: Dict[str, Any] = field(default_factory=dict)
    sure: bool = False
    score: float = 0.0
    why: str = ""


def _pattern(phrase: str) -> "re.Pattern[str]":
    parts, last = [], 0
    for hole in _HOLE.finditer(phrase):
        parts += [re.escape(w) for w in re.findall(r"\w+", fold_keep(phrase[last:hole.start()]))] + [f"(?P<{hole.group(1)}>\\S.*?)"]
        last = hole.end()
    parts += [re.escape(w) for w in re.findall(r"\w+", fold_keep(phrase[last:]))]
    return re.compile(r"^\W*" + _COURTESY + r"\W+".join(parts) + _THANKS + r"\W*$", re.S)


def _literal_words(phrase: str) -> List[str]:
    return re.findall(r"\w+", fold(_HOLE.sub(" ", phrase)))


def _believable(param: Mapping[str, Any], value: str, examples: Sequence[str], writes: bool = False) -> str:
    """"" when the value can stand in this hole, otherwise what is odd about it."""
    kind, words = param["type"], len(value.split())
    if kind == "number":
        return "" if number(value) is not None else f"'{value[:40]}' is not a number"
    if kind == "url":
        return "" if re.fullmatch(r"https?://\S+", value) else f"'{value[:40]}' is not an address"
    if kind == "date":
        try:
            spoken_day(value)
            return ""
        except (Unresolved, ValueError):
            return f"'{value[:40]}' is not a date"
    if kind == "choice" and param.get("choices"):
        return "" if any(fold(c) == fold(value) for c in param["choices"]) else f"'{value[:40]}' is not one of the choices"
    longest = max((len(str(e).split()) for e in examples if e), default=3)
    if words > longest + 4 or len(value) > 200:
        return f"'{value[:40]}…' is longer than what it was learned from"
    if writes and _CLAUSE.search(fold(value)) and not any(_CLAUSE.search(fold(e)) for e in examples):
        return "it is a sentence, not a value"
    if _JOINS.search(fold(value)) and not any(_JOINS.search(fold(e)) for e in examples):
        return "it asks for something else as well"
    return ""


def _read(proc: Mapping[str, Any], phrase: str, request: str) -> Optional[Tuple[Dict[str, Any], str]]:
    hit = _pattern(phrase).match(fold_keep(request))
    if not hit:
        return None
    values = {name: request[hit.start(name):hit.end(name)].strip(" ,;:¿?¡!.\"'«»“”") for name in hit.groupdict()}
    if not all(values.values()):
        return None
    odd = next((w for p in proc["params"] if p["name"] in values
                for w in [_believable(p, values[p["name"]], [p.get("example")], any(s["effect"] != "read" for s in proc["steps"]))] if w), "")
    try:
        return inputs_for(proc, values), odd
    except ProcedureError as exc:
        return values, str(exc)


def reads(proc: Mapping[str, Any], phrase: str, request: str) -> Optional[Dict[str, Any]]:
    """The inputs of a request that is this phrase with believable values in its holes."""
    got = _read(proc, phrase, request) if _literal_words(phrase) else None
    return got[0] if got and not got[1] else None


def _named(proc: Mapping[str, Any], said: str) -> Optional[Match]:
    """"run <name> with city=Murcia, day=tomorrow"."""
    name, text = fold(proc["name"]), fold_keep(said)
    head = re.match(r"\W*" + r"\W+".join(re.escape(w) for w in re.findall(r"\w+", name)) + r"(?!\w)\W*", text)
    if not head:
        return None
    rest, given = said[head.end():].strip(), {}
    rest = re.sub(r"^(?:con|with|para|for)\s+", "", rest, flags=re.I)
    if rest:
        names = "|".join(re.escape(p["name"]) for p in proc["params"]) or "$^"
        spots = list(re.finditer(rf"\b({names})\s*[=:]\s*", rest, re.I))
        for spot, following in zip(spots, [*spots[1:], None]):
            given[next(p["name"] for p in proc["params"] if fold(p["name"]) == fold(spot.group(1)))] = \
                re.sub(r"[\s,;]+(?:y|and)?\s*$", "", rest[spot.end():following.start() if following else len(rest)]).strip(" \"'«»“”")
        if not spots and len(proc["params"]) == 1:
            given[proc["params"][0]["name"]] = rest.strip(" \"'«»“”")
        elif not spots:
            return Match(dict(proc), {}, False, 1.0, "the values are not named")
    try:
        return Match(dict(proc), inputs_for(proc, given), True, 2.0)
    except ProcedureError as exc:
        return Match(dict(proc), given, False, 1.0, str(exc))


#: From this likeness on, a request in other words is close enough to offer the procedure.
SAME_MEANING = 0.8


def _by_meaning(active: Sequence[Mapping[str, Any]], request: str) -> List[Match]:
    """The procedure a request means without sharing its words («lava lo blanco» for «pon la lavadora de {carga}»).
    It is only offered: running one takes its phrase."""
    rows = []
    for proc in active:
        said = {p["name"]: str(p.get("example") or p["name"]) for p in proc.get("params") or []}
        for phrase in list(proc["phrases"])[:8] or [proc["name"]]:
            rows.append((proc, _HOLE.sub(lambda hole: said.get(hole.group(1), hole.group(1)), phrase)))
    try:
        from src import tool_router
        near = tool_router.alike(request, [phrase for _, phrase in rows])
    except Exception:  # noqa: BLE001 - the words already had their say
        near = None
    if near is None:
        return []
    best: Dict[str, Match] = {}
    for (proc, _phrase), likeness in zip(rows, near):
        if likeness >= SAME_MEANING and likeness > getattr(best.get(proc["id"]), "score", 0.0):
            best[proc["id"]] = Match(dict(proc), {}, False, float(likeness), "means the same in other words")
    return sorted(best.values(), key=lambda m: -m.score)[:1]


def find(owner: str, request: str) -> List[Match]:
    """One sure match, or up to two procedures worth offering, or nothing."""
    request = request_text(request)
    if not request or len(request) > 4000:
        return []
    every = [p for p in store.every(owner) if p["status"] != "disabled"]
    if not every:
        return []
    by_name = _BY_NAME.match(request)
    for said in ([by_name.group(1)] if by_name else []) + [request]:
        for proc in sorted(every, key=lambda p: -len(p["name"])):
            if said is request and fold(request) != fold(proc["name"]):
                continue
            if hit := _named(proc, said):
                return [hit]
    active, sure, offers = [p for p in every if p["status"] == "active"], [], []
    words: Set[str] = {w for w in re.findall(r"\w+", fold(request)) if w not in STOP}
    for proc in active:
        best: Optional[Match] = None
        for phrase in proc["phrases"]:
            literal = _literal_words(phrase)
            got = _read(proc, phrase, request)
            if got and literal:
                inputs, odd = got
                hit = Match(proc, inputs, not odd, 1 + len(literal), odd)
            else:
                content = {w for w in literal if w not in STOP}
                shared = content & words
                if not content or not (shared == content or (len(shared) >= 2 and len(shared) >= 0.6 * len(content))):
                    continue
                hit = Match(proc, {}, False, len(shared) / len(content), "worded in another way")
            if best is None or (hit.sure, hit.score) > (best.sure, best.score):
                best = hit
        if best:
            (sure if best.sure else offers).append(best)
    if sure:
        sure.sort(key=lambda m: -m.score)
        if len(sure) == 1 or sure[0].score > sure[1].score:
            return sure[:1]
        return [Match(m.proc, m.inputs, False, m.score, "more than one procedure fits") for m in sure[:2]]
    if not offers and (about := _ABOUT.search(fold(request))):      # "haz lo de las facturas con esta otra"
        said = {_PLURAL.sub("", w) for w in re.findall(r"\w+", re.split(r"\b(?:con|with|para|for)\b", about.group(1))[0]) if w not in STOP}
        for proc in active:
            shared = said & {_PLURAL.sub("", w) for phrase in [proc["name"], *proc["phrases"]] for w in _literal_words(phrase) if w not in STOP}
            if shared:
                offers.append(Match(proc, {}, False, len(shared) / 10, "asked for by what it is about"))
    return sorted(offers, key=lambda m: -m.score)[:2] or _by_meaning(active, request)
