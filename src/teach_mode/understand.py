"""From a task shown once to a procedure: what was fixed, what belonged to that case, which steps are really a tool an app
already has, and how each step is checked.

Works on what Baird recorded (``demo_get``) and on the tools of the connected apps. Rules decide; a model, when there is one,
only names things and settles what the rules leave open (`suggest`). Nothing here runs a step."""
from __future__ import annotations

import datetime as dt
import difflib
import json
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from src.procedures.program import NUMBER_FORMATS, convert, fold, number, same
from src.hoard_link.text import slugify

VALUE_ACTIONS = ("type", "select", "file")
_ALWAYS = re.compile(r"\b(siempre|fij[oa]s?|no cambian?|nunca cambian?|igual(es)?|constante|always|never changes?|fixed|(the )?same)\b")
_CHANGES = re.compile(r"\b(cambian?|varian?|depende|segun|distint[oa]s?|diferentes?|el que toque|la que toque|lo que toque|cada (vez|mes|semana|dia|ano|cliente|factura|caso)|"
                      r"changes?|varies|vary|depends?|different|each (time|month|week|day|case)|every (time|month|week|day))\b")
_NOT_PART = re.compile(r"\b(esto no (cuenta|vale|es)|me he equivocado|me equivoque|olvida(lo| esto| eso)?|ignora(lo| esto| eso)?|sin querer|por error|"
                       r"ignore (this|that)|my mistake|by mistake|wrong one|that does not count|this does not count)\b")
_CHECKBOX_WORDS = ("casilla", "check", "marca", "checkbox", "box", "tick")
_SAVED = re.compile(r"\b(guardad|anadid|cread|enviad|registrad|borrad|eliminad|actualizad|completad|confirmad|hech|recibid|correct|exito|gracias|saved|added|created|sent|"
                    r"registered|deleted|removed|updated|completed|confirmed|done|received|success|thank)", re.I)
_BUTTON_LINE = re.compile(r"^(guardar|cancelar|aceptar|save|cancel|ok)( (guardar|cancelar|aceptar|save|cancel|ok))*$")

#: Words two people use for the same field.
SYNONYMS = [set(g.split()) for g in (
    "title titulo nombre name concepto concept asunto subject summary descripcion description texto text what que",
    "due date fecha vence vencimiento deadline plazo when cuando day dia expires caduca", "amount importe total cantidad price precio value valor coste cost",
    "notes note nota notas comment comments comentario comentarios observaciones detalle detail", "supplier proveedor vendor payee company empresa merchant comercio store tienda",
    "category categoria type tipo kind clase", "url link enlace direccion href", "person persona contact contacto who quien", "quantity cantidad qty unidades units",
    "tags etiquetas labels", "recurring domiciliada direct debit periodica", "start inicio from desde", "end fin until hasta", "email correo mail", "phone telefono movil",
    "place lugar location sitio address")]
_VERBS = {"POST": ("add", "create", "new", "save", "register", "insert", "crear", "anadir", "nuevo", "log", "record", "from"),
          "PUT": ("update", "edit", "set", "save", "change", "patch", "move", "mark", "complete", "done"),
          "DELETE": ("delete", "remove", "discard", "borrar", "quitar")}
_VERBS["PATCH"] = _VERBS["PUT"]
_READS = ("list", "get", "search", "find", "all", "overview", "browse")


def words(text: Any) -> List[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(text or ""))
    return [w for w in re.split(r"[^a-z0-9ñ]+", fold(text)) if w]


def stem(word: str) -> str:
    """Singular and plural alike: invoice/invoices, papel/papeles, entry/entries."""
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and len(word) > 3 and not word.endswith("ss"):
        word = word[:-1]
    return word[:-1] if word.endswith("e") and len(word) > 3 else word


def _t(lang: str, es: str, en: str) -> str:
    return en if lang == "en" else es


# ── What the person said ─────────────────────────────────────────────────

