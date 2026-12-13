"""src/chat_bridges/people.py — who is speaking in a group chat, and what is remembered about them.

In a private chat the bridge's turn text is the message itself. In a group
(`group` / `supergroup`) several people write to the same Faustus
conversation, so each message reaches the agent with its author and the
memory the group keeps about that author (`/remember`), plus the names of the
others who have written there. The memory lives per chat and per person in
the bridge's store (src/chat_bridges/store.py); the chat's own conversation
memory is untouched.

Commands (group or private):

* ``/remember <text>`` (``/recuerda``) — remember something about yourself;
  ``/remember @user <text>`` about someone else in the group.
* ``/about [@user|name]`` (``/sobre``) — what is remembered about that person
  (yourself without an argument).
* ``/forget <note id>`` (``/olvida``) — drop one note of this chat.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

GROUP_TYPES = frozenset({"group", "supergroup"})
NOTES_PER_TURN = 8
OTHERS_PER_TURN = 12


def author_of(sender: Dict[str, Any]) -> Dict[str, str]:
    name = " ".join(p for p in (str(sender.get("first_name") or ""), str(sender.get("last_name") or "")) if p).strip()
    username = str(sender.get("username") or "")
    return {"user_id": str(sender.get("id") or ""), "name": name or username or str(sender.get("id") or "?"),
            "username": username}


def label(person: Dict[str, Any]) -> str:
    name = str(person.get("name") or "").strip() or str(person.get("user_id") or "?")
    user = str(person.get("username") or "").strip()
    return f"{name} (@{user})" if user and user.lower() != name.lower() else name


def group_turn_text(store: Any, chat_id: str, title: str, author: Dict[str, str], text: str) -> str:
    """The message as the agent reads it in a group: author, their notes and who else is here."""
    who = label(author)
    lines = [f"[Telegram group «{title}» · message from {who}, user id {author['user_id']}]"]
    notes = store.notes(chat_id, author["user_id"], limit=NOTES_PER_TURN) if author.get("user_id") else []
    if notes:
        lines.append(f"What this group asked to remember about {author['name']}:")
        lines += [f"- {n['text']}" for n in reversed(notes)]
    others = [p for p in store.people(chat_id) if str(p["user_id"]) != author.get("user_id")][:OTHERS_PER_TURN]
    if others:
        lines.append("Others who write in this group: " + ", ".join(label(p) for p in others) + ".")
    lines.append("Answer the person who wrote; address them by name when several people are talking.")
    return "\n".join(lines) + "\n\n" + text


def report(arguments: Dict[str, Any], store: Any = None) -> Dict[str, Any]:
    """People per group chat with their notes: `telegram_people` (MCP) and
    `GET /api/chat-bridges/telegram/people`. ``person`` is a name, @username or
    user id; ``query`` keeps only people whose notes contain those words."""
    if store is None:
        from src.chat_bridges.store import BridgeStore
        store = BridgeStore()
    chat_id = str(arguments.get("chat_id") or "").strip() or None
    person = str(arguments.get("person") or "").strip()
    query = str(arguments.get("query") or "").strip()
    limit = max(1, min(int(arguments.get("limit") or 50), 200))
    if person.isdigit():
        people = [p for p in store.people(chat_id) if str(p["user_id"]) == person]
    else:
        people = store.people(chat_id, person.lstrip("@"))
    out = []
    for p in people[:limit]:
        notes = store.search_notes(query, chat_id=p["chat_id"], user_id=p["user_id"], limit=limit)
        if query and not notes:
            continue
        out.append({**p, "notes": [{"id": n["id"], "text": n["text"], "ts": n["ts"]} for n in notes]})
    return {"ok": True, "people": out, "count": len(out)}


def _split_target(store: Any, chat_id: str, arg: str) -> tuple[Optional[Dict[str, Any]], str]:
    head, _, rest = arg.strip().partition(" ")
    if head.startswith("@") or head.isdigit():
        return store.find_person(chat_id, head), rest.strip()
    return None, arg.strip()


def command(store: Any, chat_id: str, author: Dict[str, str], name: str, arg: str) -> Optional[str]:
    """Run a people command; the reply text, or None when `name` is not one of them."""
    if name in ("remember", "recuerda"):
        target, text = _split_target(store, chat_id, arg)
        if arg.strip().startswith("@") and target is None:
            return "I do not know that person in this chat yet: they have to write here first."
        if not text:
            return "Write what to remember: /remember <text> or /remember @user <text>."
        who = target or {"user_id": author["user_id"], "name": author["name"], "username": author["username"]}
        if target is None:
            store.see_person(chat_id, author["user_id"], author["name"], author["username"])
        nid = store.add_note(chat_id, str(who["user_id"]), text, by_user_id=author["user_id"])
        return f"Remembered about {label(who)} (note {nid})."
    if name in ("about", "sobre"):
        ref = arg.strip()
        who = store.find_person(chat_id, ref) if ref else {"user_id": author["user_id"], "name": author["name"],
                                                             "username": author["username"]}
        if who is None:
            matches = store.people(chat_id, ref)
            if len(matches) > 1:
                return "Several people match: " + ", ".join(label(p) for p in matches[:10]) + "."
            return "Nobody by that name has written in this chat."
        notes = store.notes(chat_id, str(who["user_id"]), limit=20)
        if not notes:
            return f"Nothing remembered about {label(who)} yet."
        return f"About {label(who)}:\n" + "\n".join(f"{n['id']}. {n['text']}" for n in reversed(notes))
    if name in ("forget", "olvida"):
        try:
            nid = int(arg.strip())
        except ValueError:
            return "Write the note number: /forget <id> (see /about)."
        return "Forgotten." if store.forget_note(nid, chat_id) else "No such note in this chat."
    return None
