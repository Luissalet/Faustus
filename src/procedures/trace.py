"""What a turn asked its tools and what they answered, kept whole, and which of those calls were of any use.

`recorded` wraps the tool dispatcher: while a turn has a `Recorder`, every call the turn makes (not the calls a tool makes
inside itself) is noted with its raw arguments and its raw answer. `case_from` turns that into a solved case, and `useful`
keeps the calls the answer or a later call depends on: repeated searches and readings nobody used are left out.
"""
from __future__ import annotations

import contextvars
import functools
import datetime as dt
import json
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from src.procedures.program import effect_of, fold, number, walk

MAX_PAYLOAD_CHARS = 400_000
MAX_PAGE_CHARS = 3_000_000
_ACTIVE: "contextvars.ContextVar[Optional[Recorder]]" = contextvars.ContextVar("procedure_recorder", default=None)
_INSIDE: "contextvars.ContextVar[Optional[Recorder]]" = contextvars.ContextVar("procedure_recorder_inside", default=None)
_CALL: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar("procedure_recorder_call", default=None)

#: The name a tool's plain-text argument goes by.
TEXT_ARGUMENT = {"web_fetch": "url", "web_search": "query"}
#: Fields a tool result carries about the call, not about the answer.
_ENVELOPE = frozenset("""exit_code untrusted_content evidence_refs schema_validation_receipt stderr stdout output network repairs argument_errors
images auto_started_app structured_content web_sources extraction_quality duration_ms execution_target skill_receipt links headings format
source_type is_official look quality_note success step_snapshot""".split())
#: Tools whose call is about the conversation, not about the request.
_ASIDE = frozenset("""ask_user update_plan todowrite lookup_tools tool_search find_tools load_skill manage_skills manage_memory memory_leases
procedures_list procedures_get procedures_compile procedures_run procedures_edit procedures_disable procedures_versions
miniapp_make miniapp_change miniapp_keep miniapp_list""".split())


# ── results ──────────────────────────────────────────────────────────────

def _json_in(text: str) -> Any:
    body = text.strip()
    if body[:1] not in "{[":
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def payload_of(result: Any) -> Any:
    """The answer inside a tool result: JSON when it is JSON, otherwise its text."""
    if not isinstance(result, Mapping):
        return result
    if isinstance(result.get("structured_content"), Mapping):
        return dict(result["structured_content"])
    text = next((result[k] for k in ("output", "stdout", "content", "response", "results") if isinstance(result.get(k), str) and result[k].strip()), "")
    parsed = _json_in(text)
    if parsed is not None:
        return parsed
    data = {k: v for k, v in result.items() if k not in _ENVELOPE and isinstance(v, (dict, list)) and v}
    if data:
        return {"text": text, **data} if text else data
    if text:
        return text
    return {k: v for k, v in result.items() if k not in _ENVELOPE}


def outcome(tool: str, result: Any) -> Tuple[str, str]:
    """("ok" | "error" | "pending" | "needs_user" | "approval", reason) of a tool result."""
    if isinstance(result, Mapping):
        if result.get("approval_required") or (result.get("blocked") is True and result.get("policy") == "external_untrusted_context"):
            return "approval", str(result.get("error") or "it needs your approval")
        if isinstance(result.get("ask_user"), Mapping):
            return "needs_user", str(result["ask_user"].get("question") or "")
    from src.recipe_execution import classify
    status, detail, _wait = classify(tool, result)
    if status in ("pending", "queued"):
        return "pending", detail
    if status != "ok":
        if isinstance(result, Mapping) and result.get("stderr") and not result.get("error"):
            detail = str(result["stderr"])[:500]
        return "error", detail
    payload = payload_of(result)
    if isinstance(payload, Mapping):
        if payload.get("status") == "needs_user":
            return "needs_user", str(payload.get("question") or "")
        if payload.get("ok") is False or payload.get("status") in ("failed", "error"):
            return "error", str(payload.get("error") or payload.get("message") or payload.get("code") or "the tool refused it")[:500]
    return "ok", ""


def arguments_of(tool: str, content: Any) -> Dict[str, Any]:
    if isinstance(content, Mapping):
        return dict(content)
    parsed = _json_in(str(content or ""))
    if isinstance(parsed, dict):
        return parsed
    return {TEXT_ARGUMENT.get(tool, "content"): str(content or "").strip()}


# ── recording ────────────────────────────────────────────────────────────

