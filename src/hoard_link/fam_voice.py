"""The voice of somebody who writes, measured in their own texts: what they do, what they never do, and how to ask for it.

A profile is a JSON object worked out on the person's machine from texts they chose; it holds figures, words and a few short
passages of theirs, nothing is sent anywhere. It serves two purposes::

    from hoard_link import fam_voice
    mine = fam_voice.profile(chapters, name="Novela", genre="novel")     # a list of texts, or of {"text", "title", "uri"}
    fam_voice.distance(page, mine)     # {"total", "verdict", "traits": [...], "sites": [...]}: where a page leaves that voice
    fam_voice.brief(mine, about="una discusión en la cocina")["text"]    # what to tell whoever writes for them, with examples

* **figures**: length and shape of the sentences and paragraphs, punctuation, how a line of dialogue is entered and tagged, person,
  tense, form of address, adverbs, comparisons, asides… each with how much it varies from page to page of the same writer, so that
  «far from the voice» means farther than the writer is from themselves;
* **words**: the ones they use far more than people do, the common ones they never use, how they start sentences, how they greet and
  sign in their mail;
* **small words**: the writer's rates of articles, prepositions and pronouns, which nobody controls and which give an author away.

How far a text is from the voice compares two explanations, page by page: this writer wrote it, or people in general did. The
scale is the writer's own: 0 is a typical page of theirs and 1 the edge, where only one in twenty of their own pages falls.

:func:`against` is what :func:`hoard_link.fam_prose.check` calls when it is given a voice. Standard library only. The Node twin is
``js/hoard-commons/prose-voice.js``.
"""

from __future__ import annotations

import bisect
import json
import math
import re
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

from . import fam_prose

__all__ = ["profile", "distance", "brief", "against", "TRAITS", "MIN_WORDS"]

MIN_WORDS = 800                 # fewer words of somebody say little about how they write
CHUNK = 450                     # words of a page
MAX_WORDS = 400_000
SPREADS = (0.057, 0.097, 0.228)  # how much each of the three measures moves between writers: vocabulary, small words, figures
PRIOR = 40_000                  # words of everybody's that weigh as much as the writer's own when a word is counted
WORD = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*")
_lock = threading.Lock()
_tables: Optional[dict[str, Any]] = None

_PERSON = {"es": (frozenset("yo me mí mi mis conmigo nosotros nos nuestro nuestra nuestros nuestras".split()), frozenset("él ella ellos ellas su sus le les se lo la".split())),
           "en": (frozenset("i me my mine myself we us our ours i'm i've i'd i'll".split()), frozenset("he she they him her them his their hers theirs".split()))}
_TENSE = {"es": (frozenset("es está son están hay dice tiene va hace puede sabe quiere mira viene parece queda sale pasa llega sigue".split()),
                 frozenset("era fue estaba eran estaban había dijo tenía iba hizo podía sabía quería miró vino parecía quedó salió pasó llegó seguía hubo".split())),
          "en": (frozenset("is are has says goes does can knows wants looks comes seems takes stands turns".split()),
                 frozenset("was were had said went did could knew wanted looked came seemed took stood turned".split()))}
_ADDRESS = {"es": {"tú": frozenset("tú te ti contigo tu tus tienes eres estás puedes quieres sabes dime mira oye".split()), "usted": frozenset(("usted", "ustedes")), "vos": frozenset("vos sos tenés querés podés sabés".split()),
                   "vosotros": frozenset("vosotros vosotras os vuestro vuestra vuestros vuestras tenéis sois estáis".split())},
            "en": {"you": frozenset("you your yours".split())}}
_SAID = {"es": frozenset("dijo dice decía digo dije dijeron".split()), "en": frozenset("said says say".split())}
_INNER = {"es": frozenset("pensó pensaba sintió sentía supo sabía recordó recordaba imaginó notó comprendió creyó creía temió preguntó preguntaba parecía pareció".split()),
          "en": frozenset("thought felt knew remembered wondered imagined noticed realized realised believed feared seemed supposed".split())}
_LIKE = {"es": re.compile(r"(?<!\w)como (?:un|una|unos|unas|si)(?!\w)"), "en": re.compile(r"(?<!\w)(?:like (?:a|an|the|some)|as if|as though)(?!\w)")}
_SMALLER = {"es": re.compile(r"(?<!\w)[^\W\d_]{2,}(?:ito|ita|itos|itas|illo|illa|illos|illas)(?!\w)"), "en": re.compile(r"(?!x)x")}
_NOT_SMALLER = frozenset("cabecilla rodilla rodillas silla sillas milla millas orilla orillas villa villas castillo castillos cuchillo cuchillos bolsillo bolsillos pasillo pasillos amarillo amarilla amarillos amarillas brillo grillo "
                         "martillo ladrillo ladrillos tornillo sencillo sencilla sencillos sencillas mejilla mejillas semilla semillas capilla maravilla maravillas pesadilla pesadillas camilla barbilla plantilla costilla costillas "
                         "rosquilla zapatilla zapatillas anillo anillos grito gritos bendito maldito escrito escrita escritos escritas necesito visita visitas cita citas éxito delito favorito favorita infinito infinita distrito mérito espíritu "
                         "tránsito circuito requisito requisitos depósito propósito propósitos hábito hábitos crédito débito ámbito permito admito evito gratuito gratuita pastilla pastillas guerrilla tortilla tortillas vajilla cerilla "
                         "cerillas cepillo tobillo colmillo colmillos polilla parrilla varilla varillas astilla astillas pandilla taquilla ventanilla mantequilla cosquillas señorita señoritas habilita facilita necesita permita debilita solicita "
                         "evita invita quita grita imita limita visito invito".split())
_VERY = {"es": frozenset("muy tan bastante demasiado absolutamente completamente realmente".split()), "en": frozenset("very so quite really rather absolutely completely".split())}
_BUT = {"es": frozenset(("y", "pero", "que", "porque", "ni", "o")), "en": frozenset(("and", "but", "because", "or", "so", "nor"))}

