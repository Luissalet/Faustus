"""Where each part of a request goes, so the model's server reuses what it already read.

A server keeps what it read of a prompt up to the first thing that changed.
The system text and the tool list sit ahead of the whole conversation, so one
new line there makes it read everything again: 30,000 tokens in a short chat,
more than 100,000 in a long one. Measured with a chat of six ordinary turns,
every one of them changed something at the front.

`place` runs on a request that is ready to go out and changes no fact in it:

- What a chat has at the front stays there, byte for byte, in the order it
  first had. Rules that come with a tool stay with the chat, like the tool.
- What is new or only valid now (the catalogue of tools without a schema, the
  board, the repositories, the strategy of the turn, what is in the workspace
  folder, rules that arrived later) goes at the end, beside the date.
- New tools go after the ones the chat already had; or, with `late` and a long
  conversation behind, beside the request (src/late_tools.py).
- A note the runtime adds during the turn stays where it was added. As a system
  message it would be moved to the start with the rest of them.

The front starts again when the person's own instructions, the mode or the
folder change, and when so much has been added at the end that it is worth it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from collections import OrderedDict
from typing import Any, Collection, Dict, Iterable, List, Optional, Sequence, Tuple

from src.hoard_link.atomic import replace_with_retry
from src import late_tools

logger = logging.getLogger(__name__)

#: Chats whose front is remembered.
MAX_CHATS = 256
#: What is at the end is read again on every turn, and moving it to the front
#: means reading once what comes after it. It is moved when that costs less
#: than leaving it there for this many turns more.
TURNS_AHEAD = 5

HEADER = "[Runtime instructions — they complete the rules at the start and apply to this turn]"
NOTE = "[Harness check — automatic message from the runtime, not from the user] "

#: Sections that say how things are now, not how to work.
_LIVE = (
    "## More tools (catalog)", "## Strategy for this turn", "## Project board (",
    "## Repositories in this project", "## ACTIVE PLAN (approved",
)
_LIVE_LINE = re.compile(r"^- (?:At its root: .*|The workspace folder is empty\.)\n", re.M)
_WORKSPACE = "## Workspace coding mode"
_NAMES = "## Available tools"
_NAMES_BODY = re.compile(r"(?:- `[^`\n]+`\s*|none\s*)*\Z")
_SPLIT = re.compile(r"(?<!\n)(?=\n+(?:## |📧 |Hard identity rule:))")

#: Rules that come and go with the tools of a turn, besides the ones the
#: caller names. Staying is harmless: they speak of tools, and the tools stay.
_WITH_TOOLS = (
    "## Execution environment", "## Reliability guidance", "## The answer", "## Link conventions",
    "## Faustus Terminus local-machine mode", "📧 ", "Hard identity rule:",
)

_lock = threading.RLock()
_fronts: "OrderedDict[str, Front]" = OrderedDict()
_loaded = False


class Front:
    """What one chat has at the start of its requests."""

    __slots__ = ("sections", "tools", "late")

    def __init__(self, sections: "OrderedDict[str, str]", tools: List[str]):
        self.sections, self.tools = sections, tools
        #: Tools described at the end of the request in the turn under way.
        self.late: List[str] = []


def _first_line(text: str) -> str:
    return text.lstrip("\n").split("\n", 1)[0].strip()


def split(text: str) -> "OrderedDict[str, str]":
    """The sections of a system text by heading, in order."""
    out: "OrderedDict[str, str]" = OrderedDict()
    for piece in _SPLIT.split(text):
        piece = piece.strip("\n")
        if not piece:
            continue
        head = _first_line(piece)
        key = head if head.startswith(("## ", "📧 ", "Hard identity rule:")) else ""
        n = 1
        while key in out:
            n += 1
            key = f"{key.split(chr(0))[0]}\0{n}"
        out[key] = piece
    return out


def _tool_name(schema: Any) -> str:
    return late_tools.name_of(schema) or str((schema.get("name") if isinstance(schema, dict) else "") or "")


def _as_native(text: str, late: bool) -> str:
    """The catalogue for a model that calls functions: a fenced block is not a call there."""
    from src.tool_serve import CATALOG_INTRO, NATIVE_CATALOG_INTRO, LATE_CATALOG_INTRO
    return text.replace(CATALOG_INTRO, LATE_CATALOG_INTRO if late else NATIVE_CATALOG_INTRO, 1)


def _request(messages: Sequence[Dict]) -> Optional[int]:
    """The last message the person wrote."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") == "user" and not message.get("_agent_injected") and not message.get("_harness_note"):
            return index
    return None


