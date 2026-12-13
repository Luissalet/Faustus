"""Group chats on the Telegram bridge: each message carries its author and the memory kept per person."""
import time

from src.chat_bridges import people
from src.chat_bridges.store import BridgeStore
from tests.test_telegram_bridge import Rig, fake, until  # noqa: F401 - the fixture is used by name

GROUP = -1001


def push_group(fake, text, *, user_id, first_name, username=""):
    with fake.lock:
        fake.next_id += 1
        sender = {"id": user_id, "is_bot": False, "first_name": first_name}
        if username:
            sender["username"] = username
        msg = {"message_id": fake.next_id, "date": int(time.time()), "text": text, "from": sender,
               "chat": {"id": GROUP, "type": "supergroup", "title": "Prueba familia"}}
        fake.updates.append({"update_id": fake.next_id, "message": msg})


def test_notes_are_kept_per_person_and_chat(tmp_path):
    store = BridgeStore(str(tmp_path / "b.sqlite3"))
    store.see_person("g1", "1", "Ana", "ana_p")
    store.see_person("g1", "2", "Bea", "")
    store.see_person("g2", "1", "Ana", "ana_p")
    ana = {"user_id": "1", "name": "Ana", "username": "ana_p"}
    assert "note" in people.command(store, "g1", ana, "remember", "prefiere el té")
    bea = {"user_id": "2", "name": "Bea", "username": ""}
    assert "Ana" in people.command(store, "g1", bea, "recuerda", "@ana_p cumple en marzo")
    assert [n["text"] for n in store.notes("g1", "1")] == ["cumple en marzo", "prefiere el té"]
    assert store.notes("g2", "1") == []                     # another chat has its own memory
    about = people.command(store, "g1", bea, "sobre", "Ana")
    assert "prefiere el té" in about and "cumple en marzo" in about
    assert people.command(store, "g1", bea, "remember", "@nadie algo").startswith("I do not know")
    text = people.group_turn_text(store, "g1", "Prueba", ana, "¿qué tomo?")
    assert "message from Ana (@ana_p)" in text and "- prefiere el té" in text and "Bea" in text
    assert text.endswith("¿qué tomo?")
    nid = store.notes("g1", "1")[0]["id"]
    assert people.command(store, "g2", ana, "forget", str(nid)) == "No such note in this chat."
    assert people.command(store, "g1", ana, "forget", str(nid)) == "Forgotten."
    report = people.report({"query": "té"}, store)
    assert [(p["chat_id"], p["user_id"]) for p in report["people"]] == [("g1", "1")]


async def test_group_messages_reach_the_agent_with_author_and_memory(fake, tmp_path):  # noqa: F811
    rig = Rig(fake, tmp_path, allowed=frozenset({str(GROUP)}))
    async with rig:
        push_group(fake, "/remember me gusta el café", user_id=11, first_name="Ana", username="ana_p")
        assert await until(lambda: any("Remembered" in t for t in fake.texts(GROUP)))
        push_group(fake, "hola", user_id=12, first_name="Bea")
        assert await until(lambda: rig.backend.requests)
        push_group(fake, "¿qué bebo?", user_id=11, first_name="Ana", username="ana_p")
        assert await until(lambda: len(rig.backend.requests) >= 2)
    first, second = rig.backend.requests[0].text, rig.backend.requests[1].text
    assert "message from Bea" in first and first.endswith("hola") and "Ana (@ana_p)" in first
    assert "message from Ana (@ana_p)" in second and "- me gusta el café" in second
    assert rig.backend.requests[0].session_id == rig.backend.requests[1].session_id   # one conversation per group
    assert {p["user_id"] for p in rig.store.people(str(GROUP))} == {"11", "12"}


async def test_private_chats_keep_the_plain_text(fake, tmp_path):  # noqa: F811
    rig = Rig(fake, tmp_path)
    async with rig:
        fake.push(42, "hola")
        assert await until(lambda: rig.backend.requests)
    assert rig.backend.requests[0].text == "hola"
    assert rig.store.people("42") == []