#: Each trait: where it comes from, how it is said and how much it may move without meaning anything.
#: ``(id, floor of the spread, unit, Spanish, English)``; ``{0}`` is the writer's figure and ``{1}`` the one here.
TRAITS: tuple[tuple[str, float, str, str, str], ...] = (
    ("sentence", 1.5, "words", "Sus frases tienen {0} palabras de media; aquí, {1}.", "Their sentences run to {0} words; here, {1}."),
    ("swing", 0.08, "share", "Mezcla frases largas y cortas más que esto (variación de {0}; aquí, {1}).", "They mix long and short sentences otherwise (variation of {0}; here, {1})."),
    ("short", 0.05, "share", "Frases de cinco palabras o menos: {0} en lo suyo, {1} aquí.", "Sentences of five words or fewer: {0} in theirs, {1} here."),
    ("long", 0.04, "share", "Frases de más de treinta palabras: {0} en lo suyo, {1} aquí.", "Sentences over thirty words: {0} in theirs, {1} here."),
    ("paragraph", 14.0, "words", "Sus párrafos tienen {0} palabras; aquí, {1}.", "Their paragraphs run to {0} words; here, {1}."),
    ("comma", 9.0, "rate", "Comas por cada mil palabras: {0}; aquí, {1}.", "Commas per thousand words: {0}; here, {1}."),
    ("semicolon", 1.2, "rate", "Punto y coma por cada mil palabras: {0}; aquí, {1}.", "Semicolons per thousand words: {0}; here, {1}."),
    ("colon", 1.4, "rate", "Dos puntos por cada mil palabras: {0}; aquí, {1}.", "Colons per thousand words: {0}; here, {1}."),
    ("aside", 1.4, "rate", "Incisos entre rayas o paréntesis por cada mil palabras: {0}; aquí, {1}.", "Asides in dashes or brackets per thousand words: {0}; here, {1}."),
    ("ellipsis", 1.0, "rate", "Puntos suspensivos por cada mil palabras: {0}; aquí, {1}.", "Ellipses per thousand words: {0}; here, {1}."),
    ("exclaim", 1.2, "rate", "Exclamaciones por cada mil palabras: {0}; aquí, {1}.", "Exclamations per thousand words: {0}; here, {1}."),
    ("question", 1.8, "rate", "Preguntas por cada mil palabras: {0}; aquí, {1}.", "Questions per thousand words: {0}; here, {1}."),
    ("dialogue", 0.12, "share", "Diálogo: {0} de lo suyo; aquí, {1}.", "Dialogue: {0} of theirs; {1} here."),
    ("line", 2.5, "words", "Sus réplicas tienen {0} palabras; aquí, {1}.", "Their lines of dialogue run to {0} words; here, {1}."),
    ("tagged", 0.12, "share", "Dice quién habla en {0} de las réplicas; aquí, en {1}.", "They say who speaks in {0} of the lines; here, in {1}."),
    ("said", 0.15, "share", "Para acotar usa «dijo» {0} de las veces; aquí, {1}.", "Their tag is “said” {0} of the time; here, {1}."),
    ("adverb", 2.0, "rate", "Adverbios en -mente por cada mil palabras: {0}; aquí, {1}.", "Adverbs in -ly per thousand words: {0}; here, {1}."),
    ("like", 1.2, "rate", "Comparaciones por cada mil palabras: {0}; aquí, {1}.", "Comparisons per thousand words: {0}; here, {1}."),
    ("inner", 1.6, "rate", "Verbos de pensar y sentir por cada mil palabras: {0}; aquí, {1}.", "Verbs of thinking and feeling per thousand words: {0}; here, {1}."),
    ("first", 0.12, "share", "Primera persona: {0} de los pronombres; aquí, {1}.", "First person: {0} of the pronouns; here, {1}."),
    ("present", 0.15, "share", "Cuenta en presente {0} de las veces; aquí, {1}.", "They tell it in the present {0} of the time; here, {1}."),
    ("links", 0.05, "share", "Empieza por «y», «pero» o «que» {0} de las frases; aquí, {1}.", "They start {0} of the sentences with “and” or “but”; here, {1}."),
    ("smaller", 1.0, "rate", "Diminutivos por cada mil palabras: {0}; aquí, {1}.", "Diminutives per thousand words: {0}; here, {1}."),
    ("very", 1.6, "rate", "«Muy», «tan» y parecidos por cada mil palabras: {0}; aquí, {1}.", "“Very”, “so” and the like per thousand words: {0}; here, {1}."),
    ("longwords", 0.02, "share", "Palabras de diez letras o más: {0}; aquí, {1}.", "Words of ten letters or more: {0}; here, {1}."),
)
_TRAIT = {t[0]: t for t in TRAITS}


#: A text under this is read together with its neighbours.
SHORT = 150
#: How far apart the pages of one writer usually are, and how much of what is beyond that counts.
WIDE, SLOW = 3.2, 0.3


def _reference(lang: str) -> dict[str, Any]:
    global _tables
    if _tables is None:
        with _lock:
            if _tables is None:
                raw = json.loads((Path(__file__).with_name("_data") / "prose-words.json").read_text(encoding="utf-8"))
                for table in raw.values():
                    items = table["words"].split(" ")
                    table["words"] = {items[i]: (int(items[i + 1]), int(items[i + 2]), int(items[i + 3])) for i in range(0, len(items), 4)}
                _tables = raw
    return _tables[lang]


def _low(word: str) -> str:
    return word.lower().replace("’", "'")


def _texts(source: Any) -> list[dict[str, Any]]:
    items = [source] if isinstance(source, (str, dict)) else list(source or [])
    out = []
    for item in items:
        entry = {"text": item} if isinstance(item, str) else dict(item or {})
        entry["text"] = str(entry.get("text") or "").replace("\r\n", "\n")
        if entry["text"].strip():
            out.append(entry)
    return out


