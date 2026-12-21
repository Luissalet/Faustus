"""One suggestion a day: two things of the person that ask for a conversion, with a button to order it.

A recording and a presentation on Friday, a table and a report due on Thursday, an exam and the notes for it. The two
have to belong together (they share the words that name them, or there is only one of each), and there has to be a way
to make the piece. A type dismissed twice is not offered again.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from . import family, sources, store
from .choose import _DAYS_EN, _DAYS_ES

logger = logging.getLogger(__name__)

_PRESENTATION = r"presentaci[oó]n|presentar|expo(?:sici[oó]n|ner)?|charla|ponencia|demo|defensa|pitch|talk|presentation|keynote|webinar"
_REPORT = r"informe|memoria|entrega|trabajo|art[ií]culo|borrador|propuesta|ensayo|tfg|tfm|report|paper|essay|proposal|submission|assignment"
_EXAM = r"examen|parcial|test|prueba|oposici[oó]n|certificaci[oó]n|exam|quiz|certification"
_ANSWER = r"alegaci|recurso|respuesta|responder|contestar|requerimiento|subsana|reclamaci|appeal|reply|response|claim"
_TRIP = r"viaje|vuelo|tren|hotel|escapada|vacaciones|trip|flight|train|holiday"
_MEETING = r"reuni[oó]n|seguimiento|comit[eé]|consejo|sincron|meeting|follow.?up|board|sync"

TYPES: List[Dict[str, Any]] = [
    {"id": "recording_to_deck", "from": ("audio", "video", "meeting"), "event": _PRESENTATION, "kind": "deck", "lonely": True,
     "es": ("Grabaste «{a}» {when_a} y {when_b} tienes «{b}».", "Preparar el borrador"),
     "en": ("You recorded “{a}” {when_a} and “{b}” is {when_b}.", "Prepare the draft"),
     "ask": "Draft of the presentation «{b}» from what was said in the recording «{a}»: the points that matter to that audience, in order, with what to say in each slide."},
    {"id": "notes_to_deck", "from": ("text", "document", "page", "table"), "event": _PRESENTATION, "kind": "deck",
     "es": ("Tienes «{b}» {when_b} y ya hay material en «{a}».", "Preparar las diapositivas"),
     "en": ("“{b}” is {when_b} and there is material in “{a}”.", "Prepare the slides"),
     "ask": "Draft of the presentation «{b}» with what is in «{a}»."},
    {"id": "recording_to_minutes", "from": ("audio", "video", "meeting"), "event": _MEETING, "kind": "document",
     "es": ("«{b}» vuelve a ser {when_b} y de «{a}» no hay acta.", "Escribir el acta"),
     "en": ("“{b}” meets again {when_b} and “{a}” has no minutes.", "Write the minutes"),
     "ask": "Minutes of «{a}» to open «{b}» with: what was agreed, who does what and by when, and what stayed open."},
    {"id": "table_to_report", "from": ("table",), "event": _REPORT, "kind": "document",
     "es": ("«{b}» es {when_b} y los datos están en «{a}».", "Escribir el informe"),
     "en": ("“{b}” is {when_b} and the data is in “{a}”.", "Write the report"),
     "ask": "Draft of «{b}» from the data in «{a}»: what the figures say, with the figures, and what follows from them."},
    {"id": "notes_to_report", "from": ("text", "document", "page", "quote"), "event": _REPORT, "kind": "document",
     "es": ("«{b}» es {when_b} y tienes notas en «{a}».", "Escribir el borrador"),
     "en": ("“{b}” is {when_b} and there are notes in “{a}”.", "Write the draft"),
     "ask": "Draft of «{b}» with what is in «{a}», structured and complete."},
    {"id": "notes_to_study", "from": ("text", "document", "page", "deck"), "event": _EXAM, "kind": "document",
     "es": ("Tienes «{b}» {when_b} y los apuntes están en «{a}».", "Preparar el repaso"),
     "en": ("“{b}” is {when_b} and the notes are in “{a}”.", "Prepare the review"),
     "ask": "Study sheet for «{b}» from «{a}»: what has to be known, explained briefly, and fifteen questions with their answers."},
    {"id": "paper_to_answer", "from": ("document",), "event": _ANSWER, "kind": "document",
     "es": ("El plazo de «{b}» acaba {when_b} y el escrito es «{a}».", "Redactar la respuesta"),
     "en": ("“{b}” is due {when_b} and the paper is “{a}”.", "Draft the answer"),
     "ask": "Draft of the answer to «{a}» for «{b}»: point by point, polite and firm, with the facts and dates of the paper."},
    {"id": "places_to_plan", "from": ("place", "page", "link"), "event": _TRIP, "kind": "document",
     "es": ("«{b}» es {when_b} y guardaste «{a}».", "Preparar el plan"),
     "en": ("“{b}” is {when_b} and you saved “{a}”.", "Prepare the plan"),
     "ask": "Plan for «{b}» with what is in «{a}»: day by day, with times and addresses when they are there."},
]


def _when(ts: float, now: float) -> Tuple[str, str]:
    days = (datetime.fromtimestamp(ts).date() - datetime.fromtimestamp(now).date()).days
    day = datetime.fromtimestamp(ts).weekday()
    if days == 0:
        return "hoy", "today"
    if days == 1:
        return "mañana", "tomorrow"
    if days == -1:
        return "ayer", "yesterday"
    return f"el {_DAYS_ES[day]}", f"on {_DAYS_EN[day]}"


def _things(owner: str, now: float) -> List[Dict[str, Any]]:
    out = []
    for row in family.things(days=10, limit=120):
        touched = family.epoch(row.get("updated")) or 0.0
        if touched and now - touched < 10 * 86400:
            out.append({"title": str(row.get("title") or ""), "type": str(row.get("type") or "").split("/")[0], "uri": row["uri"], "at": touched,
                        "app_name": row.get("app_name") or row.get("app") or ""})
    try:
        from src import meetings
        for m in meetings.list_meetings(owner=owner or None, limit=40):
            at = family.epoch(m.get("created_at") or m.get("date") or m.get("created")) or 0.0
            if at and now - at < 10 * 86400:
                out.append({"title": str(m.get("title") or m.get("name") or m.get("slug") or ""), "type": "meeting", "uri": "", "at": at,
                            "app_name": "Faustus", "meeting": str(m.get("id") or m.get("name") or m.get("slug") or "")})
    except Exception:  # noqa: BLE001
        logger.debug("night: meetings unavailable", exc_info=True)
    return [t for t in out if t["title"].strip()]


def _barred(owner: str) -> Tuple[set, set]:
    """Types dismissed twice, and pairs already offered."""
    past = store.offers(owner, limit=1000)
    dismissed: Dict[str, int] = {}
    for o in past:
        if o["state"] == "dismissed":
            dismissed[o["type"]] = dismissed.get(o["type"], 0) + 1
    return {t for t, n in dismissed.items() if n >= 2}, {o["pair"] for o in past if o.get("pair")}


def find(owner: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The best pair of today, or None."""
    now = now or time.time()
    coming = [e for e in sources.calendar(owner) if now - 3600 < e["due"] < now + 8 * 86400 and e.get("title")]
    if not coming:
        return None
    things = _things(owner, now)
    types_out, pairs = _barred(owner)
    best: Optional[Tuple[float, Dict[str, Any]]] = None
    for rule in TYPES:
        if rule["id"] in types_out:
            continue
        events = [e for e in coming if re.search(rf"\b(?:{rule['event']})", e["title"], re.I)
                  or (rule["event"] == _EXAM and e.get("kind") == "exam")]
        material = [t for t in things if t["type"] in rule["from"]]
        for event in events:
            named = sources.words(event["title"])
            for thing in material:
                pair = f"{rule['id']}|{thing['uri'] or thing.get('meeting')}|{event.get('id') or event['title']}"
                if pair in pairs or thing["uri"] and thing["uri"] == event.get("url"):
                    continue
                shared = len(named & sources.words(thing["title"]))
                alone = rule.get("lonely") and len(events) == 1 and len(material) == 1 and now - thing["at"] < 4 * 86400
                if not shared and not alone:
                    continue
                days = max(0.0, (event["due"] - now) / 86400)
                points = 30 * min(shared, 2) + (10 if alone else 0) + 14 - 2 * days + max(0.0, 8 - (now - thing["at"]) / 86400)
                if best is None or points > best[0]:
                    best = (points, _offer(owner, rule, thing, event, pair, now))
    return best[1] if best else None


