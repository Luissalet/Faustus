"""An errand across apps carries how to do one; a change in one app does not."""
import pytest

from src import family_work

LEDGER, KAFKA, HUB = "mcp__l1__add_entry", "mcp__k1__docs_list", "mcp__h1__hub_things"


@pytest.mark.parametrize("tools, apps", [
    ({HUB, LEDGER, KAFKA, "ask_user"}, {"l1", "k1"}), ({HUB, KAFKA, "mcp__k1__doc_get"}, {"k1"}),
    ({LEDGER, KAFKA}, set()),                                   # not a turn about the apps: retrieval alone brought them
    ({HUB, "mcp__h1__hub_convert", "mcp__builtin_browser__browser_click", "mcp__x1__unknown_tool"}, set()), (None, set())])
def test_the_apps_of_a_turn_are_those_that_brought_their_first_tools(tools, apps):
    assert family_work.apps_in_turn(tools) == apps


def test_the_errand_skill_comes_once_with_room_of_its_own_and_only_across_apps():
    mine = [{"name": "my-own", "description": "x"}]
    skills, extra = family_work.with_errand_skill({HUB, LEDGER, KAFKA}, mine)
    assert [s["name"] for s in skills] == ["my-own", family_work.SKILL] and 300 < extra < 1300
    assert family_work.with_errand_skill({HUB, KAFKA}, mine) == (mine, 0)
    assert family_work.with_errand_skill({HUB, LEDGER, KAFKA}, skills)[1] == 0


def test_the_skill_names_tools_that_exist_and_reaches_the_model_whole():
    from src import skill_library
    from src.app_topics import FIRST
    entry = skill_library.bundled(family_work.SKILL)
    assert len(entry["procedure"]) == 6 and entry["pitfalls"]
    known = {name for names in FIRST.values() for name in names} | {"hub_things"}
    import re
    assert set(re.findall(r"`((?:hub|add|get|search)_[a-z_]+)`", " ".join(entry["procedure"]))) <= known
