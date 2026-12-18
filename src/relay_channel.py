"""The channel that carries the agent's words to the person in a headless run.

When a run talks to someone through a tool, plain text reaches nobody: a
prose answer ends the run in the middle of the exchange. One decision about
that channel governs both things that depend on it: the reminder that an
undelivered message must go through the tool, and the reading of a request
as "only a conversation" (which has no files to audit).

Two questions are kept apart. Which channel was chosen is settled on
evidence only: the run already delivered through it, or the request tells
the agent to use it. A messaging tool merely being on offer is not evidence,
nor is a request that forbids it, discards it for another means, explains it
or quotes it. With several candidates and nothing that singles one out, no
recipient is deduced, and the answer does not depend on the order of the
catalogue. Whether to speak now is not decided here: choosing a channel
authorises no message and settles no condition the request puts first.

The exchange on a channel is over when a tool that ends it has succeeded
after the last delivery through it; a failed ending, or the ending of
another channel, leaves it open. No protocol text of any particular service
is recognised here.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Optional

_RELAY_TOOL_RE = re.compile(
    r"(?:^|__)(?:send_message_to_(?:user|customer)|(?:send|reply|respond|say|talk)_to_(?:user|customer)"
    r"|message_(?:the_)?(?:user|customer))$"
)
_END_TOOL_RE = re.compile(r"(?:^|__)(?:end_conversation|end_chat|close_conversation)$")
_USE_RE = re.compile(
    r"\b(?:use|using|call|calling|invoke|through|via|with|usa|usar|usando|llama|llamar|mediante|con)\b", re.I)
_REFUSE_RE = re.compile(
    r"\b(?:never|not|don't|dont|do not|without|no|avoid|nunca|sin|evita|evitar|jamás|ni)\b", re.I)
#: Between the verb and the tool: the tool is what is being set aside.
_DISCARD_RE = re.compile(r"\b(?:instead of|rather than|in place of|over|en lugar de|en vez de|antes que)\b", re.I)
#: Before the verb: the request talks about using it, it does not ask for it.
_ABOUT_RE = re.compile(r"\b(?:how to|how you would|whether to|cómo|como)\s*$", re.I)
_CLAUSE_END = re.compile(r"[.!?;\n,]|\s(?:but|pero|sino)\s", re.I)
#: Words that may stand between the verb and the tool it names.
_FILLER = frozenset("the a an tool function mcp its your this that only just to el la las los herramienta "
                    "función funcion de del solo".split())


def relay_tools(tool_names: Iterable[Any]) -> List[str]:
    """The messaging tools among those on offer, by name, in a fixed order."""
    return sorted({str(n) for n in (tool_names or ()) if n and _RELAY_TOOL_RE.search(str(n))})


def relay_tool(tool_names: Iterable[Any]) -> Optional[str]:
    """The only messaging tool on offer, or None when there is none or several."""
    found = relay_tools(tool_names)
    return found[0] if len(found) == 1 else None


def _own_words(text: str) -> str:
    """The request without material it only carries: fenced blocks and quoted
    passages of more than one word."""
    text = re.sub(r"```.*?(?:```|$)", " ", text or "", flags=re.S)

    def carried(match: "re.Match[str]") -> str:
        return " " if re.search(r"\s", match.group(1).strip()) else match.group(0)
    for pair in (r'"([^"\n]*)"', r"\u201c([^\u201c\u201d\n]*)\u201d", r"\u00ab([^\u00ab\u00bb\n]*)\u00bb"):
        text = re.sub(pair, carried, text)
    return text


def _heads(text: str, name: str):
    """For each mention of `name`: the clause up to it, and whether the
    sentence it stands in is a question."""
    for match in re.finditer(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text):
        left = 0
        for sep in _CLAUSE_END.finditer(text, 0, match.start()):
            left = sep.end()
        begun = 0
        for sep in re.finditer(r"[.!?\n]", text[:match.start()]):
            begun = sep.end()
        stop = re.search(r"[.!?\n]", text[match.end():])
        opens = re.match(r"[\s\u00bf]*(\w+)", text[begun:])
        asked = bool(stop and stop.group(0) == "?" and not (opens and _USE_RE.fullmatch(opens.group(1))))
        yield text[left:match.start()], asked


def _set_aside(text: str, name: str) -> bool:
    """The request refuses `name` or discards it for another means."""
    return any(_REFUSE_RE.search(head) or _DISCARD_RE.search(head) for head, _ in _heads(text, name))


def _told_to_use(text: str, name: str) -> bool:
    """An instruction whose verb has `name` as its object. What comes after
    the tool is the content of the message, not part of the instruction."""
    for head, asked in _heads(text, name):
        if asked or _REFUSE_RE.search(head) or _DISCARD_RE.search(head):
            continue
        verbs = list(_USE_RE.finditer(head))
        if not verbs or _ABOUT_RE.search(head[:verbs[-1].start()]):
            continue
        between = re.findall(r"[^\W_]+", head[verbs[-1].end():].lower())
        if any(word not in _FILLER for word in between):
            continue  # the verb's object is something else
        return True
    return False


def _server_picked(text: str, relay: str, schemas: Optional[list]) -> bool:
    if not (str(relay).startswith("mcp__") and schemas):
        return False
    try:
        from src import named_mcp_server
        picked = named_mcp_server.named_server_tools(text, schemas)
        return any(relay in tools for tools in picked.values())
    except Exception:  # noqa: BLE001 - unknown: not picked
        return False


def directed(request_text: str, relay: str, schemas: Optional[list] = None) -> bool:
    """Whether the request sends the work through `relay`: it tells the agent
    to use that tool, or picks the server the tool belongs to as its means."""
    text = _own_words(request_text)
    if not relay or not text.strip():
        return False
    names = {str(relay), str(relay).split("__")[-1]}
    return any(_told_to_use(text, name) for name in names) or _server_picked(text, relay, schemas)


def _ok_events(ledger_events: Iterable[Any]):
    for index, ev in enumerate(ledger_events or ()):
        if isinstance(ev, dict) and ev.get("ok"):
            yield index, str(ev.get("tool") or "")


def _identity(tool: str) -> str:
    return tool.rsplit("__", 1)[0] if "__" in tool else ""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous conversation state")
    return fields


def _unavailable(data: Any) -> bool:
    """Only an explicit statement about the current conversation. No prose,
    general process status, identifiers we cannot match or reasons for stopping.
    A conflicting or unrecognised field leaves the reminder in place.
    """
    if not isinstance(data, dict):
        return False
    if data.keys() == {"result"}:
        # A scalar returned by a typed tool may itself be a JSON document.
        data = data["result"]
        if isinstance(data, str) and len(data) <= 4096:
            try:
                data = json.loads(data, object_pairs_hook=_unique_fields)
            except (ValueError, RecursionError):
                return False
    if not isinstance(data, dict) or not data:
        return False
    if data.keys() == {"conversation"}:
        data = data["conversation"]
        if not isinstance(data, dict) or not data:
            return False
    else:
        if not all(isinstance(k, str) and k.startswith("conversation_") for k in data):
            return False
        data = {k[len("conversation_"):]: v for k, v in data.items()}
    for key, value in data.items():
        if key in ("status", "state"):
            if not isinstance(value, str) or value.casefold() not in ("closed", "ended", "terminated"):
                return False
        elif key in ("active", "accepting_messages"):
            if value is not False:
                return False
        else:
            return False
    return True


def _latest(events, server):
    return next((e for e in reversed(events) if isinstance(e, dict)
                 and str(e.get("tool") or "").startswith(server + "__")), None)


def observe(event, arguments, result, events, notes):
    """Keep only a turn-local hint. The next result from this connection
    supersedes it, including an error. Neither flag is approval evidence."""
    tool = event["tool"]
    if not event["ok"] or not tool.startswith("mcp__") or not isinstance(result, dict):
        return
    if _RELAY_TOOL_RE.search(tool):
        previous = _latest(events, _identity(tool))
        if previous and previous.get("paused_reminder") == tool and "relay_resumed" not in notes:
            notes.append("relay_resumed")
    elif arguments == {} and _unavailable(result.get("structured_content")):
        event["conversation_unavailable"] = True


def _single_exchange(schemas, server, relay, observation):
    """With no output schema, require one fixed recipient and only one
    possible parameterless observation on that connection."""
    channels, queries = [], []
    for schema in schemas:
        fn = schema.get("function") if isinstance(schema, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
            return False
        name = fn["name"]
        if not name.startswith(server + "__"):
            continue
        if _identity(name) != server:
            return False
        if _END_TOOL_RE.search(name):
            continue
        params = fn.get("parameters")
        if not isinstance(params, dict) or params.get("type") != "object":
            return False
        props = params.get("properties")
        if not isinstance(props, dict) or params.get("additionalProperties", False) is not False:
            return False
        if not params.keys() <= {"type", "properties", "required", "additionalProperties", "title", "description"}:
            return False
        if _RELAY_TOOL_RE.search(name):
            if len(props) != 1 or next(iter(props)) not in ("message", "text", "content"):
                return False
            channels.append(name)
        elif not params.get("required"):
            if props:
                return False
            queries.append(name)
    return channels == [relay] and queries == [observation]


def pause_reminder(relay, events, notes, get_schemas) -> bool:
    """Only skip the automatic reminder. No delivery, closure or permission
    follows from a server reporting that the conversation is unavailable."""
    server = _identity(relay)
    if not server.startswith("mcp__") or not server[5:] or server.count("__") != 1:
        return False
    last = _latest(events, server)
    if not last or not last.get("conversation_unavailable") or not last.get("ok"):
        return False
    if not _single_exchange(get_schemas() or (), server, relay, last["tool"]):
        return False
    last["paused_reminder"] = relay
    if "relay_pending" not in notes:
        notes.append("relay_pending")
    return True


def delivered(ledger_events: Iterable[Any], relay: str) -> bool:
    """The run has already got a message through `relay`."""
    return any(tool == relay for _, tool in _ok_events(ledger_events))


def chosen(tool_names: Iterable[Any], request_text: str, ledger_events: Iterable[Any] = None,
           schemas: Optional[list] = None) -> Optional[str]:
    """The channel to the person, or None when the evidence singles none out."""
    candidates = relay_tools(tool_names)
    if not candidates:
        return None
    last = None
    for _, tool in _ok_events(ledger_events):
        if tool in candidates:
            last = tool
    if last:
        return last
    text = _own_words(request_text)
    picked = [c for c in candidates if directed(request_text, c, schemas) and not _set_aside(text, c)]
    if len(picked) > 1:  # one name on several servers: an instruction must single one out, a mention does not
        exact = [c for c in picked if _told_to_use(text, c)]
        picked = exact if len(exact) == 1 else [c for c in picked if _server_picked(text, c, schemas)]
    return picked[0] if len(picked) == 1 else None


#: How many times running the run is told that a message was not delivered
#: while nothing it does in between succeeds.
INSIST_LIMIT = 3


def insist(streak: int, done_now: int, done_at_last: int, limit: int = INSIST_LIMIT) -> tuple:
    """(say it again?, streak after this decision) for the reminder that a
    message did not reach the person. `done_now` and `done_at_last` count the
    calls of the run that succeeded, now and at the previous reminder: if the
    count moved, the run is working and the streak starts over. `limit`
    reminders in a row with nothing succeeding in between show that repeating
    it changes nothing -- the channel is not taking the message, or the run is
    not sending it. That limits the insisting; it does not say the exchange
    is over, which only a confirmed ending does (`closed`)."""
    if done_now > done_at_last:
        streak = 0
    if streak >= max(1, int(limit)):
        return False, streak
    return True, streak + 1


def closed(ledger_events: Iterable[Any], relay: str = "") -> bool:
    """A tool that ends the exchange on `relay` succeeded after the last
    delivery through it. An ending on another connection is another exchange."""
    mine = _identity(relay)
    ended = spoke = -1
    for index, tool in _ok_events(ledger_events):
        if relay and tool == relay:
            spoke = index
        elif _END_TOOL_RE.search(tool) and (not relay or not mine or not _identity(tool) or _identity(tool) == mine):
            ended = index
    return ended > spoke


def effective(tool_names: Iterable[Any], request_text: str, ledger_events: Iterable[Any],
              schemas: Optional[list] = None) -> Optional[str]:
    """The channel the agent's words must go through while the exchange is open, or None."""
    relay = chosen(tool_names, request_text, ledger_events, schemas)
    if relay is None or closed(ledger_events, relay):
        return None
    return relay
