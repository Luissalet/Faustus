"""The start of a chat's requests stays the same from turn to turn (src/prompt_layout.py)."""
import json

import pytest

from src import prompt_layout as layout

RULES = {"## Web rules", "## Notes rules"}
BASE = ("Be careful.\n\nYou are an assistant.\n\n## Available tools\n- `python`\n- `ask_user`\n\n"
        "## Base rules\n- One.\n- Two.\n## Answer quality\n- Lead with it.\n")
CATALOG = "\n\n## More tools (catalog)\nThese tools are available this turn:\n- `{}` — it does it"
END = "\n\n## The answer\nThe answer is the result."


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(layout, "_path", lambda: str(tmp_path / "layout.json"))
    monkeypatch.setattr(layout, "TURNS_AHEAD", 0)
    layout.forget()
    yield
    layout.forget()


def tool(name):
    return {"type": "function", "function": {"name": name, "description": name, "parameters": {}}}


def prompt(*middle, catalog="alpha", end=END):
    return BASE + "".join(middle) + (CATALOG.format(catalog) if catalog else "") + end


def ask(text, history=(), said="Hola", injected=True, after=()):
    context = [
        {"role": "user", "content": "UNTRUSTED", "_agent_injected": "context"},
        {"role": "user", "content": "[Context — current date/time, refreshed each turn]\nMonday", "_agent_injected": "context"},
        {"role": "user", "content": "[Runtime requirement — reply language]", "_agent_injected": "context", "_reply_language": "es"},
    ] if injected else []
    return [{"role": "system", "content": text, "_agent_injected": "prompt"}, *history, *context,
            {"role": "user", "content": said}, *after]


def go(messages, names, **options):
    out, tools = layout.place("chat", messages, [tool(n) for n in names], rules=RULES, **options)
    return out, [t["function"]["name"] for t in tools]


def everything(messages):
    return "\n".join(str(m["content"]) for m in messages)


def test_split_keeps_every_line():
    for text in (prompt("\n\n## Web rules\n- w"), "## A\nx\n\n\n## A\ny", "", "no headings", BASE + "\n\n📧 EMAIL: x"):
        assert "\n".join(layout.split(text).values()).split() == text.split()
    assert len(layout.split("## A\nx\n\n\n## A\ny")) == 2


def test_what_changes_goes_to_the_end_and_nothing_is_lost():
    first, names = go(ask(prompt("\n\n## Notes rules\n- n")), ["python", "ask_user"])
    history = [{"role": "user", "content": "Hola"}, {"role": "assistant", "content": "Qué hay"}]
    text = prompt("\n\n## Web rules\n- w", "\n\n## Notes rules\n- n", catalog="beta")
    second, later = go(ask(text, history, "Y ahora"), ["zeta", "ask_user", "python"])
    assert second[0]["content"] == first[0]["content"]
    assert names == ["python", "ask_user"] and later == ["python", "ask_user", "zeta"]
    whole = everything(second)
    for piece in ("Be careful.", "## Base rules", "- Two.", "## Answer quality", "## Notes rules\n- n", "## The answer",
                  "## Web rules\n- w", "`beta` — it does it"):
        assert whole.count(piece) == 1
    assert "alpha" not in whole and "## Available tools" not in whole
    # After the conversation, before the date and the request.
    added = next(i for i, m in enumerate(second) if str(m["content"]).startswith(layout.HEADER))
    assert second[added]["role"] == "user" and second[added + 1]["content"].startswith("[Context — current date/time")
    assert second[-1]["content"] == "Y ahora"


def test_a_rule_that_came_with_a_tool_stays():
    first, _ = go(ask(prompt("\n\n## Web rules\n- w")), ["python"])
    second, _ = go(ask(prompt()), ["python"])
    assert second[0]["content"] == first[0]["content"]


@pytest.mark.parametrize("change", ["Be careful.", "- Two."])
def test_other_instructions_start_the_front_again(change):
    go(ask(prompt()), ["python"])
    out, _ = go(ask(prompt().replace(change, "Something else.")), ["python"])
    assert "Something else." in out[0]["content"] and change not in everything(out)