def _offer(owner: str, rule: Dict[str, Any], thing: Dict[str, Any], event: Dict[str, Any], pair: str, now: float) -> Dict[str, Any]:
    (wa_es, wa_en), (wb_es, wb_en) = _when(thing["at"], now), _when(event["due"], now)
    es, do_es = rule["es"]
    en, do_en = rule["en"]
    a, b = thing["title"][:90], str(event["title"])[:90]
    return {"id": store.new_id("o_"), "owner": store.owner_key(owner), "day": datetime.fromtimestamp(now).strftime("%Y-%m-%d"), "type": rule["id"],
            "state": "open", "created": now, "pair": pair, "kind": rule["kind"],
            "text": {"es": es.format(a=a, b=b, when_a=wa_es, when_b=wb_es), "en": en.format(a=a, b=b, when_a=wa_en, when_b=wb_en)},
            "action": {"es": do_es, "en": do_en},
            "things": [{"title": a, "uri": thing["uri"] or None, "app_name": thing["app_name"], "at": thing["at"], "meeting": thing.get("meeting")},
                       {"title": b, "uri": event.get("url") if str(event.get("url") or "").startswith("hoard://") else None,
                        "app_name": event.get("app_name") or event.get("app") or "", "at": event["due"]}],
            "ask": rule["ask"].format(a=a, b=b), "due": event["due"], "due_title": b}


