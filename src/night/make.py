"""Making one piece: brief, draft, own checks, a fresh reread against the brief, corrections.

The piece never touches what the person has. A text that already exists gets a list of changes; a new one is a file of
its own; a thing of an app gets a proposal the app keeps apart (`X-Hoard-Mode: propose`). What does not pass its checks
after :data:`ROUNDS` corrections is dropped: two good pieces are worth more than three.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from . import checks, edits, family, gaps, sources, store
from .brain import Brain
from .sources import Candidate

logger = logging.getLogger(__name__)

ROUNDS = 3
EXT = {"markdown": "md", "text": "txt", "plain": "txt", "python": "py", "javascript": "js", "typescript": "ts", "deck": "md", "yaml": "yml"}

_RULES = """- Use only the names, figures, dates, quotes and sources that are in the material. What is not there is left out or said without it; never invent it,
  never leave a placeholder, a bracket to fill or a note to the author.
- Write in the language of the material, in the voice of what is already written.
- Plain, concrete sentences. No filler, no slogans, no introduction about what the text is going to do, no closing offer of help."""

_BRIEF = """Someone left this half done. It will be finished overnight and shown to them in the morning to keep or discard.
Read the material and write the brief as one JSON object:
{"title": "title of the finished piece",
 "form": "document" | "reply" | "deck" | "csv" | "html" | "python" | "javascript",
 "aim": "what the finished piece must achieve, one sentence",
 "requirements": ["3 to 8 things a reader can verify in the piece, each one concrete"],
 "words": approximate length in words,
 "summary": "one sentence for the person saying what they get, without praising it",
 "needs_person": "" or "the one thing without which it cannot be finished"}
- form is "reply" only when what was left is a short answer, "deck" only when slides are asked for.
- The requirements come from what the person asked and from what the material shows is missing. Do not add extras.
- title, aim, requirements and summary are in the language of the material.
- needs_person stays empty when a good version can be written with what there is.
"""

_DRAFT = "You finish work someone left half done. Rules:\n" + _RULES + """
- Give the whole piece, ready to use, between <piece> and </piece>. Nothing outside those tags.
- A document starts with its title as "# …" and uses "## …" for its sections when it has several.
- A deck is Markdown: "# …" for the cover and "## …" for each slide, at most 6 short points each, and a last line "Notas: …" (or "Notes: …") with what to say."""

_CHANGES = "You finish a text someone left half done. Rules:\n" + _RULES + """
- Do not rewrite the text. Answer only with the changes, each one like this:
<change>
<where>gap 2</where>
<text>what goes in that place</text>
<why>a few words</why>
</change>
- <where> is "gap N" for a marked gap, "after: <a line of the text, copied exactly>", "before: <a line, copied exactly>", "replace: <a passage, copied exactly>" or "end".
- Fill every marked gap. The text of a gap replaces what is between its marks; do not repeat the heading or the words around it.
- Match the length and level of detail of the sections that are already written."""

_REREAD = """You check a finished piece before it is shown to the person who will use it. You did not write it. Compare it with the brief and the material.
Answer with one JSON object:
{"requirements": [{"n": 1, "met": true|false, "quote": "a short passage of the piece, copied exactly, that proves it", "problem": "what is missing, if not met"}],
 "invented": [{"quote": "passage copied exactly", "why": "which name, figure, date or fact is not in the material"}],
 "wrong": [{"quote": "passage copied exactly", "why": "contradiction with the material, an error, or a sentence that does not make sense"}],
 "verdict": "deliver" | "correct"}
