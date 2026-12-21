"""Reading a page or a JSON document with rules, and learning those rules from pages whose values are known.

A field has one or more rules, tried in order; the first that finds a value of the right kind wins::

    {"price": {"kind": "money", "rules": [{"jsonld": "Product", "at": "/offers/price"},
                                          {"meta": "product:price:amount"},
                                          {"css": "span.price", "nth": 1, "attr": "content"},
                                          {"near": "Price", "nth": 1}]},
     "stock": {"json": "/stock/units"},                                a single rule can stand alone
     "results": {"each": "li.result", "limit": 20, "fields": {"name": {"css": "h2"}, "url": {"css": "a", "attr": "href", "kind": "url"}}}}

`learn` proposes rules from the good cases and keeps only those that give the known value on every one of their pages.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin

from src.hoard_link.web.htmltext import Node, parse_html, visible_text
from src.hoard_link.web.meta import jsonld_blocks, jsonld_nodes, page_meta
from src.procedures.program import KINDS, ProcedureError, Unresolved, at, fold, number, same, spoken_day, walk

FIELD_KINDS = ("text", "number", "money", "date", "url", "raw")
_RULES = ("json", "jsonld", "meta", "css", "near")
_ATTRS = ("content", "value", "datetime", "href", "src", "title", "alt", "aria-label")
_STABLE_ATTRS = ("itemprop", "data-testid", "data-test", "data-qa", "property", "name", "id")


# ── selectors ────────────────────────────────────────────────────────────

_SIMPLE = re.compile(r"([a-z][\w-]*|\*)?((?:[#.][\w-]+|\[[\w:-]+(?:[*^$]?=(?:\"[^\"]*\"|'[^']*'|[^\]]*))?\])*)", re.I)
_PART = re.compile(r"#([\w-]+)|\.([\w-]+)|\[([\w:-]+)(?:([*^$]?=)(?:\"([^\"]*)\"|'([^']*)'|([^\]]*)))?\]")


def _compound(text: str) -> Tuple[str, List[Tuple[str, str, str]]]:
    m = _SIMPLE.fullmatch(text)
    if not m or not text:
        raise ProcedureError(f"'{text}' is not a selector this reader understands")
    tests = []
    for p in _PART.finditer(m.group(2)):
        if p.group(1):
            tests.append(("id", "=", p.group(1)))
        elif p.group(2):
            tests.append(("class", "~", p.group(2).lower()))
        else:
            tests.append((p.group(3).lower(), p.group(4) or "", next((g for g in p.groups()[4:] if g is not None), "")))
    return (m.group(1) or "*").lower(), tests


def _fits(node: Node, compound: Tuple[str, List[Tuple[str, str, str]]]) -> bool:
    tag, tests = compound
    if node.is_text or (tag != "*" and node.tag != tag):
        return False
    for name, op, wanted in tests:
        if op == "~":
            if wanted not in node.classes:
                return False
            continue
        have = node.attrs.get(name)
        if have is None or not {"": True, "=": have == wanted, "*=": wanted in have, "^=": have.startswith(wanted), "$=": have.endswith(wanted)}[op]:
            return False
    return True


def select(root: Node, selector: str) -> Iterator[Node]:
    """Nodes that fit, in document order: tag, #id, .class, [attr=value], descendants and ``>``; commas mean "or"."""
    chains = []
    for one in selector.split(","):
        tokens = re.sub(r"\s*>\s*", " > ", one.strip()).split()
        chains.append([(t if t == ">" else _compound(t)) for t in tokens])

    def matches(node: Node, chain: List[Any]) -> bool:
        if not _fits(node, chain[-1]):
            return False
        rest, here = chain[:-1], node
        while rest:
            if rest[-1] == ">":
                rest, here = rest[:-1], here.parent
                if here is None or not rest or not _fits(here, rest[-1]):
                    return False
                rest = rest[:-1]
                continue
            here = next((a for a in here.ancestors() if _fits(a, rest[-1])), None)
            if here is None:
                return False
            rest = rest[:-1]
        return True

    for node in root.iter():
        if not node.is_text and any(chain and matches(node, chain) for chain in chains):
            yield node


def text_of(node: Node) -> str:
    parts = [n.text for n in node.iter() if n.is_text and not any(a.tag in ("script", "style") for a in n.ancestors())]
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


# ── reading ──────────────────────────────────────────────────────────────

