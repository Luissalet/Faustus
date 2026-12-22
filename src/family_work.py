"""An errand that crosses several of the person's apps brings the procedure for such errands with it.

One change in one app needs only the short rules that travel with `hub_things` (`_DOMAIN_RULES["family"]`). When the first tools of two
or more apps are in the turn (`ToolIndex.app_kit`), a figure or a date will go from one to another, two things will share a name or one
app will be closed: the bundled skill `errands-across-apps` says how to think that through, with worked examples. It comes from
`skills/library`, has its own room in the skill budget and is never added twice.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set, Tuple

SKILL = "errands-across-apps"


def apps_in_turn(tool_names: Iterable[str] | None) -> Set[str]:
    """The connectors of the apps this turn is about: those that brought first tools, not the Hub nor the browser."""
    from src.app_topics import FIRST, SHARED
    first = {name for app, names in FIRST.items() if app not in SHARED for name in names}
    found: Set[str] = set()
    hub: Set[str] = set()
    for name in tool_names or ():
        parts = str(name).split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            continue
        if parts[2] == "hub_things":
            hub.add(parts[1])
        elif parts[2] in first:
            found.add(parts[1])
    return found - hub if hub else set()


def with_errand_skill(tool_names: Iterable[str] | None, selected: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """`selected` plus the errand skill when the turn crosses apps, and the extra level-1 room it needs."""
    chosen = [dict(skill) for skill in selected]
    if len(apps_in_turn(tool_names)) < 2 or any(str(skill.get("name") or "") == SKILL for skill in chosen):
        return chosen, 0
    from src import skill_library
    from src.skills_runtime.disclosure import render_level1
    entry = skill_library.bundled(SKILL)
    if entry is None:
        return chosen, 0
    return [*chosen, entry], render_level1([entry], budget_tokens=10 ** 6).tokens