def _notes_in_place(messages: Sequence[Dict], at: int, request: int) -> Tuple[List[Dict], List[str]]:
    """The messages without system notes after the prompt, and the notes that go with the request.

    Those of the conversation before this turn (its summary, the instructions
    of an assistant) are the same every time and stay as they are."""
    start = request
    while start - 1 > at and (messages[start - 1].get("_agent_injected") or messages[start - 1].get("_harness_note")
                              or messages[start - 1].get("role") == "system"):
        start -= 1
    out, beside, working = [], [], False
    for index, message in enumerate(messages):
        if index > request and message.get("role") in ("assistant", "tool"):
            working = True
        if (index < start or message.get("role") != "system" or message.get("_agent_injected")
                or not isinstance(message.get("content"), str)):
            out.append(message)
        elif working:
            text = message["content"]
            out.append({**message, "role": "user", "_harness_note": True,
                        "content": text if text.startswith("[") else NOTE + text})
        else:
            beside.append(message["content"].strip("\n"))
    return out, beside


def _anchor(messages: Sequence[Dict]) -> Optional[int]:
    """Where the changing part goes: before the date, or before the request itself."""
    request = _request(messages)
    if request is None:
        return None
    index = request
    while index > 0 and messages[index - 1].get("_agent_injected") == "context":
        index -= 1
        content = messages[index].get("content")
        if isinstance(content, str) and content.startswith("[Context — current date/time"):
            return index
    return next((i for i in range(index, request) if messages[i].get("_reply_language")), request)


def place(session_id: Optional[str], messages: List[Dict], tools: Optional[List[Dict]], *,
          rules: Iterable[str] = (), first: Iterable[str] = (), new_turn: bool = True,
          late: str = "", told: Collection[str] = (), near: Collection[str] = (),
          ) -> Tuple[List[Dict], Optional[List[Dict]]]:
    """The same request with its parts in the order that keeps the front of the chat.

    ``rules``: headings of the rules that depend on the tools of a turn.
    ``first``: tools every chat has, which go first in a new one. ``new_turn``:
    the first call of a turn; only there does a chat start its front again
    because of what piled up. ``late``: how a tool that arrives later reaches
    the model (`late_tools.way`), empty to put it in the list; ``told``: tools
    this turn has already looked up; ``near``: tools that are only for this
    turn and never go in the list."""
    if not session_id or not tools:
        return messages, tools
    at = next((i for i, m in enumerate(messages) if m.get("_agent_injected") in ("prompt", "merged_prompt")), None)
    request = _request(messages)
    if at is None or request is None or request <= at or not isinstance(messages[at].get("content"), str):
        return messages, tools
    messages, beside = _notes_in_place(messages, at, request)
    where = _anchor(messages)
    said = sum(len(str(m.get("content") or "")) for m in messages[at + 1:request] if not m.get("_agent_injected"))
    named = frozenset(rules)

    def with_tools(key: str) -> bool:
        head = key.split("\0")[0]
        return head in named or head.startswith(_WITH_TOOLS)

    now: "OrderedDict[str, str]" = OrderedDict()
    live: List[str] = []
    for key, text in split(messages[at]["content"]).items():
        if key.startswith(_NAMES) and _NAMES_BODY.match(text[len(_NAMES):].strip()):
            continue  # the names of `tools`, again
        if key.startswith(_LIVE):
            live.append(_as_native(text, late == late_tools.BY_TEXT))
            continue
        if key.startswith(_WORKSPACE):
            lines = _LIVE_LINE.findall(text)
            if lines:
                live.append("## The workspace folder now\n" + "".join(lines).rstrip("\n"))
                text = _LIVE_LINE.sub("", text)
        now[key] = text

    if late == late_tools.BY_TEXT and all(_tool_name(t) != late_tools.NAME for t in tools):
        tools = [*tools, late_tools.SCHEMA]
    by_name = {_tool_name(t): t for t in tools}
    names = list(by_name)
    with _lock:
        _load()
        front = _fronts.get(session_id)
        changed = False
        gone = [n for n in front.tools if n not in names] if front is not None else []
        if front is not None:
            same = (all(now.get(key) == text or with_tools(key) for key, text in front.sections.items())
                    and all(key in front.sections or with_tools(key) for key in now))
            added = [key for key, text in now.items() if front.sections.get(key) != text]
            if new_turn and gone:
                # Without one of its tools everything after the system text is
                # read again anyway: a good moment to put the rest in order.
                front.tools, changed = [n for n in front.tools if n in names], True
                same = same and not added and all(key in now for key in front.sections)
            if new_turn and same and added:
                weight = sum(len(now[key]) for key in added)
                same = weight * TURNS_AHEAD <= said + len(json.dumps(tools, ensure_ascii=False, default=str))
            if not same:
                logger.info("[prompt-layout] the front of the chat starts again (%s)",
                            [k.split("\0")[0][:40] for k, t in front.sections.items()
                             if now.get(k) != t and not with_tools(k)][:4] or added[:4])
                front = None
        if front is None:
            fixed = [key for key in now if not with_tools(key)]
            ordered = OrderedDict((key, now[key]) for key in fixed + [key for key in now if key not in fixed])
            always = frozenset(first)
            front = Front(ordered, sorted((n for n in names if not late or n not in near), key=lambda n: n not in always))
            changed = True
        arrived = [n for n in names if n not in front.tools]
        if late == late_tools.HERE or (late and late_tools.NAME in front.tools):
            if new_turn:
                front.late = arrived
                asked = [n for n in arrived if n not in near]
                if len(late_tools.describe(by_name[n] for n in asked)) * TURNS_AHEAD > said:
                    front.late = [n for n in arrived if n in near]
            arrived = [n for n in arrived if n not in front.late and (new_turn or n not in told)]
        else:
            front.late = []
        if arrived:
            front.tools.extend(arrived)
            changed = True
        described = [by_name[n] for n in front.late if n in by_name]
        known = {name: i for i, name in enumerate(front.tools)}
        _fronts[session_id] = front
        _fronts.move_to_end(session_id)
        while len(_fronts) > MAX_CHATS:
            _fronts.popitem(last=False)
        head = "\n\n".join(front.sections.values())
        late_text = [text for key, text in now.items() if front.sections.get(key) != text]
        if changed:
            _save_soon()

    out = list(messages)
    out[at] = {**messages[at], "content": head}
    if late == late_tools.HERE:
        waiting = {n: by_name[n] for n in names if n in told and n not in known and n not in front.late}
        if waiting:
            out, found = late_tools.declare_found(out, waiting)
            # Its answer is no longer in the turn as it was: declare it anyway.
            described += [schema for n, schema in waiting.items() if n not in found]
        text = "\n\n".join([HEADER, *late_text, *live, *beside])
        if described or text != HEADER:
            out.insert(where, late_tools.declaration(text, described))
    else:
        if described:
            late_text.append(late_tools.describe(described))
        tail = "\n\n".join(late_text + live + beside)
        if tail:
            out.insert(where, {"role": "user", "content": f"{HEADER}\n{tail}", "_agent_injected": "context"})
        if late:
            out = late_tools.wrap(out, known)
    return out, sorted((t for n, t in by_name.items() if n in known), key=lambda t: known[_tool_name(t)])