class Page:
    """A document parsed only as far as the rules need."""

    def __init__(self, body: str, url: str = ""):
        self.body, self.url = body or "", url
        self._made: Dict[str, Any] = {}

    def _once(self, name: str, make: Any) -> Any:
        if name not in self._made:
            self._made[name] = make()
        return self._made[name]

    @property
    def data(self) -> Any:
        def load() -> Any:
            text = self.body.strip()
            try:
                return json.loads(text) if text[:1] in "{[" else None
            except ValueError:
                return None
        return self._once("data", load)

    @property
    def root(self) -> Node:
        return self._once("root", lambda: parse_html(self.body))

    @property
    def nodes(self) -> List[Dict[str, Any]]:
        return self._once("nodes", lambda: list(jsonld_nodes(jsonld_blocks(self.body)[0])))

    @property
    def text(self) -> str:
        return self._once("text", lambda: self.body if self.data is not None else visible_text(self.body))

    @property
    def title(self) -> str:
        return "" if self.data is not None else self._once("title", lambda: page_meta(self.body, self.url).get("title") or "")


def _types(node: Mapping[str, Any]) -> List[str]:
    raw = node.get("@type")
    return [str(t).rsplit("/", 1)[-1] for t in (raw if isinstance(raw, list) else [raw]) if t]


def _as_kind(value: Any, kind: str, url: str) -> Any:
    """The value in the shape of its kind, or None when it is not one."""
    if value is None or value == "":
        return None
    if kind == "raw":
        return value
    if isinstance(value, (dict, list)):
        return None
    if kind in ("number", "money"):
        n = number(value)
        if n is None and isinstance(value, str):
            m = re.search(KINDS[kind], value)
            n = number(m.group(0)) if m else None
        return None if n is None else int(n) if n == int(n) else n
    if kind == "date":
        try:
            return spoken_day(value)
        except Unresolved:
            return None
    if kind == "url":
        return urljoin(url, str(value).strip())
    return value if isinstance(value, bool) else re.sub(r"\s+", " ", str(value)).strip() or None


def _near(text: str, label: str, kind: str, nth: int) -> Optional[str]:
    body = r"\s+".join(re.escape(w) for w in label.split())
    wanted = KINDS.get("line" if kind in ("text", "raw") else kind, KINDS["line"])
    hits = re.compile(body + r"[\s:·\-–]{0,12}(" + wanted + ")", re.I).finditer(text)
    return next((m.group(1).strip() for n, m in enumerate(hits, 1) if n == nth), None)


def _apply(page: Page, rule: Mapping[str, Any], kind: str, scope: Optional[Node]) -> Any:
    nth = max(1, int(rule.get("nth") or 1))
    if "json" in rule:
        return at(page.data, str(rule["json"] or ""))[1] if page.data is not None else None
    if "jsonld" in rule:
        kinds = str(rule["jsonld"]).lower()
        found = (got[1] for n in page.nodes if kinds in (t.lower() for t in _types(n)) for got in [at(n, str(rule.get("at") or ""))] if got[0])
        return next((v for i, v in enumerate(found, 1) if i == nth), None)
    root = scope or page.root
    if "meta" in rule:
        name = str(rule["meta"]).lower()
        return next((n.attrs.get("content") for n in page.root.iter() if n.tag == "meta"
                     and name in (n.attrs.get(a, "").lower() for a in ("property", "name", "itemprop"))), None)
    if "css" in rule:
        node = next((n for i, n in enumerate(select(root, str(rule["css"])), 1) if i == nth), None)
        return None if node is None else node.attrs.get(str(rule["attr"]).lower()) if rule.get("attr") else text_of(node)
    if "near" in rule:
        return _near(text_of(scope) if scope is not None else page.text, str(rule["near"]), str(rule.get("kind") or kind), nth)
    raise ProcedureError(f"A rule is one of {', '.join(_RULES)}")


def _rules(spec: Any) -> Tuple[str, List[Mapping[str, Any]]]:
    if isinstance(spec, list):
        return "text", spec
    if not isinstance(spec, Mapping):
        raise ProcedureError("A field is a rule, or {kind, rules}")
    rules = spec.get("rules") if isinstance(spec.get("rules"), list) else [spec]
    return str(spec.get("kind") or "text"), rules