- Opinions, wording and general knowledge everybody has are not invented facts. Results worked out from the material are not invented.
- Say "deliver" only when every requirement is met and nothing is invented or wrong."""


def _due(cand: Candidate) -> str:
    return f"\nIt is due {datetime.fromtimestamp(cand.due):%Y-%m-%d}" + (f" ({cand.due_title})" if cand.due_title else "") if cand.due else ""


def _lessons(owner: str, cand: Candidate) -> str:
    """What the person said when discarding pieces, the nearest ones first."""
    said = [x for x in store.lessons(owner) if x["verdict"] == "discarded" and x.get("why")]
    said.sort(key=lambda x: (x["kind"] != cand.kind, -x["created"]))
    return "\nThe person discarded earlier pieces saying: " + "; ".join(f"«{x['why']}»" for x in said[:5]) if said else ""


def _usual(cand: Candidate, piece_id: str) -> str:
    """What the person keeps and discards in documents and replies, learned from earlier decisions; an app says it itself when the
    proposal is opened."""
    from src import family_taste
    if cand.ref.get("uri"):
        return ""
    kind = "document" if cand.ref.get("document_id") or cand.kind not in ("reply", "deck", "csv") else cand.kind
    return family_taste.brief(f"hoard://faustus/{kind}/{cand.ref.get('document_id') or piece_id}", proposal=f"faustus:{piece_id}")


async def brief(brain: Brain, owner: str, cand: Candidate) -> Dict[str, Any]:
    extra = f"\nWhat kind of piece is wanted: {cand.brief['ask']}" if cand.brief.get("ask") else ""
    form = f"\nThe form is fixed: {cand.kind}." if cand.kind == "deck" else ""
    exists = "\nThe text exists already and only what is missing will be written." if cand.base else ""
    if cand.base and cand.mark_id:
        exists = ('\nThe thing exists already. Add "goes" to the object: "into" when what was asked changes, corrects or completes that same thing, "apart" when it '
                  "asks for another piece made from it (slides, a letter, a summary, a translation, an answer).")
    data = await brain.ask_json(_BRIEF, f"Title: {cand.title}\nWhat was left to do: {cand.missing}{extra}{_due(cand)}{form}{exists}{_lessons(owner, cand)}\n\n"
                                        f"MATERIAL\n{sources.clip(cand.material, sources.MATERIAL_LIMIT)}", max_tokens=2500)
    wants = [str(r).strip()[:400] for r in data.get("requirements") or [] if str(r).strip()][:8]
    try:
        length = max(0, min(20_000, int(float(data.get("words") or 0))))
    except (TypeError, ValueError):
        length = 0
    form = str(data.get("form") or "document").lower()
    if cand.kind == "deck":
        form = "deck"
    return {"title": str(data.get("title") or cand.title).strip()[:160], "form": form if form in ("reply", "deck", "csv", "html", "python", "javascript") else "document",
            "aim": str(data.get("aim") or cand.missing).strip()[:600], "requirements": wants, "words": length,
            "apart": bool(cand.base and cand.mark_id) and (str(data.get("goes") or "").lower() == "apart" or form == "deck" and cand.ref.get("type") != "deck"),
            "summary": str(data.get("summary") or "").strip()[:400], "needs_person": str(data.get("needs_person") or "").strip()[:400]}


def _brief_text(b: Dict[str, Any]) -> str:
    return (f"Title: {b['title']}\nAim: {b['aim']}\n" + (f"Length: about {b['words']} words\n" if b["words"] else "")
            + "Requirements:\n" + "\n".join(f"{i}. {r}" for i, r in enumerate(b["requirements"], 1)) + (f"\n\n{b['usual']}" if b.get("usual") else ""))


async def _whole(brain: Brain, system: str, user: str) -> str:
    """A piece between tags, asked to go on when the answer was cut before the end."""
    text = await brain.ask(system, user, max_tokens=16_000)
    body = text.split("<piece>", 1)[-1]
    for _ in range(4):
        if "</piece>" in body or "<piece>" not in text:
            break
        more = await brain.ask(system, "Go on exactly where it stops, without repeating anything, and end with </piece>.", max_tokens=16_000,
                               history=[{"role": "user", "content": user}, {"role": "assistant", "content": "<piece>" + body}])
        body += more.split("<piece>", 1)[-1]
    return re.sub(r"\A```\w*\n(.*)\n```\Z", r"\1", body.split("</piece>", 1)[0].strip(), flags=re.S) + "\n"


def _squash(text: str) -> str:
    return re.sub(r"[\s*_`#>]+", " ", text or "").strip().lower()


async def reread(brain: Brain, b: Dict[str, Any], material: str, piece: str, suspects: List[str]) -> Tuple[Dict[str, Any], List[str]]:
    """The check row and what has to be corrected. What the reader quotes has to be in the piece, or it does not count."""
    odd = "\nThese figures and names were not found in the material; decide for each whether it is invented: " + ", ".join(suspects) if suspects else ""
    data = await brain.ask_json(_REREAD, f"BRIEF\n{_brief_text(b)}{odd}\n\nMATERIAL\n{sources.clip(material, 40_000)}\n\nPIECE\n{sources.clip(piece, 60_000)}",
                                max_tokens=3000)
    if not data:
        return checks.row("reread", None, "no se pudo releer contra el encargo", "it could not be reread against the brief"), []
    flat, wrong, proved = _squash(piece), [], 0
    answered = {}
    for item in data.get("requirements") or []:
        if isinstance(item, dict):
            try:
                answered[int(item.get("n"))] = item
            except (TypeError, ValueError):
                continue
    for n, text in enumerate(b["requirements"], 1):
        item = answered.get(n) or {}
        if item.get("met") is not True:
            wrong.append(f"Not met: {text}" + (f" ({item['problem']})" if item.get("problem") else ""))
        elif _squash(str(item.get("quote"))).strip("… .") and _squash(str(item.get("quote"))).strip("… .") in flat:
            proved += 1
    for key, label in (("invented", "Not in the material"), ("wrong", "Wrong")):
        for item in data.get(key) or []:
            if isinstance(item, dict) and _squash(str(item.get("quote"))).strip("… .") in flat and str(item.get("quote") or "").strip():
                wrong.append(f"{label}: «{str(item['quote'])[:200]}» ({str(item.get('why') or '')[:200]})")
    total = len(b["requirements"])
    if not wrong and total and proved * 2 < total:
        wrong.append("Fewer than half of the requirements could be shown with a passage of the piece")
    return checks.row("reread", not wrong, f"cumple {total - sum(w.startswith('Not met') for w in wrong)} de {total} puntos del encargo",
                      f"it meets {total - sum(w.startswith('Not met') for w in wrong)} of {total} points of the brief", wrong[:8]), wrong


def _long_enough(text: str, b: Dict[str, Any]) -> Dict[str, Any]:
    count, wanted = checks.words(text), b["words"]
    floor = 15 if b["form"] in ("reply", "csv") else max(60, int(wanted * 0.5))
    ok = count >= floor
    return checks.row("length", ok, f"{count} palabras" if ok else f"se queda corto: {count} palabras de unas {wanted or floor}",
                      f"{count} words" if ok else f"too short: {count} words of about {wanted or floor}")


def _slides(text: str) -> Dict[str, Any]:
    slides = [s for s in re.split(r"^(?=##? )", text, flags=re.M) if s.strip()]
    heavy = [s.splitlines()[0].lstrip("# ") for s in slides[1:] if checks.words(re.split(r"^Not[ae]s?:", s, flags=re.M)[0]) > 90
             or len(re.findall(r"^\s*[-*+]\s", s, re.M)) > 7]
    ok = 3 <= len(slides) <= 25 and not heavy
    return checks.row("slides", ok, f"{len(slides)} diapositivas" if ok else "hay diapositivas con demasiado texto o son muy pocas",
                      f"{len(slides)} slides" if ok else "some slides carry too much text, or there are too few", heavy[:5])


def _failed(rows: List[Dict[str, Any]]) -> List[str]:
    return [f"{r['en']}" + (f": {r['detail'] if isinstance(r.get('detail'), str) else '; '.join(map(str, r.get('detail') or []))}" if r.get("detail") else "")
            for r in rows if r["ok"] is False]


async def make(brain: Brain, owner: str, cand: Candidate, piece: Dict[str, Any]) -> Dict[str, Any]:
    """Make the piece and leave it in `piece` as `ready`, `dropped` (with the reason) or `needs_you` (with the question)."""
    if cand.kind == "conversion":
        from src.night import convert
        return await convert.make(brain, owner, cand, piece)
    store.write_file(piece["id"], "material.txt", cand.material)
    b = await brief(brain, owner, cand)
    piece.update({"brief": b, "title": b["title"] or cand.title, "summary": b["summary"]})
    store.save_piece(piece)
    if b["needs_person"]:
        return _end(piece, "needs_you", b["needs_person"])
    if not b["requirements"]:
        return _end(piece, "dropped", "no quedó claro qué había que entregar")
    if b["apart"]:          # what was asked is made from the thing, which stays as it is
        cand.base, cand.kind = "", "document" if cand.kind == "app" else cand.kind
    if b["form"] == "deck" and cand.kind == "document" and not cand.base:
        cand.kind = "deck"
    piece["kind"] = cand.kind
    if cand.kind == "app":
        return await _app(brain, cand, piece, b)
    b["usual"] = await asyncio.to_thread(_usual, cand, piece["id"])
    return await (_complete if cand.base else _new)(brain, cand, piece, b)


def _end(piece: Dict[str, Any], state: str, reason: str = "") -> Dict[str, Any]:
    piece.update({"state": state, "reason": reason, "finished": time.time()})
    return store.save_piece(piece)


async def _new(brain: Brain, cand: Candidate, piece: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    language = b["form"] if b["form"] in ("csv", "html", "python", "javascript") else "markdown"
    look_as = "deck" if b["form"] == "deck" else language
    ask = f"BRIEF\n{_brief_text(b)}{_due(cand)}\n\nMATERIAL\n{sources.clip(cand.material, sources.MATERIAL_LIMIT)}"
    text = await _whole(brain, _DRAFT, ask)
    rows: List[Dict[str, Any]] = []
    for attempt in range(ROUNDS + 1):
        name = f"piece.{EXT.get(look_as, language)}"
        store.write_file(piece["id"], name, text)
        rows = [checks.opens(text, language), *checks.clean(text, language), _long_enough(text, b)]
        if b["form"] == "deck":
            rows.append(_slides(text))
        else:
            rows += checks.prose(text, language, checks.genre_of(b["title"], b["form"]), attempt)
        page = checks.rendered(text, look_as, b["title"])
        store.write_file(piece["id"], "preview.html", page)
        rows.append(await checks.look(page, os.path.join(store.folder(piece["id"]), "preview.png")))
        findings = _failed(rows)
        if not findings:
            row, findings = await reread(brain, b, cand.material + _due(cand), text, checks.unsourced(text, cand.material + _due(cand)))
            rows.append(row)
        piece.update({"file": name, "language": language, "checks": rows, "rounds": attempt})
        store.save_piece(piece)
        if not findings:
            piece["changes"] = [{"n": i, "kind": "added", "where": t, "words": checks.words(body), "before": "", "after": sources.clip(body, 600)}
                                for i, (t, body) in enumerate(_sections(text, b["title"]), 1)]
            return _end(piece, "ready")
        if attempt < ROUNDS:
            text = await _whole(brain, _DRAFT, f"{ask}\n\nPIECE SO FAR\n{sources.clip(text, 60_000)}\n\nWHAT HAS TO BE CORRECTED\n- "
                                               + "\n- ".join(findings) + "\n\nGive the whole piece again with that corrected and the rest as it is.")
    return _end(piece, "dropped", _why(rows))


def _why(rows: List[Dict[str, Any]]) -> str:
    bad = [r["es"] for r in rows if r["ok"] is False]
    return "no pasó sus comprobaciones: " + "; ".join(bad) if bad else "no pasó sus comprobaciones"


def _sections(text: str, title: str) -> List[Tuple[str, str]]:
    heads = gaps.headings(text)
    if len(heads) < 2:
        return [(title, text.strip())]
    out = []
    for i, (_start, end, _level, name) in enumerate(heads):
        body = text[end: heads[i + 1][0] if i + 1 < len(heads) else len(text)].strip()
        if body:
            out.append((name, body))
    return out[:20]


def only_sections(text: str, wanted: List[int]) -> str:
    """A new piece with the sections the person kept (their numbers in `_sections`). The title stays, and so does the heading of a kept part."""
    heads = gaps.headings(text)
    if len(heads) < 2:
        return text
    ends = [h[0] for h in heads[1:]] + [len(text)]
    n, kept = 0, []
    for (_start, end, _level, _name), stop in zip(heads, ends):
        filled = bool(text[end:stop].strip())
        n += filled
        kept.append(filled and (n in wanted or n > 20))
    out = [text[:heads[0][0]]]
    for i, ((start, end, level, _name), stop) in enumerate(zip(heads, ends)):
        inside = next((j for j in range(i + 1, len(heads)) if heads[j][2] <= level), len(heads))
        if kept[i]:
            out.append(text[start:stop])
        elif i == 0 or any(kept[i + 1:inside]):
            out.append(text[start:end].rstrip() + "\n\n")
    return "".join(out).rstrip() + "\n"


async def _complete(brain: Brain, cand: Candidate, piece: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    base, language = cand.base, cand.language or "markdown"
    found = [g for g in gaps.find(base, language) if g.kind != "open_box"]
    store.write_file(piece["id"], "base.txt", base)
    talk = f"\n\nWHAT WAS SAID ABOUT IT\n{sources.clip(cand.material, 20_000)}" if cand.source != "document" and cand.material != base else ""
    ask = f"BRIEF\n{_brief_text(b)}{_due(cand)}\nWhat was left to do: {cand.missing}{talk}\n\nTEXT\n{edits.marked(base, found)}"
    material = f"{base}\n{cand.material}{_due(cand)}"
    changes, problems = edits.parse(await brain.ask(_CHANGES, ask, max_tokens=16_000), base, found)
    rows: List[Dict[str, Any]] = []
    for attempt in range(ROUNDS + 1):
        findings = list(problems)
        if not changes:
            findings.append("there was no change that could be applied")
        result = edits.apply(base, changes)
        new = "\n\n".join(c["after"] for c in changes)
        left = [g for g in gaps.find(result, language) if g.kind != "open_box"]
        rows = [checks.opens(result, language),
                checks.row("finished", not left, "no queda nada por escribir" if not left else f"queda: {gaps.describe(left)}",
                           "nothing is left to write" if not left else f"left: {gaps.describe(left, 'en')}", [g.text or g.where for g in left[:6]]),
                checks.row("rest", edits.untouched(base, result, changes), "el resto del texto sigue igual, letra a letra", "the rest of the text is the same, letter by letter")]
        rows += [r for r in checks.clean(new, language) if r["name"] in ("repeats", "voice")]
        rows += checks.prose(new, language, checks.genre_of(b["title"]), attempt)
        page = checks.rendered(edits.dressed(base, changes) if language in ("markdown", "") else result, language, b["title"])
        rows.append(await checks.look(page, os.path.join(store.folder(piece["id"]), "preview.png")))
        findings += _failed(rows)
        if not findings:
            row, findings = await reread(brain, b, material, edits.shown(base, changes), checks.unsourced(new, material))
            rows.append(row)
        store.write_file(piece["id"], f"piece.{EXT.get(language, language or 'txt')}", result)
        store.write_file(piece["id"], "preview.html", page)
        piece.update({"file": f"piece.{EXT.get(language, language or 'txt')}", "language": language, "checks": rows, "rounds": attempt, "edits": changes,
                      "changes": [{"n": c["n"], "kind": "changed" if c["before"].strip() else "added", "where": c["where"] or piece["title"],
                                   "words": checks.words(c["after"]), "before": sources.clip(c["before"].strip(), 600), "after": sources.clip(c["after"].strip(), 1200),
                                   "why": c["why"]} for c in changes]})
        store.save_piece(piece)
        if not findings:
            return _end(piece, "ready")
        if attempt < ROUNDS:
            done = "\n".join(f"- under «{c['where']}»: {sources.clip(c['after'].strip(), 3000)}" for c in changes)
            again, problems = edits.parse(await brain.ask(_CHANGES, f"{ask}\n\nCHANGES SO FAR\n{done}\n\nWHAT HAS TO BE CORRECTED\n- " + "\n- ".join(findings)
                                                          + "\n\nGive all the changes again, with that corrected.", max_tokens=16_000), base, found)
            changes = again or changes
    return _end(piece, "dropped", _why(rows))


# -- a thing of an app, changed in a proposal --------------------------------------

_APP = "You finish something someone left half done inside one of their apps. Rules:\n" + _RULES + """
- Work with the app's tools. Everything you change is kept apart as a proposal, so change it directly; do not ask.
- Answer each time with one JSON object: {"tool": "<name>", "arguments": {...}} to use a tool, or {"done": true, "summary": "one sentence with what changed"}.
- Read the thing first. Change only what is missing; leave the rest as it is.
- Prefer proposal_add with {"proposal": id, "changes": [{"path": "...", "quote": "...", "after": "...", "reason": "..."}]} when you know the place; otherwise use the app's own writing tools."""
APP_ROUNDS = 18
_NOT_FOR_THE_NIGHT = re.compile(r"^(proposal_(?:decide|undo|ready|list|open)|skills?_|family_|agent_|undo)|(?:_send|_publish|_print|_buy|_pay|_order|_email)$")


