"""src/miniapps/words.py -- when a request is about mini apps, said without waiting for the semantic index.

Asking for a small thing («hazme un contador de lavadoras») never names the tool, and with the index cold or without its
embedder the model would not even see it. Three signs, cheap and by their shape: somebody asks for one of the things an
app can be; somebody asks to change what is in front; somebody names an app they already have.
"""
from __future__ import annotations

import re
from typing import Any, List, Set, Tuple

from src import panels

ASK = r"(?:hazme|haz|h[aá]game|cr[eé]ame|crea|m[oó]ntame|monta|prep[aá]rame|dame|ponme|necesito|quiero|querr[ií]a|me\s+vendr[ií]a\s+bien|me\s+hace\s+falta|make|build|create|give\s+me|i\s+need|i\s+want|i'd\s+like)"
THING = (r"(?:mini\s?-?app|app|apli?caci[oó]n(?:cita)?|appcita|contador|marcador|ruleta|tablero|cuenta\s+atr[aá]s|temporizador|cron[oó]metro|calculadora|sorteo|checklist|lista\s+de\s+comprobaci[oó]n|registro|"
         r"herramientita|algo\s+(?:para|que)|counter|score\s?board|wheel|countdown|timer|stopwatch|calculator|tracker|picker|packing\s+list|something\s+(?:to|that))")
MAKE_RE = re.compile(rf"\b{ASK}\b.{{0,40}}\b{THING}|\bmini\s?-?apps?\b|^\W*(?:una?|otra?|an?|the)\s+(?:mini\s?-?app|contador|marcador|ruleta|tablero|temporizador|cuenta\s+atr[aá]s|calculadora|counter|scoreboard|wheel|countdown|timer|tracker)\b", re.I)
CHANGE_RE = re.compile(r"\b(?:ponle|p[oó]nselo|a[nñ][aá]dele|qu[ií]tale|c[aá]mbiale|hazl[ae]|que\s+(?:se\s+pueda|salga|tenga|los?\s+botones|las?\s+)|add\s+(?:a|an|the)\s+\w+\s+(?:to\s+(?:it|the\s+app)|button)|make\s+(?:it|the\s+buttons))\b", re.I)
KEEP_RE = re.compile(r"\b(?:gu[aá]rdal[ao]|vuelve\s+a\s+la\s+(?:versi[oó]n|de\s+antes|anterior)|versi[oó]n\s+anterior|ll[aá]mal[ao]|save\s+(?:it|that\s+app)|go\s+back\s+to\s+the\s+(?:previous|last)|previous\s+version)\b", re.I)
_known: Tuple[Any, List[Tuple[str, Set[str]]]] = (None, [])
STOP = {"una", "uno", "los", "las", "del", "con", "para", "por", "que", "mis", "app", "the", "for", "and", "with", "mini"}


def _stems(text: str) -> Set[str]:
    return {re.sub(r"(?:es|as|os|s|a|o|e)$", "", w) for w in re.findall(r"[a-z0-9]{3,}", panels._ascii(text).lower()) if w not in STOP}  # noqa: SLF001


def _apps() -> List[Tuple[str, Set[str]]]:
    """`(session, words of the name)` of each app; read again when one is made, renamed or removed."""
    global _known
    from . import store
    try:
        root = panels.root()
        stamp = (str(root), tuple(sorted((d.name, (d / "panel.json").stat().st_mtime_ns) for d in root.iterdir() if (d / "panel.json").is_file())))
        if stamp != _known[0]:
            _known = (stamp, [(str(a["session"] or ""), _stems(str(a["name"]))) for a in store.list_apps()])
        return _known[1]
    except Exception:  # noqa: BLE001 - the words of the request are enough
        return []


def tools_for(query: str, session: str = "") -> Set[str]:
    """The mini app tools a request needs in front, or none. A conversation that made an app goes on talking about it."""
    query, out = str(query or "")[:2000], set()
    if MAKE_RE.search(query):
        out |= {"miniapp_make", "miniapp_list"}
    known = _apps()
    if known:
        if CHANGE_RE.search(query):
            out |= {"miniapp_change"}
        if KEEP_RE.search(query):
            out |= {"miniapp_keep"}
        said = _stems(query)
        if any(name and name <= said or session and own == session for own, name in known) or re.search(r"\b(?:la|mi|esa|esta|the|my|that)\s+(?:mini\s?-?)?app\b", query, re.I):
            out |= {"miniapp_data", "miniapp_change", "miniapp_list", "miniapp_keep"}
    return out
