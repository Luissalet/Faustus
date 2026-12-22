"""Work nobody typed that keeps failing the same way: stop it, wait longer each time, say it once.

An app, a scheduled task, an unattended job or a background follow-up can ask
for the same thing thousands of times while the reason it fails never changes
(a tool that is not connected, an app that is closed). Each of those turns
costs a whole model run and ends the same. The rule here:

* the same request with the same failure ``stalled_request_after`` times in a
  row (default 3; 0 = off) is *stopped*: the next one gets an immediate answer
  that says why, what to do and when it is tried again, and no model runs;
* while it is stopped the cause is checked cheaply when it can be (is the
  connector connected? does the app answer? does the same read work now?).
  The moment it is fixed the request runs again. A cause with no cheap check
  lets one real attempt through after a wait that grows (:data:`WAITS_S`);
* the owner is told once per cause, with what to do about it.

What a person writes is never counted and never stopped.

**The same request.** Callers can name it (``Caller.key``: a task id, the
app's own key). Otherwise the text is compared after removing what changes on
every call: dates, times, ids, prices, numbers (:func:`normalise`). A failure
of the surroundings (nothing about this request: the extension is off) matches
any request written from the same template; a failure of the request itself
also needs the same subject (the page it is about).

**The same failure.** Not only an error: a turn that "finished" is useless
when a tool it needed never worked and nothing else it did worked either, or
when its structured answer came back empty (:class:`Watch`). Two failures are
the same when they share a signature (tool and error code).

Every entry point asks :func:`admit` and reports with :func:`observe` (a
stream) or :func:`record`; ``src/agent_loop.py`` does both for any background
run that did not do it itself, so nothing slips past. State lives in one small
JSON file. Nothing here raises into its caller: a broken guard lets work run.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from src.hoard_link.atomic import replace_with_retry

logger = logging.getLogger(__name__)

DEFAULT_AFTER = 3
WAITS_S = (300.0, 900.0, 1800.0, 3600.0, 7200.0, 14400.0, 21600.0)   # the last one repeats
CHECK_EVERY_S = 60.0        # how often a cheap check of the cause runs
CHECK_FRESH_S = 90.0        # a check younger than this answers a request without running another
CHECK_TIMEOUT_S = 12.0
TRIAL_LEASE_S = 1200.0      # one real attempt at a time; a lost one frees its place after this
KEEP_S = 14 * 86400.0
MAX_ENTRIES = 300
UNSURE_TIMES = 3            # a deduced caller needs this many times more failures
TEXT_KEPT = 6000
ENV_MATCH = 0.7             # same template (a failure of the surroundings)
REQUEST_MATCH = 0.88        # same request (a failure of its own)
HEAD_WORDS = 70

KINDS = ("app", "schedule", "job", "background", "workflow")


@dataclass(frozen=True)
class Caller:
    """Who asked, when it was not a person."""
    kind: str
    name: str
    key: str = ""
    label: str = ""
    #: False when nobody said it and it was only deduced: a click in an app's own page looks the same, so its chat is
    #: not taken from the person and it takes more failures to stop it.
    sure: bool = True

    def clean(self) -> "Caller":
        kind = self.kind if self.kind in KINDS else "background"
        return Caller(kind, str(self.name or "").strip()[:80] or kind, str(self.key or "").strip()[:200],
                      " ".join(str(self.label or "").split())[:120], self.sure)


#: True inside a stream that an outer entry point already watches.
_WATCHED: "contextvars.ContextVar[bool]" = contextvars.ContextVar("faustus_stalled_watched", default=False)

_LOCK = threading.RLock()
_DOC: Optional[Dict[str, Any]] = None
_CHECKS: Dict[str, "asyncio.Task"] = {}


# -- what changes on every call ----------------------------------------------

_URL = re.compile(r"https?://[^\s<>\"')\]}]+", re.I)
_VOLATILE: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), " # "),
    (re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,64}\b", re.I), " # "),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:z|[+-]\d{2}:?\d{2})?)?", re.I), " # "),
    (re.compile(r"\d[\d.,]*\s*(?:eur|euros?|usd|gbp)\b"), " # "),
    (re.compile(r"\b(?:lunes|martes|miercoles|jueves|viernes|sabado|domingo|monday|tuesday|wednesday|thursday|friday|"
                r"saturday|sunday|enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|"
                r"diciembre|january|february|march|april|may|june|july|august|september|october|november|december)\b"),
     " # "),
    (re.compile(r"\d+(?:[.,:/h-]\d+)*"), " # "),
)


def _fold(text: Any) -> str:
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()


def _plain_url(match: "re.Match[str]") -> str:
    """Host and path without the query, or with its volatile parts gone."""
    url = match.group(0).split("?", 1)[0].split("#", 1)[0].rstrip("/.,;:")
    url = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}|\b[0-9a-f]{16,}\b|\b1\d{9}(?:\d{3})?\b", "~", url, flags=re.I)
    return url.split("://", 1)[1].lower()


def normalise(text: Any) -> str:
    """The request without what changes every time: dates, times, ids, prices and numbers."""
    raw = str(text or "")
    # Prices before folding (the currency signs do not survive it); each address counts as one word.
    raw = _URL.sub(lambda m: " " + re.sub(r"\W+", "_", _plain_url(m)) + " ", raw)
    raw = re.sub(r"[€$£]\s*\d[\d.,]*|\d[\d.,]*\s*[€$£]", " # ", raw)
    out = _fold(raw)
    for pattern, replacement in _VOLATILE:
        out = pattern.sub(replacement, out)
    out = re.sub(r"[^\w#]+", " ", out)
    return re.sub(r"(?:# ?)+", "# ", out).strip()[:TEXT_KEPT]


def subject_of(text: Any) -> str:
    """What the request is about: the first page it names."""
    match = _URL.search(str(text or ""))
    return _plain_url(match)[:300] if match else ""


def _grams(text: str) -> frozenset:
    words = text.split()
    if len(words) < 4:
        return frozenset([" ".join(words)])
    return frozenset(" ".join(words[i:i + 3]) for i in range(len(words) - 2))


def _overlap(a: str, b: str) -> float:
    x, y = _grams(a), _grams(b)
    return len(x & y) / max(1, len(x | y))


def similarity(a: str, b: str) -> Tuple[float, float]:
    """``(whole, opening)`` likeness of two normalised requests. The opening counts apart: an app's
    request is usually a fixed instruction followed by data that changes."""
    if a == b:
        return 1.0, 1.0
    head = _overlap(" ".join(a.split()[:HEAD_WORDS]), " ".join(b.split()[:HEAD_WORDS]))
    return _overlap(a, b), head


# -- why it failed -----------------------------------------------------------

#: Tools that find or plan work: their success is not work done.
_HELPERS = frozenset({
    "lookup_tools", "update_plan", "ask_user", "manage_memory", "todowrite", "recall_fixes", "read_artifact",
    "manage_skills", "current_time", "get_time", "hub_apps", "hub_agent_guide", "hub_app_tools",
})
_CODE = re.compile(r"\"code\"\s*:\s*\"([A-Za-z][\w.-]{2,60})\"")
#: (pattern over the failure, kind). The first that matches wins; every kind here is about the
#: surroundings, not about this request.
_KINDS_BY_TEXT: Tuple[Tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"extension_unavailable|extension_disconnected|browser session extension"), "extension"),
    (re.compile(r"\bnot_running\b|\bapp[-_]closed\b|is not running, so its data is unreachable|app is closed"), "app_closed"),
    (re.compile(r"mcp server not connected|connector (?:is )?not connected|reconnect failed|no session for "), "connector"),
    (re.compile(r"needs_auth|not_logged_in|login_required|sign[- ]?in (?:is )?required|token (?:has )?expired|"
                r"\b401\b|unauthori[sz]ed|authentication (?:failed|required)|reauthori[sz]"), "login"),
    (re.compile(r"\b429\b|rate.?limit|quota|insufficient (?:credit|balance|funds)|\b402\b|usage limit"), "limit"),
    (re.compile(r"is (?:switched off|disabled) in settings|disabled_tools"), "disabled"),
    (re.compile(r"econnrefused|connection refused|unreachable|name or service not known|getaddrinfo|"
                r"all connection attempts failed|could not connect|no route to host|network is down"), "unreachable"),
)
ENV_KINDS = frozenset({"approval", "extension", "app_closed", "connector", "login", "limit", "disabled", "unreachable", "model"})


def _base(tool: str) -> str:
    return str(tool or "tool").rsplit("__", 1)[-1]


def _server(tool: str) -> str:
    parts = str(tool or "").split("__", 2)
    return parts[1] if len(parts) == 3 and parts[0] == "mcp" else ""


def classify(tool: str, message: Any, *, args: str = "", down: bool = False) -> Dict[str, Any]:
    """One failure as ``{sig, kind, env, tool, server, code, message, args}``."""
    text = str(message or "")
    folded = _fold(text)
    found = _CODE.search(text)
    code = found.group(1).lower() if found else ""
    kind = next((name for pattern, name in _KINDS_BY_TEXT if pattern.search(folded)), "error")
    if tool == "model" and kind not in ("limit", "login"):
        # The model server is away, or it answered and the turn itself is what fails (too long, malformed).
        kind = "model" if kind == "unreachable" or down else "error"
    short = " ".join(re.sub(r"[{}\[\]\"]+", " ", text).split())[:240]
    if kind != "error":
        code = kind
    elif not code:
        code = " ".join(normalise(text).split()[:12]) or "failed"
    return {"sig": f"{_base(tool)}:{code}", "kind": kind, "env": kind in ENV_KINDS, "tool": str(tool or ""),
            "server": _server(tool), "code": code, "message": short, "args": str(args or "")[:2000]}


def empty_answer(text: str) -> bool:
    """The answer is blank, or is JSON that found nothing (every list in it is empty)."""
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip()
    if not text:
        return True
    end = max(text.rfind("}"), text.rfind("]"))
    if end < 0 or len(text) - end > 12:
        return False
    for match in list(re.finditer(r"[{\[]", text))[:40]:
        try:
            value = json.loads(text[match.start():end + 1])
        except ValueError:
            continue
        if isinstance(value, list):
            return not value
        lists = [v for v in value.values() if isinstance(v, (list, dict))]
        return bool(lists) and not any(lists)
    return False


class Watch:
    """Reads one turn's events and says at the end whether it was worth it."""

    def __init__(self, caller: Caller, text: str, session_id: str = ""):
        self.caller, self.text, self.session_id = caller, str(text or ""), str(session_id or "")
        self.answer = ""
        self.endpoint = ""
        self.tokens = 0
        self.neutral = False            # stopped, or waiting for a person: says nothing either way
        self.finished = False
        self.error: Optional[Dict[str, Any]] = None
        self.worked = False
        self._args: Dict[str, str] = {}
        self._failed: Dict[str, Dict[str, Any]] = {}

    def feed(self, chunk: str) -> None:
        try:
            chunk = str(chunk)
            is_error = chunk.startswith("event: error")
            at = chunk.find("data: ")
            if at < 0 or chunk.startswith("data: [DONE]"):
                self.finished = self.finished or at >= 0
                return
            data = json.loads(chunk[at + 6:].strip())
            if not isinstance(data, dict):
                return
            kind = data.get("type")
            if is_error or kind == "error":
                # 502 with a class of its own means it answered, badly; without one, nobody was there.
                down = data.get("status") in (503, 504) or (
                    data.get("status") == 502 and not str(data.get("error_class") or "").startswith(("model.", "empty", "degen")))
                self.error = classify("model", data.get("error") or data.get("message") or data.get("text"), down=down)
            elif kind is None and isinstance(data.get("delta"), str):
                if not data.get("thinking"):
                    self.answer = (self.answer + data["delta"])[-40000:]
                    if data["delta"].strip():
                        self.error = None        # it recovered and answered
            elif kind == "response_replace":
                self.answer = str(data.get("text") or "")
            elif kind == "tool_start":
                self._args[str(data.get("call_id") or data.get("tool"))] = str(data.get("full_command") or "")
            elif kind == "tool_output":
                self._tool(data)
            elif kind == "ask_user":
                asked = data.get("data") if isinstance(data.get("data"), dict) else data
                self.neutral = self.neutral or asked.get("kind") != "tool_approval"
            elif data.get("status") == "cancelled" or kind in ("cancelled", "budget_exhausted"):
                self.neutral = True
            elif kind == "metrics" and isinstance(data.get("data"), dict):
                usage = data["data"]
                self.tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
        except (ValueError, TypeError):
            pass

    def _tool(self, data: Mapping[str, Any]) -> None:
        tool = str(data.get("tool") or "tool")
        asked = data.get("ask_user")
        if isinstance(asked, dict):
            if asked.get("kind") == "tool_approval":
                # Nobody is there to allow it: asked again and again, it is a failure like any other.
                name = str(asked.get("tool") or asked.get("tool_name") or tool)
                self._failed[tool] = {**classify(name, ""), "sig": f"{_base(name)}:approval", "kind": "approval",
                                      "env": True, "code": "approval"}
            else:
                self.neutral = True
            return
        output = str(data.get("output") or "")
        failed = (bool(data.get("exit_code")) or bool(data.get("blocked"))
                  or data.get("result_status") in ("failed", "denied"))
        if failed:
            args = self._args.get(str(data.get("call_id") or tool), "")
            self._failed.setdefault(tool, classify(tool, output or data.get("error"), args=args))
        else:
            self._failed.pop(tool, None)
            if _base(tool) not in _HELPERS:
                self.worked = True

    def fail(self, error: Any) -> None:
        self.error = classify("model", error if isinstance(error, str) else f"{type(error).__name__}: {error}")

    def failures(self) -> List[Dict[str, Any]]:
        """Why this turn was useless ([] when it was worth it)."""
        if self.error is not None:
            return [{**self.error, "endpoint": self.endpoint}]
        broken = [f for t, f in self._failed.items() if _base(t) not in _HELPERS]
        waiting = [f for f in broken if f["kind"] == "approval"]
        if waiting:
            return waiting
        if broken and (not self.worked or empty_answer(self.answer)):
            return broken
        return []

    @property
    def found_something(self) -> bool:
        return not self.neutral and not self.failures() and not empty_answer(self.answer)


