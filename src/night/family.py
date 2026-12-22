"""What the night turn asks the family's Hub: things, their text, the agenda, routes and conversions. Never raises."""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TEXT_TYPES = ("text", "quote", "page", "code", "document", "deck", "table", "recipe", "card", "task")


def hub(method: str, path: str, body: Optional[dict] = None, timeout: float = 12.0) -> Tuple[Optional[int], Any]:
    try:
        from src import family_memory
        return family_memory.hub_call(method, path, body, timeout)
    except Exception as exc:  # noqa: BLE001 - no Hub: the night works with what Faustus has
        logger.debug("night: hub %s %s failed: %s", method, path, exc)
        return None, None


def epoch(value: Any) -> Optional[float]:
    """Seconds since 1970 from an ISO date or a number. A bare date counts as the end of that day, local time."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return datetime.fromisoformat(text + "T23:59:00").timestamp()
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def things(*, days: int = 7, limit: int = 60, types: str = "") -> List[Dict[str, Any]]:
    """The family things touched in the last days, newest first (`GET /api/things`)."""
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = {"since": since, "limit": str(limit)}
    if types:
        query["type"] = types
    status, body = hub("GET", "/api/things?" + urllib.parse.urlencode(query))
    rows = body.get("things") if status == 200 and isinstance(body, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("uri")]


def thing(uri: str) -> Optional[Dict[str, Any]]:
    status, body = hub("GET", "/api/things/one?" + urllib.parse.urlencode({"uri": uri}))
    if status != 200 or not isinstance(body, dict):
        return None
    found = body.get("thing") if isinstance(body.get("thing"), dict) else body
    return found if found.get("uri") else None


def download(path: str, *, timeout: float = 30.0, limit: int = 2_000_000) -> Optional[bytes]:
    """A file the Hub serves, wherever the Hub is."""
    import urllib.request
    try:
        from src import hub_link
        where = hub_link.location()
        bearer = hub_link.token(where)
        request = urllib.request.Request(where["url"] + path, headers={"Authorization": "Bearer " + bearer} if bearer else {})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as answer:
            return answer.read(limit)
    except Exception as exc:  # noqa: BLE001
        logger.debug("night: %s not read: %s", path[:120], exc)
        return None


def text_of(uri: str, *, limit: int = 120_000) -> Tuple[str, str]:
    """`(text, revision)` of a thing: its Markdown or plain text when the app exports it, else what its preview says."""
    query = urllib.parse.urlencode({"uri": uri, "type": "text/markdown,text/plain,page/markdown"})
    status, body = hub("GET", "/api/things/material?" + query, timeout=30)
    if status == 200 and isinstance(body, dict) and body.get("ok") is not False:
        text = str(body.get("text") or "")
        if not text.strip() and str(body.get("src") or "").startswith("/api/"):      # the app exports it as a file
            text = (download(body["src"]) or b"").decode("utf-8", "replace")
        if text.strip():
            return text[:limit], str(body.get("revision") or "")
    status, body = hub("GET", "/api/things/preview?" + urllib.parse.urlencode({"uri": uri}), timeout=20)
    if status != 200 or not isinstance(body, dict):
        return "", ""
    parts = []
    for block in body.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        if block.get("as") in ("text", "code"):
            parts.append(str(block.get("text") or ""))
        elif block.get("as") == "table":
            rows = [block.get("columns") or []] + list(block.get("rows") or [])
            parts.append("\n".join(" | ".join(str(c) for c in row) for row in rows if row))
    return "\n\n".join(p for p in parts if p.strip())[:limit], str(body.get("revision") or "")


def agenda(*, days: int = 8) -> List[Dict[str, Any]]:
    """What is coming: deadlines of the papers app, appointments, deliveries. `due` is added to every item."""
    today = date.today()
    query = urllib.parse.urlencode({"from": today.isoformat(), "to": (today + timedelta(days=days)).isoformat()})
    status, body = hub("GET", "/api/today/agenda?" + query, timeout=25)
    rows = body.get("items") if status == 200 and isinstance(body, dict) else None
    out = []
    for row in rows or []:
        due = epoch(row.get("start")) if isinstance(row, dict) else None
        if due and str(row.get("title") or "").strip():
            out.append({**row, "due": due})
    return out


def routes(*, to: str = "", uri: str = "", source: str = "") -> List[Dict[str, Any]]:
    query = {**({"to": to} if to else {}), **({"uri": uri} if uri else {"from": source})}
    status, body = hub("GET", "/api/materials/routes?" + urllib.parse.urlencode(query))
    rows = body.get("routes") if status == 200 and isinstance(body, dict) else None
    return [r for r in rows or [] if isinstance(r, dict)]


def convert(body: Dict[str, Any], *, wait_s: float = 180.0) -> Dict[str, Any]:
    """Run a conversion and wait for it. `{ok, result?, error?, id?}`."""
    status, answer = hub("POST", "/api/materials/convert", body, timeout=40)
    if not isinstance(answer, dict) or status is None:
        return {"ok": False, "error": "the Hub does not answer"}
    if status != 200 or not answer.get("ok"):
        return {"ok": False, "error": str(answer.get("error") or answer.get("reason") or f"HTTP {status}")[:300]}
    ident, deadline = str(answer.get("id") or ""), time.time() + wait_s
    while answer.get("state") == "running" and ident and time.time() < deadline:
        time.sleep(1.0)
        status, now = hub("GET", "/api/materials/convert?" + urllib.parse.urlencode({"id": ident}))
        if status == 200 and isinstance(now, dict):
            answer = now if now.get("state") else (now.get("job") or answer)
    if answer.get("state") == "done" and isinstance(answer.get("result"), dict):
        return {"ok": True, "id": ident, "result": answer["result"]}
    return {"ok": False, "id": ident, "state": answer.get("state"),
            "error": str(answer.get("error") or f"the conversion ended as {answer.get('state')}")[:300]}


def app_tools(app: str) -> List[Dict[str, Any]]:
    """The tools an app has today, from its catalogue: `[{name, description, inputSchema}]`."""
    status, body = hub("GET", f"/api/apps/{urllib.parse.quote(app)}/tools", timeout=20)
    rows = body.get("tools") if status == 200 and isinstance(body, dict) else None
    return [t for t in rows or [] if isinstance(t, dict) and t.get("name")]


_proposers: Dict[str, Tuple[float, bool]] = {}


def takes_proposals(app: str) -> bool:
    """True when the app can keep an agent's changes apart until the person decides (`docs/commons/proposals.md`)."""
    known = _proposers.get(app)
    if known and time.time() - known[0] < 3600:
        return known[1]
    names = {t["name"] for t in app_tools(app)} if app else set()
    if names:
        _proposers[app] = (time.time(), "proposal_open" in names)
    return "proposal_open" in names