def clauses(said: Iterable[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    """Each phrase cut at its commas, with what it says about the values it names: ``changes``, ``always`` or nothing."""
    out = []
    for row in said:
        for part in re.split(r"[.;,:]|\b(?:pero|aunque|but|and the|mientras que)\b", str(row.get("text") or "")):
            text = fold(part)
            if text:
                out.append((text, "always" if _ALWAYS.search(text) else "changes" if _CHANGES.search(text) else ""))
    return out


def spoken(label: str, action: str, said_here: Sequence[Tuple[str, str]], said: Sequence[Tuple[str, str]]) -> str:
    """What was said about a field: by its name anywhere, or «esto…» while doing it."""
    name = [stem(w) for w in words(label) if len(w) > 2]
    for text, verdict in said:
        if verdict and name and all(any(stem(t) == n for t in words(text)) for n in name[:3]):
            return verdict
        if verdict and action in ("check", "uncheck") and any(w in words(text) for w in _CHECKBOX_WORDS):
            return verdict
    for text, verdict in said_here:
        if verdict and re.match(r"(y |and )?(esto|este|esta|this|it)\b", text):
            return verdict
    return ""


# ── Cleaning up ──────────────────────────────────────────────────────────

def useful(demo: Mapping[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The steps that belong to the task and the ones left out, each with why."""
    lang, kept, out = demo.get("language") or "es", [], []
    steps = [dict(s) for s in demo.get("steps") or ()]
    last = max((i for i, s in enumerate(steps) if s.get("commit")), default=None)
    for i, step in enumerate(steps):
        why = ""
        if step.get("idle"):
            why = _t(lang, "No cambió nada", "It changed nothing")
        elif any(_NOT_PART.search(fold(t)) for t in step.get("said") or ()):
            why = _t(lang, "Dijiste que no contaba", "You said it did not count")
        elif last is not None and i > last:
            why = _t(lang, "Solo se mira el resultado", "It only looks at the result")
        (out.append({"n": step["n"], "why": why}) if why else kept.append(step))
    return kept, out


def segments(steps: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """The steps up to each one that leaves something done."""
    out: List[List[Dict[str, Any]]] = [[]]
    for step in steps:
        out[-1].append(step)
        if step.get("commit"):
            out.append([])
    return [s for s in out if s]


# ── Values ───────────────────────────────────────────────────────────────

def written_as(value: Any, wanted: str) -> Optional[Tuple[str, Any, str]]:
    """How a text is a number or a date: ``(type, plain value, format)``; None when it is just text."""
    text = str(wanted).strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return "date", text, "date"
    if re.fullmatch(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}", text):
        for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
            try:
                day = dt.datetime.strptime(text, pattern).date()
            except ValueError:
                continue
            return "date", day.isoformat(), pattern
    if re.fullmatch(r"[-−]?[\d.,\s]*\d(\s?(€|EUR|\$|£))?", text) and not re.fullmatch(r"0\d+|\d{9,}", text):
        plain = number(text)
        if plain is not None:
            plain = int(plain) if plain == int(plain) else plain
            for how in sorted(NUMBER_FORMATS, key=lambda f: f in ("es", "en", "es_trim", "en_trim")):     # no thousands mark unless it was written
                try:
                    if convert(plain, how) == text:
                        return "number", plain, "" if how == "text" else how
                except Exception:  # noqa: BLE001 - this format does not write numbers like that
                    continue
    return None


_TOKENS = {"date": re.compile(r"(?<![\w/-])(?:\d{4}-\d\d-\d\d|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})(?![\w/-])"), "number": re.compile(r"(?<![\w.,/-])[-−]?\d[\d.,]*\d(?![\w/-])")}


def _spot(cell: str, value: str) -> Tuple[Any, str]:
    """Where a text says a value, and how to write it as the person did when the page writes it in another way («15/01/2027» for 2027-01-15)."""
    exact = re.search(r"(?<!\w)" + r"\s+".join(map(re.escape, value.split())) + r"(?!\w)", cell, re.I)
    if exact:
        return exact, ""
    shape = written_as("", value)
    for token in _TOKENS[shape[0]].finditer(cell) if shape and shape[0] in _TOKENS else ():
        other = written_as("", token.group(0))
        if other and other[:2] == shape[:2]:
            return token, shape[2] if shape[2] and (shape[0] == "number" or shape[2] == "date") else ""
    return None, ""


class Values:
    """The values of the case: each one is a parameter, a constant, today's date or something read on another page."""

    def __init__(self, demo: Mapping[str, Any], others: Sequence[Mapping[str, Any]], answers: Mapping[str, Any], choices: Mapping[str, Any]):
        self.lang = demo.get("language") or "es"
        self.title = str(demo.get("title") or "")
        self.day = str(demo.get("started_at") or "")[:10]
        self.said = clauses(demo.get("said") or ())
        self.others, self.answers, self.choices = others, answers, choices
        self.params: List[Dict[str, Any]] = []
        self.kinds: Dict[int, Dict[str, Any]] = {}
        self.pages: List[Dict[str, Any]] = []
        self.signin: set = set()        # steps of getting into the page

    # -- evidence --
    def _elsewhere(self, step: Mapping[str, Any]) -> Optional[bool]:
        """Whether another demonstration of the same task used another value here (None: it does not say)."""
        name, seen = fold((step.get("target") or {}).get("name")), None
        for demo in self.others:
            for other in demo.get("steps") or ():
                if other["action"] in (step["action"], {"check": "uncheck", "uncheck": "check"}.get(step["action"])) and fold((other.get("target") or {}).get("name")) == name:
                    if other["action"] != step["action"] or not same(other.get("value"), step.get("value")):
                        return True
                    seen = False
        return seen

    def _source(self, value: Any, before: int) -> Optional[Dict[str, Any]]:
        """The line of an earlier page the value was copied from, with the words before it."""
        wanted = fold(value)
        if len(re.sub(r"\W", "", wanted)) < 3:
            return None
        for page in reversed(self.pages):
            if page["n"] >= before:
                continue
            for line in page["text"].splitlines():
                cells = [c.strip() for c in line.split("  ") if c.strip()]
                for i, cell in enumerate(cells):
                    at, how = _spot(cell, str(value))
                    if not at:
                        continue
                    anchor = cell[:at.start()].strip() or (cells[i - 1] if i else "")
                    if len(re.sub(r"[\W\d]", "", anchor)) < 3 or fold(anchor) == wanted:
                        continue
                    rest = cell[at.end():].strip()
                    shape = written_as("", str(value))
                    kind = shape[0] if shape and shape[0] in ("number", "date") else "line"
                    if kind == "number" and re.search(r"[€$£]", str(value)):
                        kind = "money"
                    if kind == "line" and (rest or i < len(cells) - 1):
                        continue
                    return {"page": page["n"], "after": anchor, "kind": kind, **({"as": how} if how else {})}
        return None

    # -- decision --
    def of(self, step: Mapping[str, Any]) -> Dict[str, Any]:
        """``{"kind": "param"|"constant"|"today"|"read"|"secret", ...}`` with ``why`` and the reference that stands for it."""
        n = step["n"]
        if n in self.kinds:
            return self.kinds[n]
        target = step.get("target") or {}
        value = step.get("value") if step["action"] not in ("check", "uncheck") else step["action"] == "check"
        label = str(target.get("name") or target.get("auto") or "dato")
        here = clauses([{"text": t} for t in step.get("said") or ()])
        choice = self.choices.get(str(n)) or self.choices.get(fold(label))
        said = spoken(label, step["action"], here, self.said)
        other = self._elsewhere(step)
        source = self._source(value, n) if isinstance(value, str) else None
        shape = written_as("", value) if isinstance(value, str) else None
        if step.get("secret"):
            out = {"kind": "secret", "why": _t(self.lang, "La escribes tú", "You type it")}
            self.kinds[n] = out
            return out
        if choice in ("param", "constant"):
            verdict, why, code = choice, _t(self.lang, "Lo has dicho tú", "You said so"), "answered"
        elif n in self.signin:
            verdict, why, code = "constant", _t(self.lang, "Es con lo que entras", "It is what you sign in with"), "signin"
        elif said:
            verdict, why, code = ("constant" if said == "always" else "param"), _t(self.lang, "Lo dijiste al enseñarlo", "You said it while showing it"), "said"
        elif other is not None:
            verdict, code = ("param", "differs") if other else ("constant", "same")
            why = _t(self.lang, "Cambia de una demostración a otra", "It changes between demonstrations") if other else _t(self.lang, "Igual en las dos demostraciones", "The same in both demonstrations")
        elif source is not None:
            verdict, code, why = "read", "read", _t(self.lang, f"Se copia de la página, junto a «{source['after']}»", f"Copied from the page, next to “{source['after']}”")
        elif shape and shape[0] == "date" and shape[1] == self.day:
            verdict, code, why = "today", "today", _t(self.lang, "Era la fecha de hoy", "It was today's date")
        elif isinstance(value, bool):
            verdict, code, why = "constant", "left", _t(self.lang, "Se deja igual", "Left as it was")
        else:
            verdict, code, why = "param", "case", _t(self.lang, "Es un dato del caso", "It belongs to the case")
        out: Dict[str, Any] = {"kind": verdict, "why": why, "because": code, "label": label, "value": value, "n": n}
        if verdict == "param":
            out["param"], out["ref"] = self._param(label, value, shape, step)
        elif verdict == "today":
            out["ref"] = {"$date": 0, "format": "%Y-%m-%d" if shape[2] == "date" else shape[2]}
        elif verdict == "read":
            out["source"] = source
        else:
            out["ref"] = value
        self.kinds[n] = out
        return out

    def _param(self, label: str, value: Any, shape: Any, step: Mapping[str, Any]) -> Tuple[str, Any]:
        kind, plain, how = shape if shape else ("bool" if isinstance(value, bool) else "path" if step["action"] == "file" else "text", value, "")
        for p in self.params:       # the same figure written twice is one datum
            if same(p["example"], plain) and (fold(p["description"]) == fold(label) or len(str(plain)) >= 5):
                return p["name"], self._ref(p["name"], how)
        base = slugify(label).replace("-", "_")[:40].strip("_") or "dato"
        base = base if re.match(r"[a-z_]", base) else "dato_" + base
        name, k = base, 2
        while any(p["name"] == name for p in self.params):
            name, k = f"{base}_{k}", k + 1
        row: Dict[str, Any] = {"name": name, "type": kind, "example": plain, "required": True, "description": label}
        options = [o for o in step.get("options") or () if o]
        if step["action"] == "select" and options:
            row["choices"] = options
            codes = {l: c for l, c in zip(options, step.get("codes") or ()) if c}
            if codes and any(l != c for l, c in codes.items()):
                row["codes"] = codes
        if isinstance(value, bool):
            row.update(required=False, default=value)
        self.params.append(row)
        return name, self._ref(name, how)

    @staticmethod
    def _ref(name: str, how: str) -> Dict[str, Any]:
        return {"$input": name, **({"as": how} if how else {})}

    def swap(self, text: str) -> Any:
        """A label or message with the case's values replaced by their parameters."""
        parts: List[Any] = [text]
        for value in sorted((v for v in self.kinds.values() if v["kind"] == "param" and isinstance(v["value"], str) and len(v["value"]) >= 3),
                            key=lambda v: -len(v["value"])):
            fresh: List[Any] = []
            for part in parts:
                if not isinstance(part, str):
                    fresh.append(part)
                    continue
                bits = re.split(r"(?<!\w)" + re.escape(value["value"]) + r"(?!\w)", part, flags=re.I)
                for i, bit in enumerate(bits):
                    if i:
                        fresh.append(value["ref"])
                    if bit:
                        fresh.append(bit)
            parts = fresh
        if all(isinstance(p, str) for p in parts):
            return text
        return parts[0] if len(parts) == 1 else {"$text": parts}


_ORDERS = {"poner": "pon", "hacer": "haz", "decir": "di", "tener": "ten", "venir": "ven", "salir": "sal", "ir": "ve", "cerrar": "cierra", "pedir": "pide", "mover": "mueve",
           "encontrar": "encuentra", "empezar": "empieza", "contar": "cuenta", "renovar": "renueva", "devolver": "devuelve", "recordar": "recuerda", "probar": "prueba",
           "mostrar": "muestra", "comprobar": "comprueba", "elegir": "elige", "corregir": "corrige", "repetir": "repite", "seguir": "sigue", "enviar": "envía", "vaciar": "vacía"}


def ordered(title: str, lang: str = "es") -> str:
    """«Apuntar una factura» as it is asked for: «Apunta una factura»."""
    verb, _, rest = title.partition(" ")
    word = fold(verb)
    if lang == "en" or not re.fullmatch(r"\w+[aei]r", word):
        return title
    said = _ORDERS.get(word) or word[:-2] + ("a" if word.endswith("ar") else "e")
    return (said.capitalize() if verb[:1].isupper() else said) + (f" {rest}" if rest else "")


# ── The tool that does the same ──────────────────────────────────────────

def _flat(sent: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(sent, Mapping):
        for k, v in sent.items():
            if isinstance(v, Mapping):
                out.update(_flat(v))
            elif v not in (None, "", [], False):
                out[str(k)] = v
    return out


def _alike(prop: str, key: str, described: str = "") -> float:
    a, b = [stem(w) for w in words(prop)], [stem(w) for w in words(key)]
    if not a or not b:
        return 0.0
    if a == b or "".join(a) == "".join(b):
        return 1.0
    shared = len(set(a) & set(b)) / len(set(a) | set(b))
    if shared >= 0.5:
        return 0.85
    stems = [{stem(w) for w in g} for g in SYNONYMS]
    if any(set(a) & g and set(b) & g for g in stems):
        return 0.7
    if described and all(w in {stem(x) for x in words(described)} for w in b):
        return 0.6
    return 0.9 * r if (r := difflib.SequenceMatcher(None, "".join(a), "".join(b)).ratio()) >= 0.85 else 0.0


def _fits(value: Any, prop: Mapping[str, Any]) -> bool:
    kinds = prop.get("type") or [x.get("type") for x in prop.get("anyOf") or () if isinstance(x, Mapping)]
    kinds = [kinds] if isinstance(kinds, str) else list(kinds or [])
    options = prop.get("enum")
    if options:
        return any(fold(o) == fold(value) for o in options)
    if not kinds:
        return True
    if isinstance(value, bool):
        return "boolean" in kinds
    if isinstance(value, (int, float)):
        return bool({"number", "integer", "string"} & set(kinds))
    if isinstance(value, str):
        return "string" in kinds or (bool({"number", "integer"} & set(kinds)) and number(value) is not None)
    return isinstance(value, list) and "array" in kinds


def _is_id(prop: str) -> bool:
    return words(prop)[-1:] in (["id"], ["ref"]) or prop == "id"


def _opaque(value: Any) -> bool:
    """An identifier made by a program: it names one record, so repeating it would touch that same record again."""
    text = str(value) if isinstance(value, str) else ""
    return bool(re.fullmatch(r"[a-z]{1,8}[_-][0-9a-zA-Z]{8,}|[0-9a-f]{8,}|[0-9a-f-]{32,36}|[0-9A-HJKMNP-TV-Z]{26}", text) and re.search(r"\d", text))


def _names_a_record(key: str, value: Any, tool: Mapping[str, Any], typed: Sequence[Mapping[str, Any]]) -> bool:
    """An argument that says which record the tool works on. Its looks may not tell («t_admanehjdknd»), its part in the call does:
    it is called like what the tool is about, and it is neither written by the person nor one of the values the tool lists."""
    if _opaque(value) or _is_id(key):
        return True
    if not isinstance(value, str) or len(value) < 6 or re.search(r"\s", value) or any(corresponds(t, value) for t in typed):
        return False
    listed = json.dumps(((tool.get("input_schema") or {}).get("properties") or {}).get(key) or {}, ensure_ascii=False)
    return f'"{value}"' not in listed and bool({stem(w) for w in words(key)} & {stem(w) for w in words(tool["name"])})


def called(request: Mapping[str, Any], tools: Sequence[Mapping[str, Any]]) -> Tuple[Optional[str], Dict[str, Any]]:
    """What a page sent. The family's own pages call their tools by name (``{"name", "arguments"}``): then it is said outright."""
    sent = request.get("sent")
    if isinstance(sent, Mapping) and isinstance(sent.get("arguments"), Mapping) and any(t["name"] == sent.get("name") for t in tools):
        return str(sent["name"]), {k: v for k, v in sent["arguments"].items() if v not in (None, "", [], False)}
    return None, _flat(sent)


def _changes(request: Mapping[str, Any], tools: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a page's request left something changed. The family's pages also read by calling a tool, and the app says which ones only read."""
    if request["method"] in ("GET", "HEAD", "OPTIONS") or int(request.get("status") or 0) >= 400:
        return False
    direct = called(request, tools)[0]
    return not (direct and next(t for t in tools if t["name"] == direct).get("read_only"))


def _request_key(request: Mapping[str, Any]) -> str:
    """A request as Baird names it to let it through a rehearsal."""
    sent = request.get("sent")
    tool = f"#{sent['name']}" if isinstance(sent, Mapping) and isinstance(sent.get("name"), str) and isinstance(sent.get("arguments"), Mapping) else ""
    return f"{request['method']} {urlsplit(request['url']).path}{tool}"


def corresponds(typed: Mapping[str, Any], value: Any) -> bool:
    """Whether a value the page sent is the one the person wrote or chose, whatever its shape."""
    mine = typed["value"]
    if same(mine, value) or fold(mine) == fold(value) or (typed.get("option") not in (None, "") and str(typed["option"]) == str(value)):
        return True
    if isinstance(mine, bool) or isinstance(value, bool):
        return False
    if number(mine) is not None and number(mine) == number(value):
        return True
    shape = written_as("", mine) if isinstance(mine, str) else None
    return bool(shape and shape[0] == "date" and str(value)[:10] == shape[1])


def match_tool(request: Mapping[str, Any], typed: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """The app's tools that do what a page's request did, best first: ``{tool, score, args: {prop: sent key}, lost, missing}``.
    ``typed`` are the fields the person filled in: ``{"label", "value"}``."""
    direct, sent = called(request, tools)
    if direct:
        tool = next(t for t in tools if t["name"] == direct)
        schema = tool.get("input_schema") or {}
        about = {stem(w) for w in words(direct)}
        records = sorted((k for k in sent if _names_a_record(k, sent[k], tool, typed)), key=lambda k: (not {stem(w) for w in words(k)} & about, not _opaque(sent[k])))
        ident = records[0] if records else None
        given = {k: k for k in sent if k != ident}
        # A second record of that day cannot be looked up: the call would always touch the same one.
        missing = [p for p in schema.get("required") or () if p not in sent and p != "reason"] + records[1:]
        return [{"tool": direct, "score": 1.0, "args": given, "lost": [], "missing": missing, "id_param": ident, "id": sent.get(ident) if ident else None}]
    path = [p for p in urlsplit(str(request.get("url") or "")).path.split("/") if p and p != "api"]
    ident = next((p for p in reversed(path) if re.search(r"\d", p) or len(p) >= 20 or re.fullmatch(r"[a-z]{1,3}_[0-9a-z]{8,}", p)), None)
    nouns = {stem(w) for p in path if p != ident for w in words(p)}
    verbs = _VERBS.get(str(request.get("method") or "POST").upper(), ())
    out = []
    for tool in tools:
        name = [stem(w) for w in words(tool["name"])]
        if tool.get("read_only") or (set(name) & {stem(r) for r in _READS} and not set(name) & {stem(v) for v in verbs}):
            continue
        schema = tool.get("input_schema") or {}
        props, required = schema.get("properties") or {}, list(schema.get("required") or ())
        pairs = []
        for key, value in sent.items():
            labels = [t["label"] for t in typed if corresponds(t, value)]
            for prop, spec in props.items():
                if _fits(value, spec):
                    score = max([_alike(prop, key, spec.get("description") or "")] + [0.95 * _alike(prop, l, spec.get("description") or "") for l in labels])
                    if score:
                        pairs.append((score, prop, key))
        args: Dict[str, str] = {}
        total = 0.0
        for score, prop, key in sorted(pairs, key=lambda p: -p[0]):
            if prop not in args and key not in args.values():
                args[prop] = key
                total += score
        lost = [k for k in sent if k not in args.values()]
        missing = [p for p in required if p not in args and p != "reason" and "default" not in (props.get(p) or {})] + [p for p, key in args.items() if _opaque(sent[key])]
        points_to = None
        if ident is not None:
            points_to = next((p for p in props if p not in args and _is_id(p)), None)
            if points_to in missing:
                missing.remove(points_to)
        noun = len(nouns & set(name)) / max(1, len({n for n in nouns if n not in {stem(v) for v in verbs}})) if nouns else 0
        noun = max(noun, 0.6 if nouns & {stem(w) for w in words(tool.get("description"))[:30]} else 0)
        verb = 1.0 if set(name) & {stem(v) for v in verbs} else 0.3
        coverage = total / len(sent) if sent else (1.0 if points_to else 0.0)
        points = 0.5 * coverage + 0.3 * min(1.0, noun) + 0.2 * verb - 0.25 * len(missing)
        if points > 0.3:
            out.append({"tool": tool["name"], "score": round(points, 3), "args": args, "lost": lost, "missing": missing, "id_param": points_to, "id": ident})
    return sorted(out, key=lambda r: -r["score"])[:5]


def other_rows(rows: Sequence[Mapping[str, Any]], field: str, cell: Any) -> List[str]:
    """The other records of a list by name, to rehearse with one that exists."""
    names = [str(r[field]) for r in rows if isinstance(r, Mapping) and isinstance(r.get(field), str) and fold(r[field]) != fold(cell)]
    return [n for n in dict.fromkeys(names) if names.count(n) == 1][:5]


def id_lookup(ident: str, cells: Sequence[str], answers: Sequence[Tuple[str, Any]]) -> Optional[Dict[str, Any]]:
    """Where an app's own list says the id of the row the person pressed: ``{tool, in, field, value, at}``."""
    def lists(value: Any, path: str = "") -> Iterable[Tuple[str, List[Any]]]:
        if isinstance(value, list) and value and isinstance(value[0], Mapping):
            yield path, value
        elif isinstance(value, Mapping):
            for k, v in value.items():
                yield from lists(v, f"{path}/{k}")
    for tool, answer in answers:
        for path, rows in lists(answer):
            row = next((r for r in rows if isinstance(r, Mapping) and str(r.get("id")) == str(ident)), None)
            if row is None:
                continue
            for cell in cells:
                field = next((k for k, v in row.items() if k != "id" and isinstance(v, (str, int, float)) and not isinstance(v, bool) and fold(v) == fold(cell)), None)
                if field and sum(1 for r in rows if fold(r.get(field)) == fold(cell)) == 1:
                    return {"tool": tool, "in": path, "field": f"/{field}", "value": cell, "at": "/id", "others": other_rows(rows, field, cell)}
    return None


# ── The plan ─────────────────────────────────────────────────────────────

def _stable(lines: Sequence[str], values: "Values") -> List[str]:
    """What a screen said that will be said again with other data: a run of words without figures nor values, the one that says it was saved or the longest."""
    out = []
    known = [fold(v["value"]) for v in values.kinds.values() if isinstance(v.get("value"), str) and len(str(v["value"])) >= 3]
    for line in lines:
        text = fold(line)
        if _BUTTON_LINE.match(text):
            continue
        for value in known:
            text = text.replace(value, "\n")
        runs = [r.strip(" .,:;-–·()«»\"'") for r in re.split(r"[\n\d]+|[^\w\sñ]", text)]
        best = max(runs, key=lambda r: (bool(_SAVED.search(r)), len(r)), default="")
        if len(best) >= 4 and best not in out:
            out.append(best)
    return out


def _target(step: Mapping[str, Any], values: Values) -> Dict[str, Any]:
    target = {k: v for k, v in (step.get("target") or {}).items() if k in ("role", "name", "in", "auto", "type", "nth", "of")}
    row = (step.get("target") or {}).get("row") or []
    if target.get("name"):
        target["name"] = values.swap(target["name"])
    if target.get("in"):
        target["in"] = [values.swap(b) for b in target["in"]]
    anchor = values.kinds.get(-step["n"])
    if row and (target.get("of") or anchor):
        if is_row(step):
            target.pop("name", None)        # its name is all its cells together, and most of them are of that day
        target.update(row=[anchor["ref"] if anchor else row[0]], anchored=True)
        target.pop("nth", None), target.pop("of", None)
    return target


def is_row(step: Mapping[str, Any]) -> bool:
    """A press on a whole row, to choose it."""
    target = step.get("target") or {}
    return target.get("role") in ("row", "listitem", "treeitem") and bool(target.get("row"))


def chosen_row(steps: Sequence[Mapping[str, Any]], step: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The row a step works on: its own, or the last one chosen before it in the same page when the button is in a panel beside the list."""
    if (step.get("target") or {}).get("row"):
        return step
    earlier = [s for s in steps if s["n"] < step["n"] and is_row(s) and _place(s)[:1] == _place(step)[:1]]
    return earlier[-1] if earlier else None


def _row_value(step: Mapping[str, Any], values: Values) -> None:
    """A press on one row of several: the row is a datum of the case («the one of Eléctrica Norte»)."""
    target = step.get("target") or {}
    cells = [c for c in target.get("row") or () if len(fold(c)) >= 3]
    if not cells or not (target.get("of") or step.get("commit") or is_row(step)):
        return
    typed = {fold(v["value"]) for v in values.kinds.values() if isinstance(v.get("value"), str)}
    cell = next((c for c in cells if fold(c) in typed), None) or next((c for c in cells if not re.search(r"\d", c)), cells[0])
    known = next((v for v in values.kinds.values() if v.get("ref") is not None and fold(v.get("value")) == fold(cell)), None)
    if known:
        values.kinds[-step["n"]] = known
        return
    fake = {"n": -step["n"], "action": "type", "value": cell, "target": {"name": _t(values.lang, "Cuál", "Which one")}, "said": step.get("said") or ()}
    values.of(fake)


def build(demo: Mapping[str, Any], *, tools: Mapping[str, Sequence[Mapping[str, Any]]], others: Sequence[Mapping[str, Any]] = (), answers: Mapping[str, Any] = {},
          choices: Mapping[str, Any] = {}, lookups: Mapping[str, Any] = {}, act: Mapping[str, str] = {}, session: str = "") -> Dict[str, Any]:
    """The whole reading of a demonstration.

    ``tools``: by service, the tools of the app behind a page. ``answers``: what the person answered to earlier questions, by question id.
    ``choices``: by step number or field name, ``param`` or ``constant``. ``lookups``: by step number, what `id_lookup` found.
    ``act``: how Baird's ``demo_act`` is called (``{"tool": …}`` or ``{"app": "baird", "tool": "demo_act"}``)."""
    lang = demo.get("language") or "es"
    steps, dropped = useful(demo)
    for i, step in enumerate(steps):        # a press that only read through a tool saves nothing
        sent = [r for r in step.get("requests") or () if r["method"] not in ("GET", "HEAD", "OPTIONS")]
        if step.get("commit") and sent and not any(_changes(r, tools.get(step["window"].get("service")) or ()) for r in sent):
            steps[i] = {**step, "commit": False}
    questions: List[Dict[str, Any]] = []
    for i, step in enumerate(steps):        # some windows do not let what is typed in them be read
        if step.get("unread") and not step.get("secret"):
            name = str((step.get("target") or {}).get("name") or _t(lang, "esa ventana", "that window"))
            steps[i] = {**step, "value": str(answers.get(f"typed:{step['n']}") or "")}
            if not steps[i]["value"]:
                questions.append({"id": f"typed:{step['n']}", "options": [], "question": _t(lang, f"No se puede leer lo que escribiste en «{name}». ¿Qué era?",
                                                                                          f"What you typed in “{name}” cannot be read. What was it?")})
    values = Values(demo, others, answers, choices)
    values.signin = set().union(*(_Screen._login(part) for part in segments(steps)))
    values.pages = [{"n": s["n"], "text": s["text"], "origin": s["window"].get("origin")} for s in demo.get("steps") or () if s.get("text")]
    for step in steps:
        if step["action"] in VALUE_ACTIONS or step["action"] in ("check", "uncheck"):
            values.of(step)
    for step in steps:
        if step["action"] in ("click", "dblclick", "rightclick", "check", "uncheck"):
            _row_value(step, values)
    for step in steps:
        source = chosen_row(steps, step) if step.get("commit") else None
        if source is not None and source is not step and -source["n"] in values.kinds:
            values.kinds.setdefault(-step["n"], values.kinds[-source["n"]])
    program: List[Dict[str, Any]] = []
    origin: Dict[str, List[int]] = {}
    replaced: List[Dict[str, Any]] = []
    quiet = sorted({_request_key(r) for s in steps if not s.get("commit") for r in s.get("requests") or () if r["method"] != "GET"})
    screen = _Screen(values, act or {"app": "baird", "tool": "demo_act"}, session or "demo", lang, quiet)

    def add(row: Dict[str, Any], numbers: Sequence[int]) -> None:
        base = slugify(row.pop("_id", "") or row["label"][lang])[:36].strip("-") or "paso"
        sid, k = base, 2
        while sid in origin:
            sid, k = f"{base}-{k}", k + 1
        row["id"] = sid
        origin[sid] = list(numbers)
        program.append(row)

    for part in segments(steps):
        last = part[-1]
        use = _tool_for(part, last, values, tools, answers, lookups, questions, lang) if last.get("commit") else None
        needed = {v["source"]["page"] for s in part if (v := values.kinds.get(s["n"])) and v["kind"] == "read"}
        if use:
            here = last["window"].get("origin")
            reading = [s for s in part if s["window"].get("origin") != here] if needed else []
            for row, numbers in screen.steps(reading, needed):
                add(row, numbers)
            for row in use["steps"](screen):
                add(row, [s["n"] for s in part if s["window"].get("origin") == here])
            replaced.append({"steps": [s["n"] for s in part if s["window"].get("origin") == here], "tool": use["tool"], "service": last["window"].get("service"), "why": use["why"]})
            dropped += [{"n": s["n"], "why": _t(lang, "No se usó nada de esa página", "Nothing from that page was used")} for s in part
                        if s["window"].get("origin") != here and not needed]
            screen.away()
        else:
            for row, numbers in screen.steps(part, needed):
                add(row, numbers)
    if any(s.get("commit") for s in steps) and not values.params and "same" not in answers:
        questions.append({"id": "same", "question": _t(lang, "¿Algo de esto cambia de una vez a otra?", "Does anything here change from one time to the next?"),
                          "options": [_t(lang, "No, siempre es igual", "No, it is always the same")] + [v["label"] for v in values.kinds.values() if v["kind"] == "constant"][:5]})
    used = {r for row in program for r in re.findall(r'"\$input": "(\w+)"', json.dumps(row))}
    params = [{k: v for k, v in p.items() if k != "codes"} for p in values.params if p["name"] in used]
    title = str(demo.get("title") or _t(lang, "Tarea", "Task"))
    asked = [p for p in params if p["required"]]
    which = [p for p in asked if p["description"] == _t(lang, "Cuál", "Which one")]
    rest = [p for p in asked if p not in which]
    phrase = title + "".join(f": {{{p['name']}}}" for p in which[:1]) + (" " + _t(lang, "con ", "with ") + ", ".join(f"{fold(p['description'])} {{{p['name']}}}" for p in rest) if rest else "")
    answer = _t(lang, "Hecho", "Done") + (": " + ", ".join(f"{p['description']} {{{{{p['name']}{'|date_es' if p['type'] == 'date' and lang != 'en' else ''}}}}}" for p in params) if params else "") + "."
    return {"name": title, "intent": title, "phrases": list(dict.fromkeys([ordered(phrase, lang), phrase])), "params": params, "steps": program, "answer": {"text": answer}, "from": origin,
            "values": [{k: v[k] for k in ("n", "label", "value", "kind", "why", "because", "param") if k in v} for v in sorted({id(v): v for v in values.kinds.values()}.values(), key=lambda v: abs(v.get("n", 0))) if "label" in v],
            "dropped": sorted(dropped, key=lambda d: d["n"]), "replaced": replaced, "questions": questions}


def _tool_for(part: Sequence[Mapping[str, Any]], last: Mapping[str, Any], values: Values, tools: Mapping[str, Sequence[Mapping[str, Any]]], answers: Mapping[str, Any],
              lookups: Mapping[str, Any], questions: List[Dict[str, Any]], lang: str) -> Optional[Dict[str, Any]]:
    """The app's tool that replaces the presses of a segment, or None to repeat them on screen."""
    service = last["window"].get("service")
    offered = list(tools.get(service) or ()) if service else []
    writes = [r for r in last.get("requests") or () if _changes(r, offered)]
    if not offered or len(writes) != 1:
        return None
    request = writes[0]
    filled = [{"label": v["label"], "value": v["value"], "n": s["n"], "option": s.get("option")} for s in part if (v := values.kinds.get(s["n"])) and "value" in v and v["value"] is not False]
    ranked = match_tool(request, filled, offered)
    ready = [r for r in ranked if not r["missing"] and (not r["id_param"] or str(last["n"]) in lookups)]
    if not ready or ready[0]["score"] < 0.62:
        return None
    best, question = ready[0], f"tool-{last['n']}"
    by_screen = _t(lang, "Repite los pasos en la pantalla", "Repeat the steps on screen")
    chosen = answers.get(question)
    if chosen == by_screen:
        return None
    if chosen:
        best = next((r for r in ready if r["tool"] == chosen), best)
    _direct, sent = called(request, offered)
    close = [r for r in ready[1:] if best["score"] - r["score"] < 0.06 and set(r["args"].values()) == set(best["args"].values())]
    # What the person filled in has to reach the tool: a value that is not among what it receives would be lost, or stay as it was that day.
    kept = [sent[k] for k in best["args"].values()]
    untraced = [t["label"] for t in filled if values.kinds[t["n"]]["kind"] in ("param", "read") and not any(corresponds(t, v) for v in kept)]
    if not chosen and untraced:
        questions.append({"id": question, "question": _t(lang, f"«{best['tool']}» hace lo mismo sin abrir la página, pero no recoge lo que cambia en «{', '.join(untraced)}». ¿Qué prefieres?",
                                                         f"“{best['tool']}” does the same without opening the page, but does not take what changes in “{', '.join(untraced)}”. Which do you prefer?"),
                          "options": [by_screen, best["tool"]]})
        return None
    if not chosen and close:
        questions.append({"id": question, "question": _t(lang, "Hay dos herramientas que hacen esto. ¿Cuál uso?", "Two tools do this. Which one do I use?"),
                          "options": [r["tool"] for r in [best, *close]][:4]})

    def steps(screen: "_Screen") -> List[Dict[str, Any]]:
        tool = next(t for t in offered if t["name"] == best["tool"])
        out, args = [], {}
        props = (tool.get("input_schema") or {}).get("properties") or {}
        for prop, key in best["args"].items():
            args[prop] = _argument(sent[key], filled, values, props.get(prop) or {}, screen)
        if best["id_param"]:
            look = lookups[str(last["n"])]
            row = values.kinds.get(-last["n"]) or {}
            finder = next(t for t in offered if t["name"] == look["tool"])
            out.append({**_call_of(finder), "_id": "buscar" if lang != "en" else "find", "args": {}, "effect": "read", "checks": [],
                        "label": {"es": f"Busca «{{{row.get('param') or 'cual'}}}» en {service_name(service)}", "en": f"Finds “{{{row.get('param') or 'which_one'}}}” in {service_name(service)}"}})
            args[best["id_param"]] = {"$result": "buscar" if lang != "en" else "find", "in": look["in"], "at": look["at"],
                                      "where": {"field": look["field"], "op": "eq", "value": row.get("ref", look["value"])}}
        if "reason" in props and "reason" not in args:
            args["reason"] = _t(lang, f"Procedimiento «{values.title}»", f"Procedure “{values.title}”")
        did = last.get("target", {}).get("name") or best["tool"]
        out.append({**_call_of(tool), "_id": best["tool"], "args": args, "effect": "write", "checks": [],
                    "label": {"es": f"{did} en {service_name(service)}", "en": f"{did} in {service_name(service)}"}, "timeout_s": 90})
        return out
    return {"tool": best["tool"], "steps": steps, "why": _t(lang, "La app ya tiene una herramienta que hace lo mismo", "The app already has a tool that does the same")}


def service_name(service: Any) -> str:
    text = re.sub(r"['’]?s?-hoard$", "", str(service or ""))
    return text[:1].upper() + text[1:]


def _call_of(tool: Mapping[str, Any]) -> Dict[str, Any]:
    return {"tool": tool["call"]} if tool.get("call") else {"app": tool["app"], "tool": tool["name"]}


def _argument(value: Any, filled: Sequence[Mapping[str, Any]], values: Values, prop: Mapping[str, Any], screen: "_Screen") -> Any:
    """What stands for a value the page sent: the parameter it came from, a reading, or itself."""
    for t in sorted(filled, key=lambda t: not same(t["value"], value)):
        if corresponds(t, value):
            kind = values.kinds[t["n"]]
            numeric = "number" in (prop.get("type") or "") or "integer" in (prop.get("type") or "")
            if kind["kind"] == "param":
                p = next(p for p in values.params if p["name"] == kind["param"])
                if p.get("codes") and not same(t["value"], value):      # the app's code of what the list shows («renewal» for «Renovación»)
                    p.update(choices=list(p["codes"].values()), example=value, description=p["description"] + ": " + ", ".join(f"{c} = {l}" for l, c in p["codes"].items())[:220])
                    p.pop("codes")
                return {"$input": p["name"], **({"as": "date"} if p["type"] == "date" else {})}
            if kind["kind"] == "today":
                return {"$date": 0, "format": "%Y-%m-%d"}
            if kind["kind"] == "read":
                ref = screen.reading(kind)
                return {**ref, "as": "number"} if numeric else ref
    options = prop.get("enum")
    return next((o for o in options if fold(o) == fold(value)), value) if options else value


class _Screen:
    """Turns steps into calls to Baird's ``demo_act``."""

    def __init__(self, values: Values, act: Mapping[str, str], session: str, lang: str, quiet: Sequence[str]):
        self.values, self.act, self.session, self.lang, self.quiet = values, dict(act), session, lang, list(quiet)
        self.started = False
        self.read_ids: Dict[int, str] = {}

    def away(self) -> None:
        """After a tool step the next page starts wherever the person opens it."""

    def reading(self, value: Mapping[str, Any]) -> Dict[str, Any]:
        source = value["source"]
        return {"$result": self.read_ids[source["page"]], "at": "/text", "after": source["after"], "kind": source["kind"], **({"as": source["as"]} if source.get("as") else {})}

    def steps(self, part: Sequence[Mapping[str, Any]], needed: Iterable[int]) -> List[Tuple[Dict[str, Any], List[int]]]:
        out: List[Tuple[Dict[str, Any], List[int]]] = []
        login = self._login(part)
        for i, step in enumerate(part):
            out.append((self._one(step, step["n"] in login), [step["n"]]))
            if step["n"] in needed:
                sid = f"leer-{step['n']}" if self.lang != "en" else f"read-{step['n']}"
                self.read_ids[step["n"]] = sid
                out.append((self._call({"action": "read", **self._where(step)}, {"es": f"Lee «{step['window'].get('title') or 'la página'}»", "en": f"Reads “{step['window'].get('title') or 'the page'}”"},
                                       effect="read", _id=sid), [step["n"]]))
        return out

    @staticmethod
    def _login(part: Sequence[Mapping[str, Any]]) -> set:
        """The steps of a sign-in: from the first field of the form with the password to the press that sends it."""
        at = next((i for i, s in enumerate(part) if s.get("secret")), None)
        if at is None:
            return set()
        first = at
        while first and part[first - 1]["action"] in ("type", "select", "click", "check", "uncheck") and _place(part[first - 1]) == _place(part[at]):
            first -= 1
        end = next((i for i in range(at, len(part)) if part[i]["action"] in ("click", "key") and (part[i].get("commit") or part[i].get("seen", {}).get("url") or part[i].get("seen", {}).get("title"))), at)
        form = part[first:end + 1]
        if sum(s["action"] == "type" and not s.get("secret") for s in form) > 2 or any(s["action"] == "select" for s in form):
            return set()        # a form of the task that asks for a password to sign, not the way in
        return {s["n"] for s in form}

    def _call(self, args: Dict[str, Any], label: Dict[str, str], *, effect: str, _id: str = "") -> Dict[str, Any]:
        full = {"session": self.session, "language": self.lang, **args, "name": label[self.lang if self.lang in label else "es"][:160]}
        if not self.started:
            full["first"] = True
            self.started = True
        row = {**self.act, "_id": _id, "args": full, "label": label, "effect": effect, "timeout_s": 100, "checks": [{"field": "/ok", "op": "eq", "expected": True}]}
        if row["tool"].endswith("demo_act"):
            row["rehearse"] = {"tool": re.sub("demo_act$", "demo_try", row["tool"]), "args": {}}     # it can do nothing else, and says so
        return row

    def _where(self, step: Mapping[str, Any]) -> Dict[str, Any]:
        """A window of the computer says which one it is; a page is always the one the task has open."""
        window = step["window"]
        if not window.get("app"):
            return {}
        return {"surface": "pc", "window": {k: self.values.swap(window[k]) for k in ("app", "title", "origin", "path") if window.get(k)}}

    def _one(self, step: Mapping[str, Any], login: bool) -> Dict[str, Any]:
        values, action = self.values, step["action"]
        label = outline(step, values)
        args: Dict[str, Any] = {"action": action, **self._where(step)}
        if action == "open":
            args["url"] = values.swap(step["url"])
        else:
            if step.get("target"):
                args["target"] = _target(step, values)
            value = values.kinds.get(step["n"])
            if value and value["kind"] != "secret":
                if action in ("check", "uncheck"):
                    if value["kind"] == "param":
                        args.update(action="check", value=value["ref"])
                else:
                    args["value"] = self.reading(value) if value["kind"] == "read" else value["ref"]
            for key in ("keys", "source", "secret"):
                if step.get(key):
                    args[key] = step[key]
            if step.get("dialog"):
                args["dialog"] = {"text": step["dialog"]["text"], "accept": step["dialog"].get("accept", True)}
        if step.get("commit") and not login:
            args["commit"] = True
        # Signing in is part of getting to the page, also in a rehearsal.
        quiet = sorted({*self.quiet, *(_request_key(r) for r in step.get("requests") or () if login and r["method"] != "GET")})
        if quiet:
            args["quiet"] = quiet
        if login:
            args["optional"] = True
        # What says it was saved. Between steps nothing has to be checked: the next one waits for its own control, and the rest is that day's data.
        said = [l for l in step.get("proof") or () if _SAVED.search(fold(l))] if step.get("commit") and not login else []
        if (proof := _stable(said, values)):
            args["expect"] = [{"text": next((r for r in proof if _SAVED.search(r)), proof[0])}]
        return self._call(args, label, effect="write", _id="")


def _place(step: Mapping[str, Any]) -> Tuple[Any, ...]:
    window = step["window"]
    return (window.get("origin"), window.get("path")) if window.get("origin") else (window.get("app"), window.get("title"))


_KEYS = {"es": {"enter": "Intro", "shift": "Mayús", "win": "Windows", "space": "Espacio", "delete": "Supr", "backspace": "Retroceso", "tab": "Tabulador"}, "en": {"win": "Windows"}}


def keys_said(keys: Any, lang: str) -> str:
    """``ctrl+enter`` as the keyboard has it written: Ctrl+Intro."""
    return "+".join(_KEYS[lang].get(k, k[:1].upper() + k[1:]) for k in str(keys or "").split("+"))


def outline(step: Mapping[str, Any], values: Values) -> Dict[str, str]:
    """The step in a sentence, with the parameter's name instead of the value of that day."""
    target = step.get("target") or {}
    name = str(target.get("name") or target.get("role") or "")
    kind = values.kinds.get(step["n"]) or {}
    shown = f"{{{kind['param']}}}" if kind.get("kind") == "param" else str(step.get("value") if step.get("value") is not None else "")
    anchor = values.kinds.get(-step["n"]) or {}
    row = f" ({{{anchor['param']}}})" if anchor.get("param") else ""
    es = {"open": f"Abre {step.get('url', '')}", "click": f"Pulsa «{name}»{row}", "dblclick": f"Doble clic en «{name}»{row}", "rightclick": f"Clic derecho en «{name}»{row}",
          "type": f"Escribe «{shown}» en «{name}»", "select": f"Elige «{shown}» en «{name}»", "check": f"Marca «{name}»{row}", "uncheck": f"Desmarca «{name}»{row}",
          "key": f"Pulsa {keys_said(step.get('keys'), 'es')}", "file": f"Adjunta «{shown}» en «{name}»", "drag": f"Arrastra «{(step.get('source') or {}).get('name', '')}» a «{name}»"}
    en = {"open": f"Opens {step.get('url', '')}", "click": f"Presses “{name}”{row}", "dblclick": f"Double-clicks “{name}”{row}", "rightclick": f"Right-clicks “{name}”{row}",
          "type": f"Types “{shown}” in “{name}”", "select": f"Chooses “{shown}” in “{name}”", "check": f"Ticks “{name}”{row}", "uncheck": f"Unticks “{name}”{row}",
          "key": f"Presses {keys_said(step.get('keys'), 'en')}", "file": f"Attaches “{shown}” to “{name}”", "drag": f"Drags “{(step.get('source') or {}).get('name', '')}” to “{name}”"}
    if step.get("secret"):
        return {"es": f"Escribes tú «{name}»", "en": f"You type “{name}”"}
    if kind.get("kind") == "read":
        beside = kind["source"]["after"]
        return {"es": f"Copia en «{name}» lo que pone junto a «{beside}»", "en": f"Copies into “{name}” what is next to “{beside}”"}
    if kind.get("kind") == "today":
        return {"es": f"Pone la fecha de hoy en «{name}»", "en": f"Puts today's date in “{name}”"}
    if is_row(step) and anchor.get("param"):
        return {"es": f"Elige la fila «{{{anchor['param']}}}»", "en": f"Picks the row “{{{anchor['param']}}}”"}
    return {"es": es.get(step["action"], step["action"])[:200], "en": en.get(step["action"], step["action"])[:200]}


# ── Another case to try ──────────────────────────────────────────────────

def another_case(params: Sequence[Mapping[str, Any]], demo: Mapping[str, Any]) -> Dict[str, Any]:
    """Plausible data that are not those of the demonstration, to rehearse with."""
    rows = [[c.strip() for c in l.split("  ") if c.strip()] for s in demo.get("steps") or () for l in str(s.get("text") or "").splitlines()]
    lists = [row for row in rows if len(row) >= 3 and any(re.search(r"\d", c) for c in row)]
    cells = [c for row in lists if sum(1 for o in lists if len(o) == len(row)) >= 2 for c in row]       # a list on the page: what other cases look like
    out: Dict[str, Any] = {}
    for p in params:
        example = p.get("example")
        if p.get("choices"):
            out[p["name"]] = next((c for c in reversed(p["choices"]) if fold(c) != fold(example) and not re.search(r"^(elige|selecciona|choose|select|-)", fold(c))), example)
        elif p["type"] == "number":
            n = float(number(example) or 0)
            out[p["name"]] = int(n + 1) if n == int(n) else round(n * 0.7 + 1, 2)
        elif p["type"] == "date":
            day = dt.date.fromisoformat(str(example)[:10])
            out[p["name"]] = (day + dt.timedelta(days=28)).isoformat()
        elif p["type"] == "bool":
            out[p["name"]] = not example
        elif p["type"] in ("path", "url") or any(s["action"] == "select" and fold(s.get("value")) == fold(example) for s in demo.get("steps") or ()):
            out[p["name"]] = example        # a list whose options are not known takes nothing made up
        else:
            others = [c for c in cells if fold(c) != fold(example) and 3 <= len(c) <= 60 and not re.search(r"\d{3,}", c)]
            likeness = lambda c: difflib.SequenceMatcher(None, fold(c), fold(example)).ratio()
            near = max(others, key=likeness, default="")
            out[p["name"]] = near if near and likeness(near) >= 0.5 else f"{example} (ensayo)" if demo.get("language") != "en" else f"{example} (rehearsal)"
    return out