# -- state -------------------------------------------------------------------

def _path() -> str:
    try:
        from src.constants import DATA_DIR
    except Exception:  # noqa: BLE001
        DATA_DIR = "."
    return os.path.join(DATA_DIR, "stalled_requests.json")


def _doc() -> Dict[str, Any]:
    global _DOC
    if _DOC is None:
        try:
            with open(_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            entries = [e for e in data.get("entries", []) if isinstance(e, dict) and e.get("id") and e.get("causes")]
            _DOC = {"entries": entries}
        except (OSError, ValueError, AttributeError):
            _DOC = {"entries": []}
    return _DOC


def _save(now: float) -> None:
    doc = _doc()
    doc["entries"] = sorted((e for e in doc["entries"] if now - float(e.get("last_at") or 0) < KEEP_S),
                            key=lambda e: float(e.get("last_at") or 0))[-MAX_ENTRIES:]
    try:
        path = _path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False)
        replace_with_retry(tmp, path)
    except OSError:
        logger.debug("stalled requests not saved", exc_info=True)


def after() -> int:
    try:
        from src.settings import get_setting
        value = get_setting("stalled_request_after", DEFAULT_AFTER)
        return max(0, int(DEFAULT_AFTER if value is None or value == "" else value))
    except Exception:  # noqa: BLE001
        return DEFAULT_AFTER


