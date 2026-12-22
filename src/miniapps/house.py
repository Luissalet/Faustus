"""src/miniapps/house.py -- what a mini app can read and do in the other apps, always through the Hub.

It adds no door of its own: things and their content are the ones each app declares (docs/commons/materials.md of the
Hub), a tool is called like any agent calls it, and making something in another app is one of the Hub's conversions.
The same functions feed the writer of the app (`context_for`: which apps matter for a request, with a real sample of
their data) and the test (`probe_reader`: reads for real, never writes).
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
import unicodedata
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from src import panels

logger = logging.getLogger(__name__)
AS = {"text": "text/markdown,text/plain,page/markdown,quote/json", "table": "table/csv,table/tsv,table/json"}
_cache: Dict[str, Tuple[float, Any]] = {}


def _hub(method: str, path: str, body: Optional[dict] = None, timeout: float = 12.0) -> Tuple[Optional[int], Any]:
    from src.night import family as night_family
    return night_family.hub(method, path, body, timeout)


def _get(path: str, query: Optional[Dict[str, Any]] = None, timeout: float = 12.0) -> Any:
    q = urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v not in (None, "")})
    status, body = _hub("GET", path + ("?" + q if q else ""), None, timeout)
    if status is None:
        raise panels.PanelError("El Hub no contesta ahora", "miniapp.hub_down")
    if status >= 400 or not isinstance(body, dict) or body.get("ok") is False:
        said = body if isinstance(body, dict) else {}
        raise panels.PanelError(str(said.get("error") or said.get("reason") or f"el Hub contesta {status}"), "miniapp.hub_error")
    return body


def _cached(key: str, seconds: float, make: Any) -> Any:
    at, value = _cache.get(key, (0.0, None))
    if value is not None and time.monotonic() - at < seconds:
        return value
    value = make()
    if value:
        _cache[key] = (time.monotonic(), value)
    return value


# -- things ---------------------------------------------------------------------------------------------------------
def things(query: Dict[str, Any]) -> List[Dict[str, Any]]:
    limit = max(1, min(int(query.get("limit") or 60), 1000))
    rows = _get("/api/things", {**{k: query.get(k) for k in ("type", "app", "q", "since", "project")}, "limit": limit}).get("things") or []
    kind = str(query.get("kind") or "")
    return [{k: r.get(k) for k in ("uri", "app", "app_name", "kind", "type", "title", "summary", "updated", "created", "project")} for r in rows if not kind or r.get("kind") == kind]


def _rows(text: str) -> List[Dict[str, Any]]:
    head = text.lstrip("\ufeff")[:4000]
    try:
        dialect: Any = csv.Sniffer().sniff(head, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    def cell(v: Any) -> Any:
        s = str(v or "").strip()
        return float(s) if re.fullmatch(r"-?\d+\.\d+", s) else int(s) if re.fullmatch(r"-?\d{1,15}", s) and not re.match(r"-?0\d", s) else s
    return [{str(k or ""): cell(v) for k, v in row.items()} for row in csv.DictReader(io.StringIO(text.lstrip("\ufeff")), dialect=dialect)][:5000]


def content(uri: str, want: str = "") -> Dict[str, Any]:
    """`{ok, json | rows | text | url, type, title}`: the content of a thing in the shape asked for."""
    if want == "json":
        one = _get("/api/things/one", {"uri": uri}).get("thing") or {}
        formats = [f for f in one.get("formats") or [] if f.endswith("/json")]
        if not formats:
            raise panels.PanelError(f"«{one.get('title') or uri}» no se puede leer como datos; tiene: {', '.join(one.get('formats') or []) or 'nada'}", "miniapp.no_format")
        got = _get("/api/things/material", {"uri": uri, "type": formats[0]}, 40)
    else:
        got = _get("/api/things/material", {"uri": uri, "type": AS.get(want, want)}, 40)
    kind, text = str(got.get("type") or ""), got.get("text")
    out = {"ok": True, "type": kind, "title": got.get("title"), "revision": got.get("revision")}
    if text is None and got.get("json") is None and str(got.get("src") or "").startswith("/api/") and re.search(r"/(json|csv|tsv|markdown|plain|html|text|ics|srt|gpx|geojson|vcf)$", kind):
        from src.night import family as night_family
        raw = night_family.download(got["src"])
        text = raw.decode("utf-8", "replace") if raw is not None else None
    if got.get("json") is not None:
        return {**out, "json": got["json"]}
    if kind.endswith(("/json", "/geojson")) and text is not None:
        return {**out, "json": json.loads(text)}
    if want == "table" and text is not None:
        return {**out, "rows": _rows(text)}
    if text is not None:
        return {**out, "text": text}
    return {**out, "url": got.get("url") or "", "text": got.get("url") or ""}


def preview(uri: str) -> Dict[str, Any]:
    """The Hub's preview of a thing, with its pictures served from here (the page may not reach the Hub)."""
    body = _get("/api/things/preview", {"uri": uri}, 25)

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        return {k: "/api/miniapps/asset?src=" + urllib.parse.quote(v, safe="") if k in ("src", "poster", "image") and isinstance(v, str) and v.startswith("/api/things/") else walk(v)
                for k, v in node.items()}
    return walk(body)