def _bundles(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Messages and lines of dialogue are too short to measure one by one: those under :data:`SHORT` words are read together, a
    page at a time."""
    out: list[dict[str, Any]] = []
    pile: list[dict[str, Any]] = []
    words = 0
    for item in items:
        n = sum(1 for _ in WORD.finditer(item["text"]))
        if n >= SHORT:
            out.append(item)
            continue
        pile.append(item)
        words += n
        if words >= CHUNK:
            out.append(pile[0] if len(pile) == 1 else {"text": "\n\n".join(p["text"] for p in pile)})
            pile, words = [], 0
    if pile:
        out.append(pile[0] if len(pile) == 1 else {"text": "\n\n".join(p["text"] for p in pile)})
    return out


# ------------------------------------------------------------------------------------------------------------------ measuring
def _pages(view: Any) -> list[tuple[int, int]]:
    """The text cut into pages of about :data:`CHUNK` words, between paragraphs: positions in ``view.clean``."""
    pages: list[tuple[int, int]] = []
    start: Optional[int] = None
    words = 0
    for block in view.blocks:
        if start is None:
            start = block.get("line", block["start"])
        words += block["words"]
        if words >= CHUNK:
            pages.append((start, block["end"]))
            start, words = None, 0
    if start is not None:
        if pages and words < CHUNK * 0.5:
            pages[-1] = (pages[-1][0], view.blocks[-1]["end"])
        else:
            pages.append((start, view.blocks[-1]["end"]))
    return pages


def _within(items: list[Any], starts: list[int], a: int, b: int) -> list[Any]:
    """The items whose start is in ``[a, b)``."""
    return items[bisect.bisect_left(starts, a):bisect.bisect_left(starts, b)]


def _index(view: Any) -> dict[str, list[int]]:
    """Where the sentences, blocks and lines of dialogue of a text start, to go to a page of it without reading it all."""
    if not hasattr(view, "starts"):
        view.starts = {"sentences": [s["start"] for s in view.sentences], "blocks": [x["start"] for x in view.blocks], "speech": [s for s, _ in view.speech]}
    return view.starts


def _measure(view: Any, a: int, b: int) -> dict[str, float]:
    """The traits of ``view.clean[a:b]``; one that cannot be measured there (no dialogue, say) is left out."""
    lang, clean = view.lang, view.clean
    text, low = clean[a:b], view.low[a:b]
    words = [_low(m.group()) for m in WORD.finditer(low)]
    n = max(len(words), 1)
    per = 1000 / n
    at = _index(view)
    sentences = _within(view.sentences, at["sentences"], a, b)
    told = [s["words"] for s in sentences if view.told(s) or not view.speech]
    blocks = [x for x in _within(view.blocks, at["blocks"], a, b) if x["kind"] != "head" and x["words"]]
    out: dict[str, float] = {}
    if len(told) >= 4:
        mean = sum(told) / len(told)
        out.update(sentence=mean, swing=math.sqrt(sum((x - mean) ** 2 for x in told) / len(told)) / mean, short=sum(x <= 5 for x in told) / len(told), long=sum(x > 30 for x in told) / len(told))
    body = [x["words"] for x in blocks if x["kind"] == "body"]
    if len(body) >= 2:
        out["paragraph"] = sum(body) / len(body)
    count = text.count
    out.update(comma=count(",") * per, semicolon=count(";") * per, colon=count(":") * per, ellipsis=(count("…") + count("...")) * per,
               exclaim=len(re.findall(r"!+", text)) * per, question=len(re.findall(r"\?+", text)) * per)
    aside = count("(") + sum(len(re.findall(r"(?<=\s)[—–](?=\S)[^—–\n]{2,200}(?<=\S)[—–]", clean[max(a, x["start"]):x["end"]])) for x in blocks if x["kind"] != "speech")
    if lang == "en":
        aside += len(re.findall(r"(?<=\w)—(?=\w)|\s[—–]\s", text))
    out["aside"] = aside * per
    talk = _within(view.speech, at["speech"], a, b)
    starts = [s for s, _ in talk]
    if view.speech:
        spoken = sum(sum(1 for _ in WORD.finditer(clean, s, e)) for s, e in talk)
        out["dialogue"] = spoken / n
        lines = [x for x in blocks if _within(starts, starts, x["start"], x["end"])]
        if len(lines) >= 4:
            tags = said = 0
            verbs = fam_prose._load()["words"][lang]
            size = 0
            for x in lines:
                own = _within(talk, starts, x["start"], x["end"])
                size += sum(sum(1 for _ in WORD.finditer(clean, s, e)) for s, e in own)
                rest = [w for w in (_low(m.group()) for m in WORD.finditer(clean, x["start"], x["end"]) if not any(s <= m.start() < e for s, e in own))]
                tag = next((w for w in rest if w in verbs["plain"] or w in verbs["said"]), None)
                tags += tag is not None
                said += tag in _SAID[lang] if tag else 0
            out.update(line=size / len(lines), tagged=tags / len(lines))
            if tags >= 3:
                out["said"] = said / tags
    exclude = fam_prose._load()["words"][lang]["mente"]
    out["adverb"] = sum(w.endswith("mente" if lang == "es" else "ly") and len(w) > 5 and w not in exclude for w in words) * per
    out["like"] = len(_LIKE[lang].findall(low)) * per
    out["inner"] = sum(w in _INNER[lang] for w in words) * per
    if lang == "es":
        out["smaller"] = sum(m.group() not in _NOT_SMALLER for m in _SMALLER["es"].finditer(low)) * per
    out["very"] = sum(w in _VERY[lang] for w in words) * per
    out["longwords"] = sum(len(w) >= 10 for w in words) / n
    outside = [_low(m.group()) for m in WORD.finditer(low) if not view.spoken(a + m.start(), a + m.end())] if view.speech else words
    first, third = (sum(w in s for w in outside) for s in _PERSON[lang])
    if first + third >= 8:
        out["first"] = first / (first + third)
    now, then = (sum(w in s for w in outside) for s in _TENSE[lang])
    if now + then >= 5:
        out["present"] = now / (now + then)
    if len(sentences) >= 5:
        out["links"] = sum(s["first"] in _BUT[lang] for s in sentences) / len(sentences)
    return out


def _rates(words: list[str], small: list[str]) -> list[float]:
    """Uses of each small word per thousand."""
    counts: dict[str, int] = {}
    for w in words:
        counts[w] = counts.get(w, 0) + 1
    per = 1000 / max(len(words), 1)
    return [counts.get(w, 0) * per for w in small]


def _likely(x: float, mean: float, sd: float, usual: float, spread: float) -> float:
    """How much better this writer explains a figure than people do (log-likelihood ratio, held between -3 and 3)."""
    return max(-3.0, min(3.0, -0.5 * ((x - mean) / sd) ** 2 - math.log(sd) + 0.5 * ((x - usual) / spread) ** 2 + math.log(spread)))


def _blend(own: float, n: int, known: float, weight: int = 8) -> float:
    """The writer's spread, leaning on the usual one while there are few pages."""
    return math.sqrt((own * own * n + known * known * weight) / (n + weight))


def _ratio(count: float, total: float, base: float) -> float:
    return math.log((count + PRIOR * base) / (total + PRIOR) / base)


def _base(word: str, usual: dict[str, Any]) -> float:
    entry = usual.get(word)
    return max(entry[0], entry[1], 3) / 1e6 if entry else 4e-6


def _raw(rates: list[float], traits: dict[str, float], bag: dict[str, int], size: float, small: tuple[list[float], list[float]], figures: dict[str, Any], vocabulary: Any, table: dict[str, Any], side: str) -> float:
    """The evidence that this writer wrote a page: vocabulary, small words and figures, each in its own spread."""
    wide = max(1.0, size)
    apart = [_likely(x, m, s * wide, p[0], p[1]) for x, m, s, p in zip(rates, small[0], small[1], table["pop"][side])]
    usual = table["traits"][side]
    known = [_likely(traits[k], v["mean"], v["sd"] * wide, usual[k][0], usual[k][1]) for k, v in figures.items() if k in traits and k in usual]
    n = total = 0.0
    for word, k in bag.items():
        k = min(k, 3)
        total += k * max(-1.5, min(2.5, vocabulary(word)))
        n += k
    return (total / max(n, 1)) / SPREADS[0] + (sum(apart) / max(len(apart), 1)) / SPREADS[1] + (sum(known) / max(len(known), 1)) / SPREADS[2]


def _own_words(view: Any, named: Optional[dict[str, int]] = None, plain: Optional[dict[str, int]] = None) -> list[tuple[str, int, int]]:
    """Every word with its place, without the proper names (a capital in the middle of a sentence). ``named`` and ``plain``
    count the ones seen with such a capital and the ones seen without: a name also starts sentences."""
    starts = {s["start"] for s in view.sentences}
    out = []
    for m in WORD.finditer(view.clean):
        w = m.group()
        low = _low(w)
        if w[0].isupper():
            if low != "i" and not low.startswith("i'") and m.start() not in starts and not re.search(r"[¿¡«“\"(—–\-:.!?…]\s*$", view.clean[max(0, m.start() - 3):m.start()]):
                if named is not None:
                    named[low] = named.get(low, 0) + 1
                continue
        elif plain is not None:
            plain[low] = plain.get(low, 0) + 1
        out.append((low, m.start(), m.end()))
    return out


# ------------------------------------------------------------------------------------------------------------------ the profile
def profile(texts: Any, *, name: str = "", genre: Any = "general", lang: Optional[str] = None, examples: int = 14) -> dict[str, Any]:
    """The voice in ``texts`` (strings, or ``{"text", "title", "uri"}``), all of one person and one kind of writing."""
    items = _texts(texts)
    kind = fam_prose.genre_of(genre)
    joined = "\n".join(t["text"][:4000] for t in items[:20])
    tongue = ("en" if str(lang).lower().startswith("en") else "es") if lang else fam_prose.language(joined)
    side = "novel" if kind in ("novel", "diary") else "other"
    table = _reference(tongue)
    pages: list[dict[str, float]] = []
    small: list[list[float]] = []
    bags: list[dict[str, int]] = []
    origin: list[int] = []
    named: dict[str, int] = {}
    plain: dict[str, int] = {}
    counts: dict[str, int] = {}
    spread: dict[str, set[int]] = {}
    openings: dict[str, int] = {}
    greetings: dict[str, int] = {}
    farewells: dict[str, int] = {}
    address: dict[str, int] = {}
    marks: dict[str, int] = {}
    passages: list[dict[str, Any]] = []
    lengths: list[int] = []
    total = sentences = 0
    for number, item in enumerate(_bundles(items)):
        view = fam_prose._View(item["text"], tongue, kind)
        if not view.blocks:
            continue
        words = _own_words(view, named, plain)
        places = [s for _, s, _ in words]
        cut = _pages(view)
        for index, (a, b) in enumerate(cut):
            inside = [w for w, _, _ in _within(words, places, a, b)]
            if len(inside) < 60:
                continue
            traits = _measure(view, a, b)
            pages.append(traits)
            small.append(_rates([_low(m.group()) for m in WORD.finditer(view.clean, a, b)], table["small"]))
            page = len(pages) - 1
            bag: dict[str, int] = {}
            for w in inside:
                bag[w] = bag.get(w, 0) + 1
                counts[w] = counts.get(w, 0) + 1
                spread.setdefault(w, set()).add(page)
            bags.append(bag)
            origin.append(number)
            total += len(inside)
            passages.extend(_passages(view, a, b, page, item, number, index == 0, index == len(cut) - 1))
        for s in view.sentences:
            if view.told(s) or not view.speech:
                lengths.append(s["words"])
                sentences += 1
                head = " ".join(m.group() for m in WORD.finditer(view.low, s["start"], min(s["end"], s["start"] + 60)))
                parts = head.split(" ")
                for size in (2, 3):
                    if len(parts) > size:
                        key = " ".join(parts[:size])
                        openings[key] = openings.get(key, 0) + 1
        for form, forms in _ADDRESS[tongue].items():
            hits = sum(w in forms for w, s, e in words if not view.speech or view.spoken(s, e))
            if hits:
                address[form] = address.get(form, 0) + hits
        for block in view.blocks:
            if block["kind"] == "speech":
                mark = view.clean[block["line"]:block["start"]].strip()[:2]
                marks[mark] = marks.get(mark, 0) + 1
        for s, _ in view.speech:
            if view.clean[s:s + 1] in "«“\"‘":
                marks[view.clean[s]] = marks.get(view.clean[s], 0) + 1
        if total > MAX_WORDS:
            break
    for item in items[:2000] if kind == "mail" else ():
        _letter(fam_prose._View(item["text"], tongue, kind), greetings, farewells)
    for w in [w for w in counts if w not in plain and (w in named or w not in table["words"])]:      # the names that also start sentences
        total -= counts.pop(w)
        for page in spread.pop(w):
            bags[page].pop(w, None)
    figures = _figures(pages, table, side)
    centre, spreads = _centre(small, table)
    vocabulary = _ratios(counts, spread, total, table, len(pages))
    own = _on_themselves(pages, small, bags, origin, counts, spread, total, table, side)
    lengths.sort()
    at = lambda q: lengths[min(len(lengths) - 1, int(q * len(lengths)))] if lengths else 0  # noqa: E731
    names = {w for w, n in named.items() if n > plain.get(w, 0)}                                 # Concha, though there is a shell on some page
    favourites, never = _vocabulary(counts, spread, len(pages), total, table, names, side)
    openings = {k: v for k, v in openings.items() if names.isdisjoint(k.split(" "))}
    found = {
        "v": 1, "name": name, "genre": kind, "lang": tongue, "texts": len(items), "words": total, "pages": len(pages), "enough": total >= MIN_WORDS, "traits": figures,
        "sentences": {"p10": at(.1), "p50": at(.5), "p90": at(.9), "p99": at(.99)}, "favourites": favourites, "never": never,
        "openings": [[k, v] for k, v in sorted(openings.items(), key=lambda kv: (-kv[1], kv[0])) if v >= max(3, sentences * 0.006)][:14],
        "address": {k: v for k, v in sorted(address.items(), key=lambda kv: -kv[1])}, "marks": {k: v for k, v in sorted(marks.items(), key=lambda kv: (-kv[1], kv[0]))},
        "small": [centre, spreads], "vocabulary": " ".join(f"{w} {v:g}" if v else f"{w} 0" for w, v in vocabulary), "unseen": round(math.log(PRIOR / (total + PRIOR)), 3), "own": own,
    }
    if kind == "mail":
        found["greetings"] = [k for k, v in sorted(greetings.items(), key=lambda kv: (-kv[1], kv[0]))][:5]
        found["farewells"] = [k for k, v in sorted(farewells.items(), key=lambda kv: (-kv[1], kv[0]))][:5]
    found["examples"] = _choose(passages, pages, small, centre, spreads, figures, examples)
    return found


def _figures(pages: list[dict[str, float]], table: dict[str, Any], side: str, skip: Any = ()) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for key, floor, *_ in TRAITS:
        values = [p[key] for i, p in enumerate(pages) if key in p and i not in skip]
        if len(values) >= min(3, len(pages)) and values:
            mean = sum(values) / len(values)
            known = table["traits"][side].get(key, (0, floor, floor))[2]
            out[key] = {"mean": round(mean, 4), "sd": round(max(floor * 0.4, _blend(math.sqrt(sum((v - mean) ** 2 for v in values) / len(values)), len(values), known)), 4)}
    return out


def _centre(small: list[list[float]], table: dict[str, Any], skip: Any = ()) -> tuple[list[float], list[float]]:
    rows = [r for i, r in enumerate(small) if i not in skip]
    if not rows:
        return [], []
    n = len(rows)
    means = [sum(r[i] for r in rows) / n for i in range(len(rows[0]))]
    spreads = [_blend(math.sqrt(sum((r[i] - m) ** 2 for r in rows) / n), n, table["within"][i]) for i, m in enumerate(means)]
    return [round(m, 3) for m in means], [round(s, 3) for s in spreads]


def _ratios(counts: dict[str, int], spread: dict[str, set[int]], total: int, table: dict[str, Any], pages: int, keep: int = 1400) -> list[tuple[str, float]]:
    """How much more (or less) than people they use each word that is on enough of their pages."""
    enough = 3 if pages >= 12 else 2
    rows = []
    for word, n in counts.items():
        if len(spread[word]) >= enough:
            value = _ratio(n, total, _base(word, table["words"]))
            rows.append((abs(value) * math.sqrt(n), word, round(value, 2)))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [(w, v) for _, w, v in rows[:keep]]


def _on_themselves(pages: list[dict[str, float]], small: list[list[float]], bags: list[dict[str, int]], origin: list[int], counts: dict[str, int], spread: dict[str, set[int]],
                   total: int, table: dict[str, Any], side: str) -> list[float]:
    """How the writer's own pages come out against the voice made of the rest of them: the middle and the lowest twentieth. A
    text is held against the others whole, because two books of one writer are farther apart than two pages of one book."""
    if len(pages) < 3:
        return [0.0, -3.0]
    apart: dict[int, list[int]] = {}
    for page, number in enumerate(origin):
        apart.setdefault(number, []).append(page)
    parts = list(apart.values())
    if len(parts) < 3 or max(map(len, parts)) > 0.6 * len(pages):      # one long text: by tenths of it
        n = min(10, len(pages))
        parts = [list(range(i * len(pages) // n, (i + 1) * len(pages) // n)) for i in range(n)]
    elif len(parts) > 40:
        parts = [[p for part in parts[i::40] for p in part] for i in range(40)]
    enough = 3 if len(pages) >= 12 else 2
    usual = table["words"]
    values = []
    for part in parts:
        skip = frozenset(part)
        out: dict[str, int] = {}
        for page in part:
            for w, n in bags[page].items():
                out[w] = out.get(w, 0) + n
        rest = max(1, total - sum(out.values()))
        unseen = math.log(PRIOR / (rest + PRIOR))
        centre, figures = _centre(small, table, skip), _figures(pages, table, side, skip)

        def vocabulary(word: str) -> float:
            if len(spread[word] - skip) >= enough:
                return _ratio(counts[word] - out[word], rest, _base(word, usual))
            return unseen if word in usual else 0.5 * unseen
        for page in part[::max(1, len(part) // 12)]:
            size = math.sqrt(CHUNK / max(sum(bags[page].values()), 60))
            values.append(_raw(small[page], pages[page], bags[page], size, centre, figures, vocabulary, table, side))
    values.sort()
    middle, low = values[len(values) // 2], values[int(0.05 * len(values))]
    # A few odd pages do not make everybody's pages theirs: beyond what writers usually vary, the margin grows slowly.
    margin = middle - low
    margin = max(0.6, margin if margin <= WIDE else WIDE + SLOW * (margin - WIDE))
    return [round(middle, 3), round(middle - margin, 3)]


def _letter(view: Any, greetings: dict[str, int], farewells: dict[str, int]) -> None:
    """How a letter opens and closes: its first line up to the comma, without the name, and the line before the signature."""
    blocks = [b for b in view.blocks if b["kind"] != "head"]
    if len(blocks) < 2:
        return
    first = view.clean[blocks[0]["start"]:blocks[0]["end"]].strip()
    if blocks[0]["words"] <= 6:
        head = re.sub(r"(?<=\s)[A-ZÁÉÍÓÚÑ][\w'’\-]*(?: [A-ZÁÉÍÓÚÑ][\w'’\-]*)*", "…", first)
        greetings[head] = greetings.get(head, 0) + 1
    for block in reversed(blocks[1:]):
        last = view.clean[block["start"]:block["end"]].strip()
        if block["words"] <= 7 and re.search(r"[,.!]$", last) and not last.endswith("?"):
            farewells[last] = farewells.get(last, 0) + 1
            return


def _vocabulary(counts: dict[str, int], spread: dict[str, set[int]], pages: int, total: int, table: dict[str, Any], names: set[str], side: str) -> tuple[list[list[Any]], list[str]]:
    """Words used far more than people use them, on enough pages not to be the subject of one; and common ones never used."""
    usual = table["words"]
    column = 0 if side == "novel" else 1
    strong: list[tuple[float, str, int, float]] = []
    for word, n in counts.items():
        if n < 4 or len(word) < 2 or word in names or len(spread[word]) < max(3, 0.08 * pages):
            continue
        entry = usual.get(word)
        base = max(entry[0], entry[1], 12) if entry else 12               # both kinds of writing: a favourite stands out in either
        rate = n * 1e6 / max(total, 1)
        prior = 6.0
        score = math.log((n + prior * base / 1e6 * 100) / (total + prior * 100)) - math.log((base + 1) / 1e6)
        z = score * math.sqrt(n)
        if rate >= 2.2 * base and z >= 3:
            strong.append((z * (len(spread[word]) / max(pages, 1)) ** 0.5, word, n, rate / base))
    strong.sort(key=lambda x: (-x[0], x[1]))
    never = []
    for word, entry in usual.items() if total >= 5000 else ():           # in a chapter or two an absence says nothing
        wanted = min(entry[column], entry[2]) * total / 1e6
        if wanted >= 5 and word not in counts and len(word) > 2:
            never.append((wanted, word))
    never.sort(key=lambda x: (-x[0], x[1]))
    return [[w, n, round(times, 1)] for _, w, n, times in strong[:60]], [w for _, w in never[:80]]


_KINDS = {"es": {"start": ("arranque", "principio", "empieza", "empezar", "comienzo", "inicio"), "end": ("final", "cierre", "termina", "acabar", "despedida"), "dialogue": ("diálogo", "dialogo", "discusión", "discuten", "conversación", "hablan", "réplica", "pelea"),
                 "scene": ("descripción", "describe", "lugar", "paisaje", "casa", "acción", "escena")},
          "en": {"start": ("opening", "start", "begin", "beginning"), "end": ("ending", "end", "close", "closing"), "dialogue": ("dialogue", "conversation", "argument", "talk", "argue"), "scene": ("description", "place", "landscape", "action", "scene")}}


def _passages(view: Any, a: int, b: int, page: int, item: dict[str, Any], number: int, first: bool, last: bool) -> list[dict[str, Any]]:
    """Candidates to show as examples: whole paragraphs, 60 to 160 words, with what they are."""
    out = []
    at = _index(view)
    blocks = [x for x in _within(view.blocks, at["blocks"], a, b) if x["kind"] != "head"]
    i = 0
    while i < len(blocks):
        words, j = 0, i
        while j < len(blocks) and words < 70:
            words += blocks[j]["words"]
            j += 1
        if 45 <= words <= 190:
            s, e = view.back(blocks[i].get("line", blocks[i]["start"]), blocks[j - 1]["end"])
            part = blocks[i:j]
            talk = sum(x["words"] for x in part if x["kind"] == "speech" or _within(view.speech, at["speech"], x["start"], x["end"]))
            kind = "dialogue" if talk > 0.5 * words else "scene"
            out.append({"text": view.text[s:e].strip(), "words": words, "kind": kind, "place": "start" if first and i == 0 else "end" if last and j == len(blocks) else "", "page": page, "from": number,
                        **({"title": str(item["title"])[:120]} if item.get("title") else {}), **({"uri": item["uri"]} if item.get("uri") else {})})
        i = max(j, i + 1)
    return out


def _choose(passages: list[dict[str, Any]], pages: list[dict[str, float]], small: list[list[float]], centre: list[float], spreads: list[float], traits: dict[str, Any], limit: int) -> list[dict[str, Any]]:
    """The passages from the pages most like the whole, of every kind and from different texts."""
    def far(page: int) -> float:
        parts = [min(4.0, abs(v - traits[k]["mean"]) / traits[k]["sd"]) for k, v in pages[page].items() if k in traits]
        words = [min(4.0, abs(x - m) / s) for x, m, s in zip(small[page], centre, spreads)]
        return sum(parts) / max(len(parts), 1) + sum(words) / max(len(words), 1)
    rank = {p: far(p) for p in {x["page"] for x in passages}}
    ordered = sorted(passages, key=lambda x: (round(rank[x["page"]], 4), x["page"], x["text"][:40]))
    chosen: list[dict[str, Any]] = []
    used: dict[int, int] = {}
    wanted = {"dialogue": 0, "scene": 0, "start": 0, "end": 0}
    for want in ("dialogue", "scene", "start", "end", "dialogue", "scene", "dialogue", "scene", "start", "end", "", "", "", "", "", ""):
        if len(chosen) >= limit:
            break
        for x in ordered:
            if x in chosen or (want in ("dialogue", "scene") and x["kind"] != want) or (want in ("start", "end") and x["place"] != want):
                continue
            if used.get(x["page"], 0) or sum(1 for c in chosen if c["from"] == x["from"]) > max(1, limit // 3):
                continue
            chosen.append(x)
            used[x["page"]] = 1
            wanted[want or x["kind"]] = wanted.get(want or x["kind"], 0) + 1
            break
    return [{k: v for k, v in x.items() if k not in ("page", "from") and v != ""} for x in chosen]


# ------------------------------------------------------------------------------------------------------------ how far from the voice
def _shown(value: float, unit: str, lang: str) -> str:
    if unit == "share":
        text = f"{round(value * 100)} %" if lang == "es" else f"{round(value * 100)}%"
        return text
    text = f"{value:.1f}" if value < 10 else f"{round(value)}"
    text = text[:-2] if text.endswith(".0") else text
    return text.replace(".", ",") if lang == "es" else text


def distance(text: str, voice: dict[str, Any], *, limit: int = 8) -> dict[str, Any]:
    """How far ``text`` is from a voice. ``total`` is 0 for a typical page of theirs and 1 at the edge of what they write (one in
    twenty of their own pages is farther); the verdict is ``near`` up to there, ``off`` up to 1.8 and ``far`` beyond. ``traits``:
    the figures that differ most, said in words. ``sites``: the places, each ``{id, start, end, quote, why}``."""
    text = str(text or "").replace("\r\n", "\n")
    lang, kind = voice["lang"], voice["genre"]
    view = fam_prose._View(text, lang, kind)
    words = [_low(m.group()) for m in WORD.finditer(view.clean)]
    if not view.blocks or not words:
        return {"ok": True, "words": 0, "total": None, "verdict": "short", "traits": [], "sites": []}
    table = _reference(lang)
    here = _measure(view, 0, len(view.clean))
    side = "novel" if kind in ("novel", "diary") else "other"
    size = math.sqrt(CHUNK / max(len(words), 60))                    # a short text wanders more than a page
    traits = []
    for key, floor, unit, es, en in TRAITS:
        known = voice["traits"].get(key)
        if not known or key not in here:
            continue
        off = (here[key] - known["mean"]) / (max(known["sd"], floor) * max(1.0, size))
        if abs(off) >= 1.2:
            say = es if lang == "es" else en
            traits.append({"id": key, "theirs": known["mean"], "here": round(here[key], 4), "off": round(off, 2), "why": say.format(_shown(known["mean"], unit, lang), _shown(here[key], unit, lang))})
    traits.sort(key=lambda t: -abs(t["off"]))
    items = voice.get("vocabulary", "").split(" ")
    known_words = {items[i]: float(items[i + 1]) for i in range(0, len(items) - 1, 2)}
    unseen, usual = voice.get("unseen", 0.0), table["words"]
    bag: dict[str, int] = {}
    named: dict[str, int] = {}
    plain: dict[str, int] = {}
    found_words = _own_words(view, named, plain)
    for w, _, _ in found_words:
        if w in named and w not in plain:
            continue
        bag[w] = bag.get(w, 0) + 1
    raw = _raw(_rates(words, table["small"]), here, bag, size, voice["small"], voice["traits"], lambda w: known_words.get(w, unseen if w in usual else 0.5 * unseen), table, side)
    middle, low = voice["own"]
    total = max(0.0, (middle - raw) / ((middle - low) * max(1.0, size)))
    verdict = "short" if len(words) < 90 else "near" if total <= 1.0 else "off" if total <= 1.8 else "far"
    return {"ok": True, "words": len(words), "total": round(total, 2), "verdict": verdict, "traits": traits[:limit], "sites": _sites(view, voice)}


def _sites(view: Any, voice: dict[str, Any], most: int = 60) -> list[dict[str, Any]]:
    """Where a text leaves the voice: words they never use, sentences longer than any of theirs, marks they do not use."""
    es = voice["lang"] == "es"
    sites: list[dict[str, Any]] = []

    def add(id: str, a: int, b: int, why: str) -> None:
        start, end = view.back(a, b)
        sites.append({"id": id, "start": start, "end": end, "quote": view.text[start:end], "why": why})
    never = set(voice.get("never") or ())
    shown: dict[str, int] = {}
    for word, a, b in _own_words(view):
        if word in never and shown.get(word, 0) < 4:
            shown[word] = shown.get(word, 0) + 1
            add("never", a, b, f"Nunca escribe «{word}»." if es else f"They never write “{word}”.")
    top = voice.get("sentences", {}).get("p99") or 0
    if top >= 12 and voice["words"] >= 3000:
        for s in view.sentences:
            if s["words"] > top * 1.15 and (view.told(s) or not view.speech):
                add("longer", s["start"], s["end"], f"{s['words']} palabras; ni una de cada cien suyas pasa de {top}." if es else f"{s['words']} words; not one in a hundred of theirs goes over {top}.")
    if voice["words"] >= 3000:
        for key, mark, name in (("semicolon", ";", ("punto y coma", "semicolons")), ("exclaim", "!", ("exclamaciones", "exclamation marks")), ("ellipsis", "…", ("puntos suspensivos", "ellipses"))):
            if voice["traits"].get(key, {}).get("mean", 1) < 0.12:
                for m in list(re.finditer(re.escape(mark), view.clean))[:6]:
                    add(key, m.start(), m.end(), f"No usa {name[0]}." if es else f"They do not use {name[1]}.")
        marks = [m for m in voice.get("marks", {}) if m in ("—", "«", "“", '"', "-", "–", "--", "‘")]
        if marks:
            for block in view.blocks:
                if block["kind"] == "speech":
                    mark = view.clean[block["line"]:block["start"]].strip()[:2]
                    if mark and mark not in marks:
                        add("mark", block["line"], block["start"], f"Abre los diálogos con «{marks[0]}»." if es else f"They open dialogue with {marks[0]}")
                        break
    sites.sort(key=lambda s: (s["start"], s["end"]))
    return sites[:most]


def against(text: str, voice: dict[str, Any], found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Findings of :func:`fam_prose.check` seen from a voice: what its owner does too becomes a note at most (they may), and the
    places that leave the voice are added. A leftover of an assistant stays what it is."""
    habit = voice.get("habits") or {}
    out = []
    count: dict[str, int] = {}
    words = max(sum(1 for _ in WORD.finditer(text)), 1)
    for f in found:
        count[f["id"]] = count.get(f["id"], 0) + 1
    own = {w for w, *_ in voice.get("favourites", ())}
    for f in found:
        usual = habit.get(f["id"], 0)
        if f["group"] != "chat" and usual and count[f["id"]] * 1000 / words <= max(1.5 * usual, usual + 1.0):
            continue
        if text[f["start"]:f["end"]].lower() in own:
            continue
        out.append(f)
    es = voice["lang"] == "es"
    for s in distance(text, voice)["sites"]:
        out.append({"id": "voice-" + s["id"], "group": "voice", "grade": 1 if s["id"] != "never" else 0, "weight": 0.8, "start": s["start"], "end": s["end"], "why": s["why"],
                    "hint": "Dilo como lo diría quien firma." if es else "Say it the way the writer would."})
    return out


# ------------------------------------------------------------------------------------------------------------------ asking for it
def _stands_out(voice: dict[str, Any]) -> list[tuple[str, float, float]]:
    """The traits that set this writer apart from other people: ``(id, theirs, how far from usual)``."""
    usual = _reference(voice["lang"]).get("traits", {}).get("novel" if voice["genre"] in ("novel", "diary") else "other", {})
    out = []
    for key, known in voice["traits"].items():
        base = usual.get(key)
        out.append((key, known["mean"], (known["mean"] - base[0]) / max(base[1], _TRAIT[key][1]) if base else 0.0))
    return sorted(out, key=lambda x: -abs(x[2]))


def _habits(voice: dict[str, Any]) -> list[str]:
    """The figures turned into things to do, only where they say something."""
    es = voice["lang"] == "es"
    t = {k: v["mean"] for k, v in voice["traits"].items()}
    apart = {k: z for k, _, z in _stands_out(voice)}
    show = lambda k: _shown(t[k], _TRAIT[k][2], voice["lang"])  # noqa: E731
    s = voice.get("sentences", {})
    lines: list[str] = []
    say = lines.append
    if "sentence" in t:
        say(f"Frases de {show('sentence')} palabras de media; lo normal, entre {s.get('p10')} y {s.get('p90')}." if es else f"Sentences of {show('sentence')} words on average; usually between {s.get('p10')} and {s.get('p90')}.")
        if t.get("short", 0) >= 0.18:
            say(f"{show('short')} de las frases no pasan de cinco palabras, sueltas entre otras largas." if es else f"{show('short')} of the sentences have five words or fewer, loose among longer ones.")
        elif t.get("short", 1) <= 0.05:
            say("Casi nunca una frase de cinco palabras o menos." if es else "Hardly ever a sentence of five words or fewer.")
    if "paragraph" in t and abs(apart.get("paragraph", 0)) >= 0.5:
        say(f"Párrafos de unas {show('paragraph')} palabras." if es else f"Paragraphs of about {show('paragraph')} words.")
    if "semicolon" in t:
        if t["semicolon"] < 0.15:
            say("Sin punto y coma." if es else "No semicolons.")
        elif apart.get("semicolon", 0) >= 0.8:
            say(f"Usa el punto y coma ({show('semicolon')} por cada mil palabras)." if es else f"Uses semicolons ({show('semicolon')} per thousand words).")
    for key, few, many in (("exclaim", ("Sin exclamaciones.", "No exclamation marks."), ("Exclama a menudo.", "Exclaims often.")), ("ellipsis", ("Sin puntos suspensivos.", "No ellipses."), ("Deja frases en puntos suspensivos.", "Lets sentences trail off.")),
                           ("aside", ("Sin incisos entre rayas ni paréntesis.", "No asides in dashes or brackets."), ("Mete incisos entre rayas o paréntesis.", "Puts asides in dashes or brackets.")),
                           ("adverb", ("Casi sin adverbios en -mente.", "Hardly any adverbs in -ly."), ("No le molestan los adverbios en -mente.", "Does not mind adverbs in -ly.")),
                           ("like", ("Casi sin comparaciones.", "Hardly any comparisons."), ("Compara mucho («como un…», «como si…»).", "Compares a lot (“like a…”, “as if…”).")),
                           ("smaller", ("", ""), ("Usa diminutivos.", "")), ("inner", ("No dice lo que piensan o sienten: lo deja ver.", "Does not say what people think or feel: lets it be seen."), ("Entra en lo que piensan y sienten.", "Goes into what people think and feel."))):
        if key in t:
            z = apart.get(key, 0)
            low = t[key] < 0.25 if key in ("exclaim", "ellipsis", "aside") else z <= -0.7
            line = (few if low else many if z >= 0.8 else ("", ""))[0 if es else 1]
            if line:
                say(line)
    if t.get("dialogue", 0) >= 0.03:
        marks = [m for m in voice.get("marks", {})]
        mark = {"—": ("raya", "a dash"), "«": ("comillas latinas", "guillemets"), "“": ("comillas", "quotation marks"), '"': ("comillas rectas", "straight quotation marks"), "-": ("guion", "a hyphen"), "‘": ("comillas simples", "single quotation marks")}.get(marks[0] if marks else "", ("", ""))
        if mark[0 if es else 1]:
            say(f"Abre los diálogos con {mark[0]}." if es else f"Opens dialogue with {mark[1]}.")
        if "line" in t:
            say(f"Réplicas de unas {show('line')} palabras." if es else f"Lines of about {show('line')} words.")
        if "tagged" in t:
            if t["tagged"] <= 0.35:
                say(f"Casi nunca dice quién habla ({show('tagged')} de las réplicas)." if es else f"Hardly ever says who speaks ({show('tagged')} of the lines).")
            elif t["tagged"] >= 0.7:
                say("Acota casi todas las réplicas." if es else "Tags nearly every line.")
            if t.get("said", 0) >= 0.6:
                say("Para acotar, «dijo»." if es else "The tag is “said”.")
    if t.get("first", 0) >= 0.5:
        say("En primera persona." if es else "In the first person.")
    if "present" in t:
        say(("En presente." if t["present"] >= 0.65 else "En pasado." if t["present"] <= 0.35 else "") if es else ("In the present tense." if t["present"] >= 0.65 else "In the past tense." if t["present"] <= 0.35 else ""))
    if voice.get("address"):
        form, hits = next(iter(voice["address"].items()))
        if es and hits >= 5 and hits >= 0.7 * sum(voice["address"].values()):
            say({"tú": "Tutea.", "usted": "Habla de usted.", "vos": "Vosea.", "vosotros": "Usa «vosotros»."}[form])
    if apart.get("links", 0) >= 0.8:
        say("Empieza frases por «y», «pero» o «que»." if es else "Starts sentences with “and” or “but”.")
    return [x for x in lines if x]


def brief(voice: dict[str, Any], *, about: str = "", lang: Optional[str] = None, examples: int = 4, max: int = 7000) -> dict[str, Any]:
    """What to tell a model that writes for this person: habits, words, words to avoid and passages of theirs. ``about`` (what is
    going to be written) picks the passages that look most like it. ``{"text", "examples"}``, at most ``max`` characters."""
    es = ((lang or voice["lang"]) + "  ")[:2] != "en"
    who = voice.get("name") or ("esta persona" if es else "this person")
    lines = [f"Escribe con la voz de {who}. Esto es lo que hace, medido en {voice['words']} palabras suyas:" if es else f"Write in the voice of {who}. This is what they do, measured in {voice['words']} of their words:"]
    lines += ["- " + h for h in _habits(voice)]
    plain = _load_vices(voice["lang"])
    favourites = [w for w, *_ in voice.get("favourites", ())][:24]
    if favourites:
        lines.append(("- Palabras suyas, si vienen a cuento: " if es else "- Words of theirs, where they fit: ") + ", ".join(favourites) + ".")
    never = [w for w in voice.get("never", ())]
    never = ([w for w in never if w in plain] + [w for w in never if w not in plain])[:30]
    if never:
        lines.append(("- No escribe nunca: " if es else "- Never writes: ") + ", ".join(never) + ".")
    openings = [k for k, _ in voice.get("openings", ())][:6]
    if openings:
        lines.append(("- Le salen arranques como: " if es else "- Sentences tend to start like: ") + ", ".join(f"«{o}…»" if es else f"“{o}…”" for o in openings) + ".")
    if voice.get("greetings"):
        lines.append(("- Saluda así: " if es else "- Greets like this: ") + " / ".join(voice["greetings"][:3]))
    if voice.get("farewells"):
        lines.append(("- Se despide así: " if es else "- Signs off like this: ") + " / ".join(voice["farewells"][:3]))
    if voice.get("notes"):
        lines.append("- " + str(voice["notes"]).strip())
    picked = _pick(voice, about, examples)
    closing = "Fíjate en cómo suenan, no en lo que cuentan: no copies sus frases, sus nombres ni sus cosas." if es else "Look at how they sound, not at what they tell: do not copy their sentences, names or things."
    room = max - sum(len(x) + 1 for x in lines) - len(closing) - 40
    shown = []
    for x in picked:
        if len(x["text"]) + 20 > room:
            continue
        shown.append(x)
        room -= len(x["text"]) + 20
    if shown:
        lines += ["", "Así escribe:" if es else "This is how they write:"]
        for x in shown:
            lines += ["", "<<<", x["text"], ">>>"]
        lines += ["", closing]
    return {"ok": True, "text": "\n".join(lines), "examples": shown}


def _load_vices(lang: str) -> frozenset[str]:
    """Words the rules of prose already watch: the ones worth naming first among those a writer never uses."""
    text = " ".join(item["p"] for r in fam_prose._load()["rules"] if r["id"] in ("empty-word", "connector", "stock-phrase", "announce") for item in r[lang])
    return frozenset(re.findall(r"[^\W\d_]{4,}", text))


def _pick(voice: dict[str, Any], about: str, many: int) -> list[dict[str, Any]]:
    items = list(voice.get("examples") or ())
    if not about or not items:
        order = {"dialogue": 0, "scene": 1}
        kinds: dict[str, int] = {}
        out = []
        for x in items:
            if kinds.get(x["kind"], 0) < math.ceil(many / 2):
                kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1
                out.append(x)
        return sorted(out[:many], key=lambda x: order.get(x["kind"], 2))
    wanted = {_low(m.group()) for m in WORD.finditer(about) if len(m.group()) > 3}
    asked = {k for lang in ("es", "en") for k, names in _KINDS[lang].items() if wanted & set(names)}

    def fits(x: dict[str, Any]) -> float:
        words = {_low(m.group()) for m in WORD.finditer(x["text"])}
        return (2.0 if x["kind"] in asked else 0.0) + (2.5 if x.get("place") in asked else 0.0) + len(wanted & words) * 0.7
    return [x for _, _, x in sorted(((-fits(x), i, x) for i, x in enumerate(items)), key=lambda v: v[:2])][:many]


def main(argv: Optional[list[str]] = None) -> int:
    """``make FILE… --name N --genre novel`` prints a voice; ``brief VOICE --about "…"`` what to tell a model; ``compare VOICE FILE…``."""
    import argparse
    import sys
    from pathlib import Path
    parser = argparse.ArgumentParser(prog="fam_voice", description="The voice of somebody who writes, from their own texts.")
    parser.add_argument("what", choices=("make", "brief", "compare"))
    parser.add_argument("files", nargs="+")
    parser.add_argument("--name", default="")
    parser.add_argument("-g", "--genre", default="general")
    parser.add_argument("-l", "--lang", default=None)
    parser.add_argument("--about", default="")
    parser.add_argument("--examples", type=int, default=4)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    read = lambda name: Path(name).read_text(encoding="utf-8-sig", errors="replace")  # noqa: E731
    if args.what == "make":
        print(json.dumps(profile([{"text": read(f), "title": Path(f).stem} for f in args.files], name=args.name, genre=args.genre, lang=args.lang), ensure_ascii=False))
        return 0
    voice = json.loads(read(args.files[0]))
    if args.what == "brief":
        print(brief(voice, about=args.about, lang=args.lang, examples=args.examples)["text"])
        return 0
    for name in args.files[1:]:
        far = distance(read(name), voice)
        print(f"{name}: {far['verdict']}" + ("" if far["total"] is None else f" ({far['total']})"))
        for trait in far["traits"]:
            print(f"  {trait['why']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