class Recorder:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def open(self, block: Any, approved: bool) -> Dict[str, Any]:
        tool = str(getattr(block, "tool_type", "") or "")
        slot = {"tool": tool, "args": arguments_of(tool, getattr(block, "content", "")), "approved": approved, "started": time.monotonic()}
        self.calls.append(slot)
        return slot

    @staticmethod
    def close(slot: Dict[str, Any], output: Any) -> None:
        result = output[1] if isinstance(output, tuple) and len(output) > 1 else output
        state, why = outcome(slot["tool"], result)
        slot.update(state=state, why=why, payload=payload_of(result), ms=round((time.monotonic() - slot.pop("started")) * 1000))

    def __enter__(self) -> "Recorder":
        self._token = _ACTIVE.set(self)
        return self

    def __exit__(self, *_exc: Any) -> None:
        try:
            _ACTIVE.reset(self._token)
        except ValueError:          # closed from another task: the value dies with that context
            _ACTIVE.set(None)


def recorded(dispatch: Any) -> Any:
    """The tool dispatcher, noting each call for the turn's recorder. It changes no call and no answer."""
    @functools.wraps(dispatch)
    async def call(block: Any, *args: Any, **kwargs: Any) -> Any:
        recorder = _ACTIVE.get()
        if recorder is None or _INSIDE.get() is recorder:
            return await dispatch(block, *args, **kwargs)
        slot = recorder.open(block, kwargs.get("exact_approval") is not None)
        inside, current = _INSIDE.set(recorder), _CALL.set(slot)
        try:
            output = await dispatch(block, *args, **kwargs)
        finally:
            _INSIDE.reset(inside)
            _CALL.reset(current)
        try:
            recorder.close(slot, output)
        except Exception:  # noqa: BLE001 - noting a call never changes it
            slot.update(state="error", why="the answer could not be read", payload=None)
        return output
    return call


def wants_page() -> bool:
    return _CALL.get() is not None


def note_page(url: str, body: Any, content_type: str = "") -> None:
    """The document a reading tool received, so rules can be learned from it. Nothing happens outside a recorded turn."""
    slot = _CALL.get()
    if slot is not None and isinstance(body, str) and 0 < len(body) <= MAX_PAGE_CHARS:
        slot.setdefault("pages", []).append({"url": url, "body": body, "type": content_type})


# ── cases ────────────────────────────────────────────────────────────────

def request_text(content: Any) -> str:
    if isinstance(content, list):
        content = " ".join(str(b.get("text") or "") for b in content if isinstance(b, Mapping))
    return re.sub(r"\s+", " ", str(content or "")).strip()


_LOOKS = frozenset("browser_snapshot browser_take_screenshot browser_wait_for".split())