def _catalogue(app: str, cand: Candidate) -> List[Dict[str, Any]]:
    about = sources.words(f"{cand.ref.get('kind')} {cand.ref.get('type')} {cand.title} text read get update edit write")
    rows = [t for t in family.app_tools(app) if not _NOT_FOR_THE_NIGHT.search(t["name"])]
    rows.sort(key=lambda t: (not t["name"].startswith("proposal_"), str(cand.ref.get("kind") or "~") not in t["name"],
                             -len(about & sources.words(t["name"].replace("_", " ") + " " + str(t.get("description") or "")))))
    return rows[:45]


async def _app(brain: Brain, cand: Candidate, piece: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    import json
    app, uri = cand.ref["app"], cand.ref["uri"]
    opened = family.call(app, "proposal_open", {"uri": uri, "request": cand.missing[:600] or b["aim"], "title": b["title"]})
    body = opened.get("result") if isinstance(opened.get("result"), dict) else {}
    ident = str((body.get("proposal") or {}).get("id") if isinstance(body.get("proposal"), dict) else body.get("id") or body.get("proposal") or "")
    if not opened["ok"] or not ident:
        return _end(piece, "dropped", f"la app no pudo abrir una propuesta: {opened.get('error') or 'sin identificador'}"[:300])
    piece.update({"proposal": {"app": app, "id": ident, "uri": uri}})
    store.save_piece(piece)
    if body.get("preferences"):                                       # what the person keeps and discards in this app
        b = {**b, "usual": str(body["preferences"])[:2000]}
    tools = _catalogue(app, cand)
    names = {t["name"]: family.only_reads(t) for t in tools}
    said = {t["name"]: re.sub(r"\s+", " ", str(t.get("description") or ""))[:240] for t in tools}
    listed = "\n".join(f"- {t['name']}: {said[t['name']]} "
                       f"{json.dumps((t.get('inputSchema') or {}).get('properties') or {}, ensure_ascii=False)[:500]}" for t in tools)
    talk: List[Dict[str, Any]] = [{"role": "user", "content": f"BRIEF\n{_brief_text(b)}{_due(cand)}\nWhat was left to do: {cand.missing}\n\n"
                                                                f"THING\n{uri} (id {uri.rsplit('/', 1)[-1]}, proposal {ident})\n\nITS TEXT\n{sources.clip(cand.material, 40_000)}\n\nTOOLS\n{listed}"}]
    say, corrections, rows = "Go on.", 0, []
    summary = ""
    for _ in range(APP_ROUNDS):
        data = await brain.ask_json(_APP, say, max_tokens=8000) if not talk else await _turn(brain, talk, say)
        if data.get("tool"):
            name, args = str(data["tool"]), data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
            if name not in names:
                say = f"There is no tool {name} here. Use one of the list."
                continue
            if name == "proposal_add":
                args = {**args, "proposal": ident}
            answer = family.call(app, name, args, proposal="" if name.startswith("proposal_") else ident, reads=names[name])
            if answer.get("direct"):
                family.decide_proposal(app, ident, {"discard": "all"})
                return _end(piece, "dropped", f"{cand.ref.get('app_name') or app} no guardó el cambio como propuesta: revisa «{piece['source_title']}» en su historial")
            say = f"RESULT of {name}\n" + sources.clip(json.dumps(answer.get("result") if answer["ok"] else {"error": answer["error"]}, ensure_ascii=False, default=str), 12_000)
            continue
        if not data.get("done"):
            say = "Answer with one JSON object: a tool to use, or done."
            continue
        summary = str(data.get("summary") or summary)[:400]
        made = family.proposal(app, ident) or {}
        changes = [c for c in made.get("changes") or [] if isinstance(c, dict)]
        texts = [c["after"] if isinstance(c.get("after"), str) else json.dumps(c.get("after"), ensure_ascii=False, default=str) for c in changes if c.get("after") is not None]
        new = "\n\n".join(texts)
        found = [g for g in gaps.find(cand.base) if g.kind == "placeholder"]
        left = [g.text for g in found if not any(g.text[:60] in str(c.get("before") or "") or g.text[:60] in str((c.get("anchor") or {}).get("quote") or "") for c in changes)]
        rows = [checks.row("changes", bool(changes), ("1 cambio en propuesta" if len(changes) == 1 else f"{len(changes)} cambios en propuesta") if changes else "no cambió nada",
                           ("1 proposed change" if len(changes) == 1 else f"{len(changes)} proposed changes") if changes else "it changed nothing"),
                checks.row("finished", not left, "no queda nada por escribir" if not left else "quedan huecos", "nothing is left to write" if not left else "there are gaps left", left[:5]),
                *[r for r in checks.clean(new, "markdown") if r["name"] in ("repeats", "voice")],
                *checks.prose(new, "markdown", checks.genre_of(b["title"], kind=str(cand.ref.get("kind") or "")), corrections)]
        findings = _failed(rows)
        if not findings:
            row, findings = await reread(brain, b, cand.material + _due(cand), new, checks.unsourced(new, cand.material))
            rows.append(row)
        piece.update({"checks": rows, "rounds": corrections, "summary": summary or b["summary"],
                      "changes": [{"n": c.get("n") or i, "id": c.get("id"), "kind": {"insert": "added", "delete": "removed"}.get(str(c.get("op")), "changed"),
                                   "where": str(c.get("label") or c.get("path") or ""), "words": checks.words(str(c.get("after") or "")),
                                   "before": sources.clip(str(c.get("before") or ""), 600), "after": sources.clip(str(c.get("after") or ""), 1200),
                                   "why": str(c.get("reason") or "")[:300]} for i, c in enumerate(changes, 1)]})
        store.save_piece(piece)
        if not findings:
            family.call(app, "proposal_ready", {"proposal": ident, "summary": piece["summary"]})
            store.write_file(piece["id"], "preview.html", changes_page(piece))
            return _end(piece, "ready")
        corrections += 1
        if corrections > ROUNDS:
            break
        say = "WHAT HAS TO BE CORRECTED\n- " + "\n- ".join(findings) + "\nCorrect it with the tools and say done again."
    family.decide_proposal(app, ident, {"discard": "all"})
    return _end(piece, "dropped", _why(rows) if rows else "no llegó a terminarlo en la app")


async def _turn(brain: Brain, talk: List[Dict[str, Any]], say: str) -> Dict[str, Any]:
    """One step of the work in an app, remembering the ones before."""
    from src import fresh_llm
    text = await brain.ask(_APP, say, max_tokens=8000, history=talk)
    talk += [{"role": "user", "content": say}, {"role": "assistant", "content": text}]
    while sum(len(m["content"]) for m in talk) > 160_000 and len(talk) > 5:
        del talk[1:3]
    data = fresh_llm.parse_json(text)
    return data if isinstance(data, dict) else {}


def changes_page(piece: Dict[str, Any]) -> str:
    """Before and after of every change, for whoever shows the piece."""
    from src.chat_export import blocks_to_html, escape_html, markdown_to_blocks
    out = [f"<h1>{escape_html(piece['title'])}</h1>"]
    for c in piece.get("changes") or []:
        out.append(f"<h3>{escape_html(c['where'])}</h3>")
        if c.get("before"):
            out.append(f"<p><del>{escape_html(c['before'])}</del></p>")
        if c.get("after"):
            out.append(f"<div>{blocks_to_html(markdown_to_blocks(c['after']))}</div>")
    return checks.html_page("".join(out), piece["title"])