def _cause(entry: Mapping[str, Any]) -> Dict[str, Any]:
    causes = entry.get("causes") or [{}]
    return next((c for c in causes if c.get("env")), causes[0])


def _find(caller: Caller, text: str, subject: str) -> List[Dict[str, Any]]:
    """The entries that are this request, the closest first (caller holds the lock)."""
    found = []
    for entry in _doc()["entries"]:
        if entry.get("kind") != caller.kind or entry.get("name") != caller.name:
            continue
        whole, head = similarity(text, str(entry.get("text") or ""))
        same_key = bool(caller.key) and caller.key == entry.get("key")
        if _cause(entry).get("env"):
            ok = max(whole, head) >= ENV_MATCH
        elif caller.key and entry.get("key") and not same_key:
            ok = False
        else:
            ok = subject == str(entry.get("subject") or "") and (
                whole >= REQUEST_MATCH or (bool(subject) and head >= REQUEST_MATCH))
        # A named request whose text was rewritten is a new one: what was wrong may be what they fixed.
        if ok or (same_key and max(whole, head) >= 0.5):
            found.append((max(whole, head) + (1.0 if same_key else 0.0), entry))
    return [entry for _, entry in sorted(found, key=lambda pair: -pair[0])]


# -- the words ---------------------------------------------------------------