# ── Kept across restarts: the server may still have the chat read ─────────

def _path() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "prompt_layout.json")


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(_path(), encoding="utf-8") as f:
            raw = json.load(f)
        texts = raw["texts"]
        for sid, row in raw["chats"].items():
            _fronts.setdefault(sid, Front(OrderedDict((key, texts[digest]) for key, digest in row["sections"]),
                                          [str(n) for n in row["tools"]]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return


def _snapshot() -> Dict[str, Any]:
    texts: Dict[str, str] = {}
    digests: Dict[str, str] = {}
    chats = {}
    for sid, front in _fronts.items():
        rows = []
        for key, text in front.sections.items():
            digest = digests.get(text)
            if digest is None:
                digest = digests[text] = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]
                texts[digest] = text
            rows.append([key, digest])
        chats[sid] = {"sections": rows, "tools": list(front.tools)}
    return {"texts": texts, "chats": chats}


def _save() -> None:
    with _lock:
        data = _snapshot()
    path = _path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        replace_with_retry(path + ".tmp", path)
    except OSError:
        logger.debug("prompt layout not saved", exc_info=True)


def _save_soon() -> None:
    try:
        from core import later
        later.soon("prompt-layout", _save)
    except Exception:  # noqa: BLE001 - what is lost is one reading of a prompt
        logger.debug("prompt layout not saved", exc_info=True)


def forget(session_id: Optional[str] = None) -> None:
    """Drop what is remembered of one chat, or of all of them."""
    global _loaded
    with _lock:
        if session_id is None:
            _fronts.clear()
            _loaded = True
        else:
            _fronts.pop(session_id, None)