def where(uri: str, phone: bool = False) -> Dict[str, Any]:
    """Where a thing opens. On a phone the address of this computer is nobody's: the one the Hub opened to it goes instead."""
    found = _get("/api/open", {"uri": uri})
    at = urllib.parse.urlsplit(str(found.get("url") or ""))
    if phone and at.hostname in ("127.0.0.1", "localhost"):
        try:
            door = _get("/api/travel").get("phone") or {}
        except panels.PanelError:
            door = {}
        out = urllib.parse.urlsplit(str(door.get("url") or ""))
        if not door.get("open") or not out.hostname:
            raise panels.PanelError("Solo se abre en el ordenador: el Hub no está abierto al móvil.", "miniapp.not_here")
        found = {**found, "url": at._replace(scheme=out.scheme, netloc=f"{out.hostname}:{at.port}" if at.port else out.hostname).geturl()}
    return found


# -- tools and conversions --------------------------------------------------------------------------------------------
def tools(app: str) -> List[Dict[str, Any]]:
    """The tools of an app with their arguments and whether they only read."""
    def ask() -> List[Dict[str, Any]]:
        from src.hoard_link import family
        out = []
        for t in _get(f"/api/apps/{urllib.parse.quote(app, safe='')}/tools", timeout=10).get("tools") or []:
            schema = t.get("inputSchema") or t.get("input_schema") or {}
            hint = (t.get("annotations") or {}).get("readOnlyHint")
            out.append({"name": t.get("name") or "", "description": str(t.get("description") or ""), "args": schema.get("properties") or {}, "required": schema.get("required") or [],
                        "reads": bool(hint) if hint is not None else family._looks_read_only(str(t.get("name") or ""))})  # noqa: SLF001
        return out
    return _cached(f"tools:{app}", 300, ask)


def call(app: str, tool: str, args: Dict[str, Any], *, timeout: float = 90.0, who: str = "") -> Any:
    """A tool of another app, through the Hub and its permissions. `who`: the mini app, for the record of what was done."""
    from src.hoard_link import family
    from src.panel_actions import family_ready
    family_ready()
    if who and app != "hub":
        _status, res = family._post(f"/api/apps/{urllib.parse.quote(app, safe='')}/call", {"tool": tool, "arguments": dict(args or {}), "timeout_s": timeout, "reason": f"{who} (miniapp)"}, timeout + 5.0)  # noqa: SLF001
    else:
        res = family.call(app, tool, dict(args or {}), timeout=timeout)
    if not isinstance(res, dict) or res.get("ok") is False or res.get("error"):
        inner = res.get("result") if isinstance(res, dict) else None
        raise panels.PanelError(str((res.get("error") if isinstance(res, dict) else None) or (inner.get("error") if isinstance(inner, dict) else None) or f"{app} no contesta"), "miniapp.app_error")
    result = res.get("result", res)
    if isinstance(result, dict) and isinstance(result.get("content"), list) and result["content"] and "text" in (result["content"][0] or {}):
        text = result["content"][0]["text"]              # an answer in MCP shape
        try:
            return json.loads(text)
        except ValueError:
            return text
    return result


def send(body: Dict[str, Any]) -> Dict[str, Any]:
    """Make something in another app from a thing, a text, an address or data. Waits a little; the Hub goes on by itself."""
    what = {k: body[k] for k in ("uri", "text", "url") if body.get(k)}
    if not what and body.get("json") is not None:
        rows = body["json"]
        if isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows):
            keys = list(dict.fromkeys(k for r in rows for k in r if k not in ("id", "pos")))
            what = {"text": "| " + " | ".join(keys) + " |\n|" + "---|" * len(keys) + "\n" + "\n".join("| " + " | ".join(str(r.get(k, "")).replace("|", "/").replace("\n", " ") for k in keys) + " |" for r in rows)}
        else:
            what = {"text": json.dumps(rows, ensure_ascii=False, indent=2)}
    if not what:
        raise panels.PanelError("no hay nada que enviar", "miniapp.bad_args")
    ask = {**what, "to": str(body.get("to") or ""), **{k: body[k] for k in ("into", "title", "args", "project") if body.get(k)}}
    status, job = _hub("POST", "/api/materials/convert", ask, 30)
    if status is None or status >= 400 or not isinstance(job, dict) or job.get("ok") is False:
        said = job if isinstance(job, dict) else {}
        raise panels.PanelError(str(said.get("error") or "El Hub no ha podido hacerlo"), "miniapp.hub_error")
    until = time.monotonic() + 45
    while job.get("state") in ("waiting", "running") and time.monotonic() < until:
        time.sleep(1.0)
        job = _get("/api/materials/convert", {"id": job["id"]})
    if job.get("state") == "failed":
        raise panels.PanelError(str(job.get("error") or "No ha salido"), "miniapp.hub_error")
    return {"ok": True, "state": job.get("state"), "id": job.get("id"), **{k: (job.get("result") or {}).get(k) for k in ("uri", "title", "open", "type")}}