_WORDS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "approval": {"es": ("espera tu permiso para usar {name}", "Respóndele en Aprobaciones."),
                 "en": ("it waits for your permission to use {name}", "Answer it in Approvals.")},
    "extension": {"es": ("la extensión del navegador no está conectada", "Abre el navegador que tiene la extensión de Faustus."),
                  "en": ("the browser extension is not connected", "Open the browser that has the Faustus extension.")},
    "app_closed": {"es": ("{name} está cerrada", "Abre {name}."),
                   "en": ("{name} is closed", "Open {name}.")},
    "connector": {"es": ("{name} no está conectado", "Conéctalo en Ajustes, Conectores."),
                  "en": ("{name} is not connected", "Connect it in Settings, Connectors.")},
    "login": {"es": ("{name} pide iniciar sesión", "Inicia sesión en {name}."),
              "en": ("{name} asks to sign in", "Sign in to {name}.")},
    "limit": {"es": ("{name} ha llegado a su límite", "Espera a que se renueve o usa otro."),
              "en": ("{name} reached its limit", "Wait until it renews or use another one.")},
    "disabled": {"es": ("{name} está desactivada", "Actívala en Ajustes."),
                 "en": ("{name} is switched off", "Switch it on in Settings.")},
    "unreachable": {"es": ("{name} no responde", "Comprueba que está en marcha."),
                    "en": ("{name} does not answer", "Check that it is running.")},
    "model": {"es": ("el modelo no responde", "Arranca el modelo o elige otro."),
              "en": ("the model does not answer", "Start the model or choose another one.")},
    "error": {"es": ("{name} falla siempre igual: {message}", "Mira el último intento y corrige la petición."),
              "en": ("{name} always fails the same way: {message}", "Read the last attempt and fix the request.")},
}


def language() -> str:
    """The interface language the person chose (single-user prefs), Spanish when they never did."""
    try:
        from routes.prefs_routes import _load_for_user
        found = _load_for_user(None).get("ui_language")
        return "en" if str(found or "es").lower().startswith("en") else "es"
    except Exception:  # noqa: BLE001
        return "es"


def _tool_name(cause: Mapping[str, Any]) -> str:
    server = str(cause.get("server") or "")
    if server:
        try:
            from src.agent_tools import get_mcp_manager
            name = str((get_mcp_manager()._connections.get(server) or {}).get("name") or "")  # type: ignore[union-attr]
            if name:
                return re.sub(r"^Built-in:\s*", "", name)
        except Exception:  # noqa: BLE001
            pass
    tool = str(cause.get("tool") or "")
    return server or (_base(tool) if tool and tool != "model" else "")