def read_field(page: Page, spec: Any, scope: Optional[Node] = None) -> Any:
    if isinstance(spec, Mapping) and "each" in spec:
        rows = []
        for node in select(scope or page.root, str(spec["each"])):
            row = {name: read_field(page, sub, node) for name, sub in (spec.get("fields") or {}).items()}
            if any(v is not None for v in row.values()):
                rows.append(row)
            if len(rows) >= int(spec.get("limit") or 50):
                break
        return rows or None
    kind, rules = _rules(spec)
    if kind not in FIELD_KINDS:
        raise ProcedureError(f"kind is one of {', '.join(FIELD_KINDS)}")
    for rule in rules:
        value = _as_kind(_apply(page, rule, kind, scope), str(rule.get("kind") or kind), page.url)
        if value is not None:
            return value
    return None


def read(body: str, fields: Mapping[str, Any], url: str = "") -> Dict[str, Any]:
    """{fields: {name: value}, missing: [name]} of a document that is already here."""
    if not isinstance(fields, Mapping) or not fields:
        raise ProcedureError("fields is an object {name: rule}")
    page = Page(body, url)
    values = {name: read_field(page, spec) for name, spec in fields.items()}
    missing = [n for n, v in values.items() if v is None and not (isinstance(fields[n], Mapping) and fields[n].get("optional"))]
    return {"title": page.title, "fields": values, "missing": missing, "text": page.text}


def load(url: str, *, tier: str = "auto") -> Dict[str, Any]:
    """The document, through the family's one polite fetcher (the Hub's, or the local one when the Hub is away)."""
    from src import family_services
    from src.hoard_link import fam_web
    family_services.configure()
    return fam_web.fetch_or_local(url, tier=tier if tier in ("auto", "http", "browser") else "auto", timeout=40)


def page_fields(url: str, fields: Mapping[str, Any], *, tier: str = "auto") -> Dict[str, Any]:
    """Read a page and give its fields. When one is missing the answer says so and carries the page's text."""
    url = str(url or "").strip()
    if not url:
        raise ProcedureError("url is required")
    if "://" not in url:
        url = "https://" + url
    got = load(url, tier=tier)
    body = str(got.get("text") or "")
    if not got.get("ok") or not body:
        return {"ok": False, "url": url, "http_status": got.get("status"), "error": f"{url} could not be read: {got.get('error') or 'it is empty'}"}
    final = str(got.get("final_url") or got.get("url") or url)
    out = read(body, fields, final)
    base = {"url": final, "title": out["title"], "fields": out["fields"], "document": body}
    if out["missing"]:
        return {"ok": False, **base, "missing": out["missing"], "error": f"Not found on the page: {', '.join(out['missing'])}", "text": out["text"][:12_000]}
    return {"ok": True, **base}


# ── learning ─────────────────────────────────────────────────────────────

def _agrees(found: Any, wanted: Any) -> bool:
    if found is None:
        return False
    if isinstance(found, str) and isinstance(wanted, str):
        return fold(found) == fold(wanted)
    return same(found, wanted)


def kind_of(values: Sequence[Any]) -> str:
    texts = [str(v).strip() for v in values]
    if all(re.fullmatch(r"https?://\S+", t) for t in texts):
        return "url"
    if all(re.fullmatch(r"\d{4}-\d\d-\d\d", t) for t in texts):
        return "date"
    if all(number(v) is not None for v in values):
        return "money" if any(re.search(r"[€$£]|EUR|USD|GBP|[.,]\d\d$", t) for t in texts) or any(isinstance(v, float) and v != int(v) for v in values) else "number"
    return "text"


def _selectors(node: Node) -> Iterator[str]:
    """Ways to name a node, the steadiest first: marks made for machines, then classes, then its place under a named parent."""
    def own(n: Node) -> Iterator[str]:
        for a in _STABLE_ATTRS:
            v = n.attrs.get(a)
            if v and len(v) <= 60 and not re.search(r"\d{4,}|[\s\"'\]]", v):
                yield f"#{v}" if a == "id" and re.fullmatch(r"[A-Za-z][\w-]*", v) else f"{n.tag}[{a}=\"{v}\"]"
        classes = [c for c in n.attrs.get("class", "").split() if re.fullmatch(r"[A-Za-z_-][\w-]*", c) and not re.search(r"\d{3,}|__[A-Za-z0-9]{5,}$|^css-|^sc-", c)]
        if classes:
            yield n.tag + "." + ".".join(classes[:2])
            if len(classes) > 1:
                yield n.tag + "." + classes[0]
    yield from own(node)
    for n, parent in enumerate(node.ancestors()):
        if n > 3 or parent.tag in ("body", "html", "#document"):
            break
        for name in own(parent):
            yield f"{name} > {node.tag}" if n == 0 else f"{name} {node.tag}"
    if node.tag in ("h1", "title", "time", "main"):
        yield node.tag