def probe_reader(what: str, args: Dict[str, Any]) -> Any:
    """What a page under test gets: real reads, and for anything that writes the shape of a success."""
    if what == "things":
        return {"ok": True, "things": things(args)}
    if what == "thing":
        return content(str(args.get("uri") or ""), str(args.get("as") or ""))
    if what == "preview":
        return preview(str(args.get("uri") or ""))
    if what == "call":
        app, tool = str(args.get("app") or ""), str(args.get("tool") or "")
        known = {t["name"]: t for t in tools(app)}
        if tool not in known:
            return {"ok": False, "error": f"{app} no tiene la herramienta {tool}"}
        missing = [r for r in known[tool]["required"] if r not in (args.get("args") or {})]
        if missing:
            return {"ok": False, "error": f"a {app}.{tool} le falta: {', '.join(missing)}"}
        return {"ok": True, "result": call(app, tool, args.get("args") or {}, timeout=20)} if known[tool]["reads"] else {"ok": True, "result": {"ok": True, "simulated": True}}
    return {"ok": True}


# -- for whoever writes the app ------------------------------------------------------------------------------------------
def _fold(text: Any) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()


def _stems(text: Any) -> set:
    words = re.findall(r"[a-z0-9]{3,}", _fold(text))
    return {re.sub(r"(ciones|cion|mente|es|s|as|os|a|o|e)$", "", w)[:7] for w in words if w not in _COMMON and len(w) > 3} - {""}


_COMMON = set("""que con para una uno los las del por como hazme haz quiero app miniapp pequena panel pon ponle hacer hecho mis mio mia sus este esta esto eso desde sobre cuando donde
cada todo toda todos todas mas menos muy sin hasta entre hoy ayer dia dias semana mes cosa cosas vez veces nuevo nueva mejor the and for with from that this make want app small what when where each have into your""".split())


#: What an app is, not what it is about: «un tablero», «una cuenta atrás» do not ask for the app that has boards or accounts.
_SHAPE = re.compile(r"\b(?:cuenta atras|cuentas atras|contador|marcador|ruleta|tablero|lista|temporizador|cronometro|calculadora|panel|registro|diario|historial|recordatorio|"
                    r"countdown|counter|score ?board|wheel|board|list|timer|stopwatch|calculator|tracker|log|reminder)s?\b")


def catalogue() -> List[Dict[str, Any]]:
    """`[{app, name, things: [{kind, type, label}], takes: [{tool, type, does}]}]` of every app that declares its materials."""
    def ask() -> List[Dict[str, Any]]:
        out = []
        for a in _get("/api/materials", timeout=10).get("apps") or []:
            things_ = [{"kind": t.get("kind"), "type": t.get("type"), "label": (t.get("label") or {}).get("es") or t.get("kind"), "label_en": (t.get("label") or {}).get("en") or "", "formats": t.get("formats") or []} for t in a.get("things") or []]
            takes = [{"tool": e.get("tool"), "types": e.get("types") or [], "does": (e.get("does") or {}).get("es") or "", "into": e.get("into")} for e in a.get("accepts") or [] if not e.get("outside")]
            if things_ or takes:
                out.append({"app": a["app"], "name": a.get("name") or a["app"], "things": things_, "takes": takes})
        return out
    try:
        return _cached("catalogue", 300, ask) or []
    except panels.PanelError:
        return []