def words(entry: Mapping[str, Any], lang: str = "") -> Dict[str, str]:
    lang = "en" if (lang or language()).startswith("en") else "es"
    cause = _cause(entry)
    reason, fix = _WORDS.get(str(cause.get("kind")), _WORDS["error"])[lang]
    name = str(cause.get("label") or "") or _tool_name(cause) or ("the task" if lang == "en" else "la tarea")
    values = {"name": name, "message": str(cause.get("message") or cause.get("code") or "")[:160]}
    return {"reason": reason.format(**values), "fix": fix.format(**values)}


def _clock(at: float, now: float) -> str:
    return time.strftime("%H:%M" if at - now < 20 * 3600 else "%d/%m %H:%M", time.localtime(at))


def _checkable(entry: Mapping[str, Any]) -> bool:
    return bool(entry.get("checkable")) and int(entry.get("misled") or 0) < 2


def answer_for(entry: Mapping[str, Any], *, now: Optional[float] = None, lang: str = "") -> Dict[str, Any]:
    """What a caller gets at once instead of a run."""
    now = time.time() if now is None else now
    lang = "en" if (lang or language()).startswith("en") else "es"
    said = words(entry, lang)
    until = float(entry.get("retry_at") or now)
    if float(entry.get("trial_until") or 0) > now:
        until = max(until, now + 60.0)
    check = _checkable(entry)
    wait = CHECK_EVERY_S if check else max(1.0, until - now)
    count = int(entry.get("streak") or 0)
    if lang == "en":
        when = "Faustus checks it every minute and runs it again as soon as it works." if check else \
            f"It is tried again at {_clock(until, now)}."
        text = f"Not run: {said['reason']} ({count} times in a row). {said['fix']} {when}"
    else:
        when = "Faustus lo comprueba cada minuto y vuelve a hacerlo en cuanto funcione." if check else \
            f"Se vuelve a intentar a las {_clock(until, now)}."
        text = f"No se ha hecho: {said['reason']} ({count} veces seguidas). {said['fix']} {when}"
    cause = _cause(entry)
    retry_at = now + wait
    return {
        "type": "request_paused", "status": "request_paused", "paused": True, "code": "repeated_failure",
        "stalled_id": entry["id"], "kind": "stalled", "text": text, "reason": said["reason"], "fix": said["fix"],
        "cause": {"kind": cause.get("kind"), "code": cause.get("code"), "tool": cause.get("tool"),
                  "message": cause.get("message")},
        "failures": count, "since": entry.get("first_at"), "checks_itself": check,
        "retry_at": round(retry_at, 1), "pause_until": round(retry_at, 1), "retry_after_s": round(wait, 1),
        "retry_at_iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(retry_at)),
    }


# -- cheap checks ------------------------------------------------------------

async def check_cause(cause: Mapping[str, Any]) -> Optional[bool]:
    """Does what failed work now? True, False, or None when only a real attempt can tell. No model runs."""
    kind = cause.get("kind")
    try:
        if kind == "model":
            url = str(cause.get("endpoint") or "")
            return await _model_answers(url) if url else None
        if kind not in ENV_KINDS or kind in ("approval", "limit", "disabled"):
            return None
        from src.agent_tools import get_mcp_manager
        manager = get_mcp_manager()
        server, tool = str(cause.get("server") or ""), str(cause.get("tool") or "")
        if manager is None or not server:
            return None
        status = str((manager.get_server_status(server) or {}).get("status") or "")
        if status in ("error", "timeout", "needs_auth", "connecting", "disconnected"):
            return False
        if kind == "connector":
            return status in ("connected", "degraded") or None
        if kind == "extension":
            arguments: Any = {"action": "tabs"}
        else:
            arguments = json.loads(cause.get("args") or "{}")
            if not isinstance(arguments, dict) or not manager.annotated_readonly_tool_allowed(tool):
                return None
        # `_call_tool_once`, not `call_tool`: looking must not open the app the person closed.
        result = await manager._call_tool_once(tool, arguments)
        if not isinstance(result, dict):
            return None
        if not result.get("exit_code") and not result.get("error"):
            return True
        text = " ".join(str(result.get(k) or "") for k in ("error", "stderr", "output", "stdout"))
        return False if classify(tool, text)["kind"] == kind else None
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("cheap check failed", exc_info=True)
        return None


async def _model_answers(chat_url: str) -> Optional[bool]:
    import httpx

    from src.endpoint_resolver import build_models_url, normalize_base
    url = build_models_url(normalize_base(chat_url))
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            return (await client.get(url)).status_code < 500
    except httpx.HTTPError:
        return False


#: Replaced by tests.
checker: Callable[[Mapping[str, Any]], Awaitable[Optional[bool]]] = check_cause


