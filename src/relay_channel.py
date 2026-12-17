"""The channel that carries the agent's words to the person in a headless run.

When a run talks to someone through a tool, plain text reaches nobody: a
prose answer ends the run in the middle of the exchange. One decision about
that channel governs both things that depend on it: the reminder that an
undelivered message must go through the tool, and the reading of a request
as "only a conversation" (which has no files to audit).

The channel is in effect only on evidence: the request directs the work
through it (it tells the agent to use the tool, or picks the tool's server
as the means), or the run has already delivered through it. A messaging tool
merely being on offer is not evidence, nor is a request that forbids it or
only talks about it. The exchange is over when a tool that ends it has
succeeded; a failed or uncertain ending leaves it open. No protocol text of
any particular service is recognised here.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

_RELAY_TOOL_RE = re.compile(
    r"(?:^|__)(?:send_message_to_(?:user|customer)|(?:send|reply|respond|say|talk)_to_(?:user|customer)"
    r"|message_(?:the_)?(?:user|customer))$"
)
_END_TOOL_RE = re.compile(r"(?:^|__)(?:end_conversation|end_chat|close_conversation)$")
_USE_RE = re.compile(
    r"\b(?:use|using|call|calling|invoke|through|via|with|usa|usar|usando|llama|llamar|mediante|con)\b", re.I)
_REFUSE_RE = re.compile(
    r"\b(?:never|not|don't|do not|without|no|avoid|nunca|sin|evita|jamás)\b", re.I)


def relay_tool(tool_names: Iterable[Any]) -> Optional[str]:
    """The messaging tool among those on offer, by its name, or None."""
    return next((str(n) for n in (tool_names or ()) if n and _RELAY_TOOL_RE.search(str(n))), None)


def _clause_before(text: str, start: int) -> str:
    """The part of the sentence that leads up to position `start`."""
    head = text[max(0, start - 160):start]
    return re.split(r"[.!?;\n]", head)[-1]


def directed(request_text: str, relay: str, schemas: Optional[list] = None) -> bool:
    """Whether the request sends the work through `relay`: it tells the agent
    to use that tool, or picks the server the tool belongs to as its means."""
    text = request_text or ""
    if not relay or not text:
        return False
    # Material the request only carries (a fenced block, a quoted sentence) is not its own instruction.
    text = re.sub(r"```.*?(?:```|$)", " ", text, flags=re.S)
    text = re.sub(r"[\"\u201c][^\"\u201c\u201d\n]*\s[^\"\u201c\u201d\n]*\s[^\"\u201c\u201d\n]*[\"\u201d]", " ", text)
    short = str(relay).split("__")[-1]
    for match in re.finditer(rf"(?<![\w-]){re.escape(short)}(?![\w-])", text):
        clause = _clause_before(text, match.start())
        if _USE_RE.search(clause) and not _REFUSE_RE.search(clause):
            return True
    if str(relay).startswith("mcp__") and schemas:
        try:
            from src import named_mcp_server
            picked = named_mcp_server.named_server_tools(text, schemas)
            return any(relay in tools for tools in picked.values())
        except Exception:  # noqa: BLE001 - unknown: not directed
            return False
    return False


def _events(ledger_events: Iterable[Any], pattern: "re.Pattern[str]", name: str = ""):
    for ev in ledger_events or ():
        if not isinstance(ev, dict):
            continue
        tool = str(ev.get("tool") or "")
        if (name and tool == name) or (not name and pattern.search(tool)):
            yield ev


def delivered(ledger_events: Iterable[Any], relay: str) -> bool:
    """The run has already got a message through `relay`."""
    return any(ev.get("ok") for ev in _events(ledger_events, _RELAY_TOOL_RE, relay))


def closed(ledger_events: Iterable[Any]) -> bool:
    """A tool that ends the exchange has succeeded."""
    return any(ev.get("ok") for ev in _events(ledger_events, _END_TOOL_RE))


def effective(tool_names: Iterable[Any], request_text: str, ledger_events: Iterable[Any],
              schemas: Optional[list] = None) -> Optional[str]:
    """The tool the agent's words must go through right now, or None."""
    relay = relay_tool(tool_names)
    if relay is None or closed(ledger_events):
        return None
    if delivered(ledger_events, relay) or directed(request_text, relay, schemas):
        return relay
    return None