def relevant(text: str, limit: int = 3) -> List[Dict[str, Any]]:
    """The apps a request talks about: by their name, by what they hold, by what they do."""
    want, scored = _stems(_SHAPE.sub(" ", _fold(text))), []
    for a in catalogue():
        name = _stems(re.sub(r"(?i)'s hoard|hoard", " ", a["name"])) | {_fold(a["app"])[:7]}
        score = 6 * len(want & name)
        said: Dict[str, float] = {}                 # a word that is the whole name of a thing says more than one of three
        for label in (x for t in a["things"] for x in (t["label"], t["label_en"], str(t["kind"]).replace("_", " "))):
            words = _stems(label)
            for w in want & words:
                said[w] = max(said.get(w, 0.0), 1 / len(words))
        score += 4 * sum(said.values())
        score += min(2, len(want & set().union(set(), *[_stems(t["does"]) for t in a["takes"]])))
        if score >= 4:
            scored.append((score, a))
    return [a for _, a in sorted(scored, key=lambda p: -p[0])[:limit]]


def _short(value: Any, limit: int = 1400) -> str:
    def cut(v: Any, depth: int = 0) -> Any:
        if isinstance(v, dict):
            return {k: cut(x, depth + 1) for k, x in list(v.items())[:24]}
        if isinstance(v, list):
            return [cut(x, depth + 1) for x in v[:2 if depth else 3]]
        return v[:120] + "…" if isinstance(v, str) and len(v) > 120 else v
    text = json.dumps(cut(value), ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def describe(app: Dict[str, Any]) -> str:
    """One app for the writer: its things with a real one inside, and the tools that matter, with their arguments."""
    lines = [f"### {app['name']}, app `{app['app']}`"]
    for t in app["things"][:5]:
        line = f"- things `useThings({{app: '{app['app']}', type: '{str(t['type']).split('/')[0]}'}})`: {t['label']}"
        try:
            rows = things({"app": app["app"], "type": str(t["type"]).split("/")[0], "limit": 3})
        except panels.PanelError:
            rows = []
        rows = [r for r in rows if r.get("kind") == t["kind"]]
        if rows:
            line += "; for example " + _short({k: rows[0].get(k) for k in ("uri", "title", "summary")}, 300)
            if any(f.endswith("/json") for f in t["formats"]):
                try:
                    line += f"\n  its content, `readThing(uri, 'json')`: {_short(content(rows[0]['uri'], 'json').get('json'))}"
                except (panels.PanelError, ValueError):
                    pass
            elif t["formats"]:
                line += f"; content as {', '.join(t['formats'][:4])}"
        else:
            line += "; none yet"
        lines.append(line)
    named = [t["tool"] for t in app["takes"]]
    try:
        have = tools(app["app"])
    except panels.PanelError:
        have = []
    picked = [t for t in have if t["name"] in named][:6]
    picked += [t for t in have if t["reads"] and t not in picked and re.search(r"list|search|get|today|week|stats|summary|find", t["name"])][:6]
    for t in picked:
        args = ", ".join(f"{k}{'' if k in t['required'] else '?'}: {v.get('type') or 'any'}" for k, v in list(t["args"].items())[:10] if isinstance(v, dict))
        lines.append(f"- tool `callApp('{app['app']}', '{t['name']}', {{{args}}})` {'(reads)' if t['reads'] else '(writes)'}: {t['description'][:150]}")
    return "\n".join(lines)


def context_for(text: str, *, apps: Optional[List[str]] = None) -> Tuple[str, List[str]]:
    """What the writer is told about the house for a request, and which apps it is about."""
    known = catalogue()
    chosen = [a for a in known if a["app"] in (apps or [])] or relevant(text)
    if not known:
        return "", []
    parts: List[str] = []
    if chosen:
        with ThreadPoolExecutor(max_workers=4) as pool:
            parts = list(pool.map(describe, chosen))
    rest = [a for a in known if a not in chosen]
    index = "; ".join(f"`{a['app']}` ({', '.join(str(t['label']).lower() for t in a['things'][:4]) or 'recibe cosas'})" for a in rest)
    out = "## Apps of this house for this request\n" + ("\n".join(parts) if parts else "None seems needed.") + \
          f"\nOther apps, only if the request really needs one (then answer just `NEEDS: app` and you will be given its details): {index}"
    return out, [a["app"] for a in chosen]


def told(uris: List[str]) -> str:
    """The things a person has in hand, for the writer: their address, what they are and what is in them."""
    lines = ["The app is about these things of the other apps. It reads them live by their address (`readThing(uri)`), so it is still right when they change:"]
    for u in uris:
        got, why = None, ""
        for want in ("json", "text"):
            try:
                got = content(u, want)
                break
            except panels.PanelError as exc:
                why = exc.detail
        if got is None:
            lines.append(f"- `{u}` (it could not be read now: {why})")
            continue
        body = got.get("json") if got.get("json") is not None else got.get("text") or got.get("url") or ""
        lines.append(f"- `{u}` «{got.get('title') or ''}» ({got.get('type') or 'thing'}). What it holds: {_short(body, 1800) if not isinstance(body, str) else body[:1800]}")
    return "\n".join(lines)