async def _check(entry_id: str) -> Optional[bool]:
    """Run the entry's cheap check (one at a time) and book what it says."""
    with _LOCK:
        entry = _by_id(entry_id)
        cause = dict(_cause(entry)) if entry else None
    if cause is None:
        return True
    try:
        works = await asyncio.wait_for(checker(cause), timeout=CHECK_TIMEOUT_S)
    except (asyncio.TimeoutError, TimeoutError):
        works = None
    now = time.time()
    with _LOCK:
        entry = _by_id(entry_id)
        if entry is None:
            return True
        entry["checked_at"], entry["works"] = now, works
        entry["checkable"] = works is not None or bool(entry.get("checkable"))
        if works is False and float(entry.get("retry_at") or 0) <= now:
            _wait_more(entry, now)              # still broken: the wait grows and nothing was spent
        elif works and _checkable(entry):
            _lift(entry, now, "check")
        _save(now)
    return works


async def _check_shared(entry_id: str) -> Optional[bool]:
    task = _CHECKS.get(entry_id)
    if task is None or task.done():
        task = asyncio.create_task(_check(entry_id))
        _CHECKS[entry_id] = task
        task.add_done_callback(lambda t: _CHECKS.pop(entry_id, None) if _CHECKS.get(entry_id) is t else None)
    return await asyncio.shield(task)


async def sweep() -> int:
    """Look at every stopped cause that can be checked cheaply. Returns how many were lifted."""
    now = time.time()
    with _LOCK:
        due = [e["id"] for e in _doc()["entries"]
               if e.get("stopped_at") and _checkable(e) and now - float(e.get("checked_at") or 0) >= CHECK_EVERY_S - 1]
    if not due:
        return 0
    results = await asyncio.gather(*(_check_shared(i) for i in due[:20]), return_exceptions=True)
    return sum(1 for r in results if r is True)


# -- the rule ----------------------------------------------------------------

def _by_id(entry_id: str) -> Optional[Dict[str, Any]]:
    return next((e for e in _doc()["entries"] if e["id"] == entry_id), None)


def _wait_more(entry: Dict[str, Any], now: float) -> None:
    entry["step"] = int(entry.get("step") or 0) + 1
    entry["retry_at"] = now + WAITS_S[min(entry["step"], len(WAITS_S)) - 1]
    entry["trial_until"] = 0


def _lift(entry: Dict[str, Any], now: float, how: str) -> None:
    """Let it run again. It keeps its history until a run goes well, so a cause that only looked fixed
    stops it again on the first failure."""
    entry.update(stopped_at=None, lifted_at=now, lifted_by=how, trial_until=0, retry_at=0)
    logger.info("[stalled] %s/%s runs again (%s)", entry["kind"], entry["name"], how)