def call(app: str, tool: str, arguments: Dict[str, Any], *, proposal: str = "", reads: bool = False, timeout_s: int = 90) -> Dict[str, Any]:
    """A tool of an app through the Hub. With `proposal`, whatever it would change goes to that proposal instead.

    The mode also travels inside the arguments, the only part of the body every Hub passes on as it came. A change the
    app answers without naming a proposal was made for real: `direct` says so, and nobody may go on after that."""
    body: Dict[str, Any] = {"tool": tool, "arguments": arguments, "timeout_s": timeout_s}
    if proposal:
        body.update({"mode": "propose", "proposal": proposal, "arguments": {**arguments, "_mode": "propose", "_proposal": proposal}})
    status, answer = hub("POST", f"/api/apps/{urllib.parse.quote(app)}/call", body, timeout_s + 10)
    if status is None or not isinstance(answer, dict):
        return {"ok": False, "error": "the Hub does not answer"}
    if status != 200 or answer.get("ok") is False:
        return {"ok": False, "error": str(answer.get("error") or answer.get("detail") or f"HTTP {status}")[:600]}
    result = answer.get("result", answer)
    if isinstance(result, dict) and result.get("ok") is False:
        return {"ok": False, "error": str(result.get("error") or result.get("code") or "refused")[:600], "result": result}
    if proposal and not reads and not (isinstance(result, dict) and (result.get("proposal") or result.get("proposed"))):
        _proposers[app] = (time.time(), False)
        logger.error("night: %s ran %s for real although it was asked as a proposal", app, tool)
        return {"ok": False, "direct": True, "error": f"{tool} changed the thing for real", "result": result}
    return {"ok": True, "result": result}


def only_reads(tool: Dict[str, Any]) -> bool:
    """What the app's catalogue says of a tool, or what its name does when it says nothing."""
    from src.hoard_link import family as kit
    return bool((tool.get("annotations") or {}).get("readOnlyHint")) or kit._looks_read_only(str(tool.get("name") or ""))


def proposals(*, status: str = "ready", limit: int = 40) -> List[Dict[str, Any]]:
    code, body = hub("GET", "/api/proposals?" + urllib.parse.urlencode({"status": status, "limit": limit}))
    rows = body.get("proposals") if code == 200 and isinstance(body, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("id") and r.get("uri") and r.get("app")]


def proposal(app: str, ident: str, *, timeout: int = 20) -> Optional[Dict[str, Any]]:
    code, body = hub("GET", f"/api/proposals/{urllib.parse.quote(app)}/{urllib.parse.quote(ident)}", timeout=timeout)
    if code != 200 or not isinstance(body, dict):       # a Hub that does not gather them yet: ask the app itself
        body = call(app, "proposal_get", {"proposal": ident}, timeout_s=timeout).get("result")
        if not isinstance(body, dict):
            return None
    found = body.get("proposal") if isinstance(body.get("proposal"), dict) else body
    return found if found.get("id") else None


def decide_proposal(app: str, ident: str, body: Dict[str, Any], *, undo: bool = False) -> Dict[str, Any]:
    path = f"/api/proposals/{urllib.parse.quote(app)}/{urllib.parse.quote(ident)}/" + ("undo" if undo else "decide")
    code, answer = hub("POST", path, body, timeout=90)
    if code == 404 and isinstance(answer, dict) and answer.get("error") == "not found":
        done = call(app, "proposal_undo" if undo else "proposal_decide", {"proposal": ident, **{k: v for k, v in body.items() if k != "by"}})
        return {**(done.get("result") if isinstance(done.get("result"), dict) else {}), "ok": done["ok"], **({} if done["ok"] else {"error": done["error"]})}
    if code is None or not isinstance(answer, dict):
        return {"ok": False, "error": "the Hub does not answer"}
    return answer if "ok" in answer else {"ok": code == 200, **answer}


def emit(event: str, data: Dict[str, Any]) -> bool:
    """Tell the family bus. A Hub that is down is simply not told."""
    try:
        from src import family_services, hub_link
        linked = hub_link.link()
        if linked:
            status, _ = hub("POST", "/api/events", {"type": event, "source": "faustus", "data": data}, 8)
            return status == 200
        family_services.configure()
        from src.hoard_link import family as bus
        return bool(bus.emit(event, data, block=True, timeout=6.0))
    except Exception as exc:  # noqa: BLE001
        logger.debug("night: event %s not sent: %s", event, exc)
        return False