def _browsed(steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Going to an address with the browser and looking at it is reading a page, as long as nothing was pressed there."""
    names = [s["tool"].rsplit("__", 1)[-1] if s["tool"].startswith("mcp__") and "__browser_" in s["tool"] else "" for s in steps]
    if any(n and n != "browser_navigate" and n not in _LOOKS for n in names):
        return steps
    out: List[Dict[str, Any]] = []
    for name, s in zip(names, steps):
        text = s["payload"] if isinstance(s["payload"], str) else json.dumps(s["payload"], ensure_ascii=False) if s["payload"] is not None else ""
        if name == "browser_navigate" and s["ok"] and s["args"].get("url"):
            out.append({**s, "tool": "web_fetch", "args": {"url": s["args"]["url"]}, "effect": "read", "payload": text, "browsed": True})
        elif name in _LOOKS and out and out[-1].get("browsed"):
            out[-1]["payload"] = (out[-1]["payload"] + "\n" + text)[:MAX_PAYLOAD_CHARS]
            out[-1]["ms"] += s["ms"]
        else:
            out.append(s)
    return out


def case_from(request: str, calls: Sequence[Mapping[str, Any]], answer: str, *, at: Optional[float] = None, tokens: int = 0, seconds: float = 0,
              model: str = "", trigger: str = "", session_id: str = "") -> Optional[Dict[str, Any]]:
    """A solved case, or None when the turn holds nothing that could be repeated."""
    steps = []
    for call in calls:
        if call.get("tool") in _ASIDE or "state" not in call:
            continue
        if call["state"] in ("pending", "needs_user", "approval"):
            return None
        body = json.dumps(call.get("payload"), ensure_ascii=False, default=str)
        step = {"tool": call["tool"], "args": dict(call.get("args") or {}), "ok": call["state"] == "ok", "why": call.get("why") or "",
                "payload": json.loads(body) if len(body) <= MAX_PAYLOAD_CHARS else None, "ms": call.get("ms") or 0,
                "effect": call.get("effect") or effect_of(call["tool"], call.get("args") or {}, str(call.get("app") or "")), "approved": bool(call.get("approved"))}
        if len(body) > MAX_PAYLOAD_CHARS:
            step["too_large"] = len(body)
        for key in ("app", "pages"):
            if call.get(key):
                step[key] = call[key]
        steps.append(step)
    steps = _browsed(steps)
    if not any(s["ok"] for s in steps) or not request.strip():
        return None
    return {"request": request_text(request), "steps": steps, "answer": (answer or "").strip(), "at": at or time.time(), "tokens": int(tokens or 0),
            "seconds": round(float(seconds or 0), 2), "model": model, "trigger": trigger, "session_id": session_id}


# ── which calls mattered ─────────────────────────────────────────────────

NUMBER = re.compile(r"(?<![\w.,])[-−]?\d[\d.,]*(?<![.,])")


def numbers_in(text: str) -> Set[float]:
    return {n for m in NUMBER.finditer(text) if (n := number(m.group(0))) is not None}


class Said:
    """Stands for "whatever this answer said": a value agrees with it when the answer contains it."""

    def __init__(self, answer: str):
        self.text, self.numbers = f" {fold(answer)} ", numbers_in(answer)

    def __contains__(self, value: Any) -> bool:
        if isinstance(value, bool) or value is None:
            return False
        n = number(value)
        if n is not None:
            return any(x in self.numbers for x in (n, round(n, 2), round(n, 1), float(round(n))))
        text = fold(value)
        return len(text) >= 2 and re.search(r"(?<!\w)" + re.escape(text) + r"(?!\w)", self.text) is not None


class _Needs:
    """Values still without an origin while the calls of a case are read from the last to the first."""

    def __init__(self, answer: str, request: str):
        self.request, self.request_numbers = f" {fold(request)} ", numbers_in(request)
        self.text = f" {fold(answer)} "
        self.numbers = numbers_in(answer) - self.request_numbers
        self.long_words = {w for w in re.findall(r"\w{6,}", self.text) if w not in self.request}
        self.exact: Set[str] = set()

    def _known(self, value: str) -> bool:
        return not value or value in self.request

    def want(self, args: Mapping[str, Any]) -> None:
        for path, value in walk(args):
            if isinstance(value, bool) or value is None:
                continue
            n, names = number(value), path.lower().endswith(("id", "uri", "ref", "key"))
            if n is not None and n not in self.request_numbers and (abs(n) > 1 or names):
                self.numbers.add(n)
            text = fold(value)
            code = bool(re.search(r"\d", text) and re.search(r"[a-z]", text))
            if text and not self._known(text) and (len(text) >= 3 or names or code):
                self.exact.add(text)

    def take(self, payload: Any) -> bool:
        """Whether the payload gives something that is still needed; what it gives is no longer needed."""
        found_numbers: Set[float] = set()
        found_exact: Set[str] = set()
        in_answer = False
        words: Set[str] = set()
        for _path, value in walk(payload):
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, (int, float)):
                if float(value) in self.numbers:
                    found_numbers.add(float(value))
                continue
            text = fold(value)
            if len(text) <= 300:
                if len(text) >= 3 and not self._known(text) and re.search(r"(?<!\w)" + re.escape(text) + r"(?!\w)", self.text):
                    in_answer = True
                n = number(value)
                if n is not None and n in self.numbers:
                    found_numbers.add(n)
            else:
                words |= self.long_words & set(re.findall(r"\w{6,}", text))
            if len(text) > 40 or text.count(" ") > 3:
                found_numbers |= self.numbers & numbers_in(str(value))
            found_exact |= {e for e in self.exact if e == text or (len(e) >= 4 and e in text)}
        self.numbers -= found_numbers
        self.exact -= found_exact
        return bool(found_numbers or found_exact or in_answer or len(words) >= 3)


def _call_key(step: Mapping[str, Any]) -> str:
    return step["tool"] + json.dumps(step["args"], ensure_ascii=False, sort_keys=True, default=str)


def useful(case: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The calls that gave the answer, in order: without failures, repetitions or readings nobody used."""
    steps, last = [dict(s) for s in case["steps"] if s["ok"]], {}
    for i, s in enumerate(steps):
        last[_call_key(s)] = i
    steps = [s for i, s in enumerate(steps) if last[_call_key(s)] == i or s["effect"] != "read"]
    sums: List[int] = []                               # calls whose figures the answer added up, counted or compared
    for _again in range(3):
        needs, kept = _Needs(case.get("answer") or "", case["request"]), []
        for i in range(len(steps) - 1, -1, -1):
            s = steps[i]
            gives = needs.take(s["payload"])
            if gives or s["effect"] != "read" or i in sums or len(steps) == 1:
                kept.append(s)
                needs.want(s["args"])
        left = {round(n, 2) for n in needs.numbers & numbers_in(case.get("answer") or "")} if len(steps) > 1 else set()
        from src.procedures.figures import reckoned
        more = next((i for i in range(len(steps) - 1, -1, -1) if left and i not in sums and not any(steps[i] is k for k in kept)
                     and left & reckoned(steps[i]["payload"], dt.datetime.fromtimestamp(float(case.get("at") or time.time())))), None)
        if more is None:
            break
        sums.append(more)
    if not kept and steps:
        kept = [steps[-1]]
    return kept[::-1]


def signature(steps: Iterable[Mapping[str, Any]]) -> str:
    """The sequence of tools, with the action when a tool has several."""
    return " > ".join((f"{s['app']}/" if s.get("app") else "") + s["tool"]
                      + (f":{s['args']['action']}" if isinstance(s["args"].get("action"), str) else "") for s in steps)


STOP = frozenset("""a al algo and are as at con cual cuales de del el en es esta este esto for from ha hay hoy in is it la las le lo los me mi mis my
of on or para por que quiero se si sobre su sus te tell the this to tu un una unas unos use usa usando with y you your please favor puedes can could
dame dime di haz make do ver mira mirar show give""".split())


WRONG = re.compile(r"^\W*(?:no\s*(?:[,.;:!]+(?!\s*(?:gracias|thanks|nada|ya|de momento|por ahora))|$)|no (?:es|era|son) (?:eso|as[ií]|correct|ciert|verdad|es[ea]\b|lo que)"
                   r"|eso no\b|(?:eso |esto )?est[aá] mal|mal\b(?!\s+de)|te (?:has )?equivoca|incorrect|wrong|that'?s (?:not|wrong)|not (?:right|correct))", re.I)
_FOLLOWS = re.compile(r"^\W*(?:y|e|o|and|or|pero|but|entonces|then|tambi[eé]n|also|vale|ok|okay|s[ií]|yes|no|otra vez|again|lo mismo|same)\b", re.I)
_POINTS = re.compile(r"\b(?:esto|eso|aqu[ií]|ah[ií]|aquello|est[ea]s?|es[ea]s?|this|these|those|here|above)\b(?!\s+(?:semana|mes|noche|tarde|ma[nñ]ana|a[nñ]o|d[ií]a|fin|trimestre|week|month|morning|evening|afternoon|night|year|weekend|quarter))", re.I)


def leans_on_context(request: str) -> bool:
    """Whether the request only makes sense after something else: "y en Madrid?", "resume esto", "sigue"."""
    return len(request.split()) < 2 or bool(_FOLLOWS.match(request) or _POINTS.search(request))


def borrowed(request: str, calls: Sequence[Mapping[str, Any]], before: str, unseen: bool = False) -> str:
    """A value the calls used that neither the request nor their own answers say and the conversation (or the open app) did.

    "How much is it?" answered for the item talked about just before is not a case of "how much is it?". ``unseen`` is for a stored
    turn, where what an app had open is no longer known: any such value counts.
    """
    before, known = fold(before), fold(request)
    if not before and not unseen:
        return ""
    for call in calls:
        for _pointer, value in walk(call.get("args") or {}):
            text = fold(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else ""
            if len(text) < 4 or text in known or not (unseen or text in before) or re.fullmatch(r"[a-z_]+|\d{4}-\d\d-\d\d.*", str(value)):
                continue
            return str(value)[:80]
        known += " " + fold(json.dumps(call.get("payload"), ensure_ascii=False, default=str))
    return ""


def intent_words(case: Mapping[str, Any], steps: Sequence[Mapping[str, Any]]) -> Set[str]:
    """What the request says apart from its data: its words without the ones the calls carry as values."""
    values = " ".join(fold(v) for s in steps for _p, v in walk(s["args"]) if isinstance(v, (str, int, float)) and not isinstance(v, bool))
    taken = set(re.findall(r"\w+", values))
    return {w for w in re.findall(r"\w+", fold(case["request"])) if w not in STOP and w not in taken and not w.isdigit()}