async def admit(caller: Optional[Caller], text: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """None when the request may run, else the answer its caller gets at once."""
    if caller is None or after() <= 0:
        return None
    try:
        caller = caller.clean()
        norm, subject = normalise(text), subject_of(text)
        t = time.time() if now is None else now
        with _LOCK:
            entry = next((e for e in _find(caller, norm, subject) if e.get("stopped_at")), None)
            if entry is None:
                return None
            entry_id = entry["id"]
            fresh = t - float(entry.get("checked_at") or 0) < CHECK_FRESH_S
            due = float(entry.get("retry_at") or 0) <= t and float(entry.get("trial_until") or 0) <= t
            look = _checkable(entry) and not fresh and due
        if look:
            await _check_shared(entry_id)
        with _LOCK:
            entry = _by_id(entry_id)
            if entry is None or not entry.get("stopped_at"):
                return None
            if (float(entry.get("retry_at") or 0) <= t and float(entry.get("trial_until") or 0) <= t
                    and not (_checkable(entry) and entry.get("works") is False)):
                entry["trial_until"] = t + TRIAL_LEASE_S       # one real attempt; the rest keep waiting
                _save(t)
                return None
            entry["refused"] = int(entry.get("refused") or 0) + 1
            entry["last_asked_at"] = t
            _save(t)
            return answer_for(entry, now=t)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a broken guard never blocks work
        logger.warning("stalled-request gate failed open", exc_info=True)
        return None


def record(caller: Optional[Caller], text: str, failures: Optional[List[Dict[str, Any]]], *, tokens: int = 0,
           session_id: str = "", now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Book how one run ended: ``failures`` empty = it was worth it. Returns the entry when it is now stopped."""
    if caller is None or after() <= 0:
        return None
    try:
        caller = caller.clean()
        t = time.time() if now is None else now
        norm, subject = normalise(text), subject_of(text)
        limit = after() * (1 if caller.sure else UNSURE_TIMES)
        tell = None
        with _LOCK:
            doc = _doc()
            matches = _find(caller, norm, subject)
            if not failures:
                if matches:
                    gone = {e["id"] for e in matches}
                    doc["entries"] = [e for e in doc["entries"] if e["id"] not in gone]
                    _save(t)
                return None
            signatures = {f["sig"]: f for f in failures}
            entry = next((e for e in matches if any(c.get("sig") in signatures for c in e["causes"])), None)
            stale = {e["id"] for e in matches if e is not entry}
            if stale:                               # it fails, but not like before: that run of failures is over
                doc["entries"] = [e for e in doc["entries"] if e["id"] not in stale]
            if entry is None:
                entry = {"id": uuid.uuid4().hex[:12], "kind": caller.kind, "name": caller.name, "key": caller.key,
                         "label": caller.label, "text": norm, "subject": subject,
                         "sample": " ".join(str(text or "").split())[:300], "first_at": t, "streak": 0, "step": 0,
                         "refused": 0, "causes": [dict(f) for f in failures][:6]}
                doc["entries"].append(entry)
            else:
                entry["causes"] = [{**c, **signatures[c["sig"]]} for c in entry["causes"] if c.get("sig") in signatures]
            cause = _cause(entry)
            cause.setdefault("label", _tool_name(cause))
            entry["streak"] = int(entry["streak"]) + 1
            entry.update(last_at=t, session_id=session_id or entry.get("session_id") or "",
                         tokens=int(entry.get("tokens") or 0) + max(0, int(tokens or 0)))
            if entry.get("lifted_by") == "check":
                entry["misled"] = int(entry.get("misled") or 0) + 1
            entry["lifted_by"] = None
            if entry["streak"] >= limit:
                newly = not entry.get("stopped_at") and not entry.get("notified_at")
                entry["stopped_at"] = entry.get("stopped_at") or t
                entry["checkable"] = bool(entry.get("checkable")) or (
                    cause.get("kind") in ("extension", "connector") or
                    (cause.get("kind") == "model" and bool(cause.get("endpoint"))))
                entry["works"] = None
                _wait_more(entry, t)
                if newly:
                    told = any(e is not entry and e.get("stopped_at") and e.get("notified_at")
                               and _cause(e).get("sig") == cause.get("sig") for e in doc["entries"])
                    entry["notified_at"] = t
                    tell = None if told else dict(entry)
            _save(t)
            stopped = dict(entry) if entry.get("stopped_at") else None
        if tell:
            _notify(tell, t)
        return stopped
    except Exception:  # noqa: BLE001
        logger.warning("stalled-request bookkeeping failed", exc_info=True)
        return None


_WHO = {"es": {"app": "{name}", "schedule": "Tarea «{name}»", "job": "Trabajo «{name}»", "background": "Trabajo de fondo",
               "workflow": "Flujo «{name}»"},
        "en": {"app": "{name}", "schedule": "Task “{name}”", "job": "Job “{name}”", "background": "Background work",
               "workflow": "Workflow “{name}”"}}


def who(entry: Mapping[str, Any], lang: str = "") -> str:
    lang = "en" if (lang or language()).startswith("en") else "es"
    name = str(entry.get("name") or "")
    if entry.get("kind") == "app":
        name = name[:1].upper() + name[1:]
    text = _WHO[lang].get(str(entry.get("kind")), "{name}").format(name=name)
    label = str(entry.get("label") or "")
    return f"{text} · {label}" if label and label != name else text


def _notify(entry: Mapping[str, Any], now: float) -> None:
    """Say it once, through the bus push and the chat bridges already listen to."""
    try:
        from src import notifications
        lang = language()
        said = words(entry, lang)
        reason = said["reason"][:1].upper() + said["reason"][1:]
        title = (f"{who(entry, lang)}: stopped" if lang == "en" else f"{who(entry, lang)}: parado")
        notifications.emit("request_stalled", owner=None, title=title[:140], body=f"{reason}. {said['fix']}",
                           session_id=entry.get("session_id") or None,
                           data={"stalled_id": entry["id"], "cause": _cause(entry).get("kind")})
    except Exception:  # noqa: BLE001
        logger.debug("stalled-request notification failed", exc_info=True)


# -- a stream ----------------------------------------------------------------

def watched() -> bool:
    return _WATCHED.get()


def release(caller: Optional[Caller], text: str) -> None:
    """The run ended without saying anything (stopped by hand, waiting for a person): give back its attempt."""
    if caller is None:
        return
    caller = caller.clean()
    with _LOCK:
        for entry in _find(caller, normalise(text), subject_of(text)):
            entry["trial_until"] = 0


async def observe(stream: AsyncGenerator[str, None], caller: Optional[Caller], text: str, *, session_id: str = "",
                  endpoint: str = "", book: bool = True,
                  done: Optional[Callable[[Watch], None]] = None) -> AsyncGenerator[str, None]:
    """Pass a turn's events through and book how it ended (``book=False``: only tell ``done``). A nested loop
    inside it is not counted again."""
    if caller is None:
        async for chunk in stream:
            yield chunk
        return
    watch = Watch(caller, text, session_id)
    token = _WATCHED.set(True)
    try:
        async for chunk in stream:
            watch.feed(chunk)
            yield chunk
    except (GeneratorExit, asyncio.CancelledError):
        watch.neutral = watch.neutral or not watch.finished
        raise
    except Exception as exc:
        watch.fail(exc)
        raise
    finally:
        try:
            _WATCHED.reset(token)
        except (ValueError, RuntimeError):
            pass                                    # closed from another task: the context dies with it
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()
        watch.endpoint = endpoint
        if book and watch.neutral:
            release(caller, text)
        elif book:
            record(caller, text, watch.failures(), tokens=watch.tokens, session_id=session_id)
        if done is not None:
            try:
                done(watch)
            except Exception:  # noqa: BLE001
                logger.debug("stalled-request callback failed", exc_info=True)


async def paused_stream(answer: Mapping[str, Any]) -> AsyncGenerator[str, None]:
    """The refusal as a turn any client already reads: a typed event, its text, the end."""
    yield f"data: {json.dumps(dict(answer), ensure_ascii=False)}\n\n"
    yield f"data: {json.dumps({'delta': answer['text']}, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


def paused_headers(answer: Mapping[str, Any]) -> Dict[str, str]:
    return {"Retry-After": str(max(1, int(float(answer["retry_after_s"]) + 0.999))),
            "X-Faustus-Paused": str(answer["stalled_id"])}


# -- the list ----------------------------------------------------------------

def _row(entry: Mapping[str, Any], now: float, lang: str) -> Dict[str, Any]:
    said, cause = words(entry, lang), _cause(entry)
    streak = max(1, int(entry.get("streak") or 1))
    return {
        "id": entry["id"], "kind": entry["kind"], "name": entry["name"], "label": entry.get("label") or "",
        "who": who(entry, lang), "request": entry.get("sample") or "", "reason": said["reason"], "fix": said["fix"],
        "cause": {"kind": cause.get("kind"), "code": cause.get("code"), "tool": cause.get("tool"),
                  "message": cause.get("message")},
        "stopped": bool(entry.get("stopped_at")), "failures": streak, "first_at": entry.get("first_at"),
        "last_at": entry.get("last_at"), "stopped_at": entry.get("stopped_at"),
        "retry_at": entry.get("retry_at") or None, "checks_itself": _checkable(entry),
        "checked_at": entry.get("checked_at"), "trying": float(entry.get("trial_until") or 0) > now,
        "avoided": int(entry.get("refused") or 0), "tokens_each": int(entry.get("tokens") or 0) // streak,
        "session_id": entry.get("session_id") or None,
    }


def listing(*, lang: str = "", everything: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]:
    """What is stopped (``everything``: also what is failing but still runs), the latest first."""
    t = time.time() if now is None else now
    with _LOCK:
        rows = [_row(e, t, lang or language()) for e in _doc()["entries"] if everything or e.get("stopped_at")]
    return sorted(rows, key=lambda r: -float(r["stopped_at"] or r["last_at"] or 0))


async def try_now(entry_id: str, *, lang: str = "") -> Optional[Dict[str, Any]]:
    """The «Try now» button: check the cause; when it can only be tried for real, let the next request through."""
    with _LOCK:
        entry = _by_id(entry_id)
        if entry is None:
            return None
        row = _row(entry, time.time(), lang or language())
    works = await _check_shared(entry_id)
    now = time.time()
    with _LOCK:
        entry = _by_id(entry_id)
        if entry is not None and works is not False and entry.get("stopped_at"):
            if works:
                _lift(entry, now, "check")
            else:
                entry.update(retry_at=now, trial_until=0)
            _save(now)
        if entry is not None:
            row = _row(entry, now, lang or language())
    return {**row, "outcome": "works" if works else "still_failing" if works is False else "next_attempt"}


def key_of(entry_id: str) -> str:
    with _LOCK:
        return str((_by_id(entry_id) or {}).get("key") or "")


def known(caller: Optional[Caller], text: str) -> bool:
    """This request already failed before (a run the person asked for counts only then)."""
    if caller is None:
        return False
    with _LOCK:
        return bool(_find(caller.clean(), normalise(text), subject_of(text)))


def forget(entry_id: str) -> bool:
    """Start counting again from zero."""
    with _LOCK:
        doc = _doc()
        before = len(doc["entries"])
        doc["entries"] = [e for e in doc["entries"] if e["id"] != entry_id]
        if len(doc["entries"]) == before:
            return False
        _save(time.time())
        return True


def render_text(rows: List[Dict[str, Any]], lang: str = "") -> str:
    english = (lang or language()).startswith("en")
    if not rows:
        return "Nothing is stopped." if english else "No hay nada parado."
    return "\n".join(
        f"- {r['who']} · {r['reason']} ({r['failures']}×) · {r['fix']} [{r['id']}]" for r in rows)


def reset_for_tests() -> None:
    global _DOC
    with _LOCK:
        _DOC = {"entries": []}
    _CHECKS.clear()