def _candidates(page: Page, wanted: Any, kind: str) -> Iterator[Dict[str, Any]]:
    if page.data is not None:
        for pointer, value in walk(page.data):
            if _agrees(_as_kind(value, kind, page.url), wanted):
                yield {"json": pointer}
        return
    seen = set()
    for node in page.nodes:
        for pointer, value in walk(node):
            if "/@" in pointer or not _agrees(_as_kind(value, kind, page.url), wanted):
                continue
            for name in _types(node)[:1]:
                if (name, pointer) not in seen:
                    seen.add((name, pointer))
                    yield {"jsonld": name, "at": pointer}
    hits: List[Tuple[Tuple[int, int, int], Dict[str, Any]]] = []       # how much else its element holds, then how plainly it is named
    for node in page.root.iter():
        if node.is_text or node.tag in ("script", "style", "html", "body", "head", "#document"):
            continue
        if node.tag == "meta":
            name = next((node.attrs[a] for a in ("property", "name", "itemprop") if node.attrs.get(a)), "")
            if name and _agrees(_as_kind(node.attrs.get("content"), kind, page.url), wanted):
                yield {"meta": name}
            continue
        for attr in _ATTRS:
            if node.attrs.get(attr) and _agrees(_as_kind(node.attrs[attr], kind, page.url), wanted):
                hits += [((1, 1, rank), {"css": s, "attr": attr}) for rank, s in enumerate(_selectors(node))]
        if len(node.children) <= 12:
            shown = text_of(node)
            if shown and len(shown) <= 300 and _agrees(_as_kind(shown, kind, page.url) if kind != "text" or len(shown) < 200 else None, wanted):
                spare = 0 if kind == "text" or len(shown) <= 40 else 1 if len(shown) <= 100 else 2
                hits += [((spare, int(s != "h1"), rank), {"css": s}) for rank, s in enumerate(_selectors(node))]
    placed = []
    for rank, rule in hits[:300]:
        position = next((i for i, n in enumerate(select(page.root, rule["css"]), 1)
                         if _agrees(_as_kind(n.attrs.get(rule["attr"]) if rule.get("attr") else text_of(n), kind, page.url), wanted)), 1)
        placed.append(((rank[0] + (position > 1), *rank[1:]), {**rule, "nth": position} if position > 1 else rule))
    yield from (rule for _rank, rule in sorted(placed, key=lambda h: h[0]))
    if kind != "text":
        lines = [ln.strip() for ln in page.text.splitlines() if ln.strip()]
        for i, line in enumerate(lines):
            for m in re.finditer(KINDS[kind], line):
                if _agrees(_as_kind(m.group(0), kind, page.url), wanted):
                    label = line[:m.start()].strip(" :·-–\t") or (lines[i - 1] if i else "")
                    words = [w for w in label.split() if not re.search(r"\d", w)][-4:]
                    if any(re.search(r"[^\W\d_]{2,}", w) for w in words):
                        yield {"near": " ".join(words).strip(" :·-–")}


def learn(pages: Sequence[Page], values: Sequence[Any], *, kind: str = "", extra: Iterable[Mapping[str, Any]] = (), most: int = 3) -> Optional[Dict[str, Any]]:
    """``{kind, rules}`` whose every rule gives the known value on every page, or None. ``extra`` are rules to try as well."""
    kind = kind or kind_of(values)
    wanted = [_as_kind(v, kind, p.url) if kind != "raw" else v for p, v in zip(pages, values)]
    if any(w is None for w in wanted):
        return None
    good: List[Dict[str, Any]] = []
    families: Dict[str, int] = {}
    tried = 0
    for rule in [*map(dict, extra), *_candidates(pages[0], wanted[0], kind)]:
        family = next(f for f in _RULES if f in rule)
        if rule in good or families.get(family, 0) >= (1 if family != "css" else 2):
            continue
        tried += 1
        if tried > 400:
            break
        if all(_agrees(_as_kind(_apply(p, rule, kind, None), kind, p.url), w) for p, w in zip(pages, wanted)):
            good.append(rule)
            families[family] = families.get(family, 0) + 1
        if len(good) >= most:
            break
    return {"kind": kind, "rules": good} if good else None


__all__ = ["Page", "read", "read_field", "page_fields", "learn", "select", "text_of", "kind_of", "load"]