LOOK_AGAIN_S = 2 * 3600


def today(owner: str, *, now: Optional[float] = None, look: bool = False) -> Optional[Dict[str, Any]]:
    """Today's suggestion: one, the same until it is ordered or dismissed. With `look` it is searched for, again every
    two hours while there is none."""
    now = now or time.time()
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    rows = store.offers(owner, day=day)
    seen = next((r for r in rows if r["state"] != "none"), None)
    if seen is None and look and (not rows or now - rows[0]["created"] > LOOK_AGAIN_S):
        seen = find(owner, now)
        store.save_offer(seen or {"id": f"none_{store.owner_key(owner)}_{day}", "owner": store.owner_key(owner), "day": day, "type": "none", "state": "none", "created": now})
    return seen


def view(offer: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not offer or offer["state"] not in ("open", "ordered"):
        return None
    return {k: offer.get(k) for k in ("id", "type", "state", "text", "action", "things", "kind", "due", "mark_id")}


def dismiss(owner: str, offer_id: str) -> Optional[Dict[str, Any]]:
    offer = store.offer(owner, offer_id)
    if offer is None or offer["state"] not in ("open", "dismissed"):
        return None
    offer.update({"state": "dismissed", "decided": time.time()})
    return store.save_offer(offer)


def order(owner: str, offer_id: str, *, when: str = "now") -> Optional[Dict[str, Any]]:
    """Order the piece: it goes to the night's queue, or is made right away."""
    offer = store.offer(owner, offer_id)
    if offer is None or offer["state"] != "open":
        return None
    first = offer["things"][0]          # the material; the other one is the date it is for
    brief: Dict[str, Any] = {"kind": offer["kind"], "ask": offer["ask"], "due": offer["due"], "due_title": offer["due_title"], "materials": []}
    if first.get("meeting"):
        from src import meetings
        found = meetings.get_meeting(first["meeting"], owner=owner or None) or {}
        brief["text"] = str(found.get("markdown") or "")[:200_000]
    mark = store.add_mark(owner, title=offer["due_title"], ask=offer["ask"], ref={"uri": first["uri"]} if first.get("uri") else {}, source="offer",
                          when=when, brief=brief)
    offer.update({"state": "ordered", "decided": time.time(), "mark_id": mark["id"]})
    store.save_offer(offer)
    return {"offer": offer, "mark": mark}