def test_a_new_mode_starts_the_front_again():
    go(ask(prompt()), ["python"])
    out, _ = go(ask("## PLAN MODE — OVERRIDES EVERYTHING ELSE BELOW\nPlan.\n\n" + prompt()), ["python"])
    assert out[0]["content"].startswith("## PLAN MODE")


def test_a_lost_tool_puts_the_front_in_order_only_at_the_start_of_a_turn():
    first, _ = go(ask(prompt("\n\n## Web rules\n- w")), ["web", "python"])
    middle, names = go(ask(prompt()), ["python"], new_turn=False)
    assert middle[0]["content"] == first[0]["content"] and names == ["python"]
    after, _ = go(ask(prompt()), ["python"])
    assert "## Web rules" not in after[0]["content"]
    assert go(ask(prompt()), ["web", "python"])[1] == ["python", "web"]


def test_what_piles_up_goes_to_the_front_when_there_is_little_behind(monkeypatch):
    monkeypatch.setattr(layout, "TURNS_AHEAD", 5)
    big = prompt("\n\n## Web rules\n- " + "w" * 400)
    long = [{"role": "user", "content": "a" * 3000}, {"role": "assistant", "content": "b"}]
    go(ask(prompt()), ["python"])
    for history, turn, front in ((long, True, False), ([], False, False), ([], True, True)):
        out, _ = go(ask(big, history), ["python"], new_turn=turn)
        assert ("## Web rules" in out[0]["content"]) is front


def test_the_folder_listing_does_not_change_the_front():
    rules = "\n\n## Workspace coding mode\n- Active workspace: `/w`.\n- At its root: a.py, b/. No need to hunt.\n- Inspect first."
    first, _ = go(ask(prompt(rules)), ["python"])
    second, _ = go(ask(prompt(rules.replace("b/", "b/, new.md"))), ["python"])
    assert first[0]["content"] == second[0]["content"] and "new.md" in everything(second)
    assert "- Active workspace: `/w`.\n- Inspect first." in second[0]["content"]


def test_a_note_added_during_the_turn_stays_where_it_was_added():
    work = [{"role": "system", "content": "Search the web first."},
            {"role": "assistant", "content": None, "tool_calls": []}, {"role": "tool", "content": "r"},
            {"role": "system", "content": "Do it now."}, {"role": "system", "content": "[Harness check] twice"}]
    out, _ = go(ask(prompt(), after=work), ["python"])
    assert [m["role"] for m in out].count("system") == 1
    assert [m["role"] for m in out[-5:]] == ["user", "assistant", "tool", "user", "user"]
    assert out[-2]["content"] == layout.NOTE + "Do it now." and out[-1]["content"] == "[Harness check] twice"
    added = next(m for m in out if str(m["content"]).startswith(layout.HEADER))
    assert "Search the web first." in added["content"]


def test_the_summary_of_the_conversation_stays_a_system_message():
    history = [{"role": "system", "content": "Summary of before"}, {"role": "user", "content": "a"},
               {"role": "assistant", "content": "b"}]
    out, _ = go(ask(prompt(), history), ["python"])
    assert out[1] == history[0]


def test_a_request_without_context_or_without_tools():
    out, _ = go(ask(prompt(), injected=False), ["python"])
    assert out[-1]["content"] == "Hola" and out[-2]["content"].startswith(layout.HEADER)
    messages = ask(prompt())
    assert layout.place("chat", messages, None) == (messages, None)
    assert layout.place(None, messages, [tool("a")])[0] is messages


def test_the_front_outlives_a_restart(tmp_path, monkeypatch):
    first, _ = go(ask(prompt("\n\n## Web rules\n- w")), ["b", "a"])
    saved = json.loads((tmp_path / "layout.json").read_text(encoding="utf-8"))
    assert list(saved["chats"]) == ["chat"]
    layout.forget()
    monkeypatch.setattr(layout, "_loaded", False)
    second, names = go(ask(prompt(catalog="gamma")), ["c", "a", "b"])
    assert second[0]["content"] == first[0]["content"] and names == ["b", "a", "c"]
