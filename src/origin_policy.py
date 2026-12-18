"""Whether a request may read the published source of the project it works on.

This is a permission of its own. It is not the web search switch seen from
another side: a request that never asked for a search has not refused
anything, and a question that sounds like news has nothing to do with a
project's repository. What withdraws it:

* the person switched network lookups off for the request (an explicit
  "off"; a switch left untouched, which arrives as nothing or as an empty
  value, is not one);
* the tool is switched off for the request, or in the settings' list of
  tools that are off;
* the setting `project_origin_enabled` is anything other than on (it is on
  when the settings do not mention it, and is listed with the other
  outward lookups in the data boundary report);
* there is no project folder.

Nothing a workspace contains grants it. A manifest, an address a model
picked or a line of someone else's text can say where a repository is;
none of them says that it may be contacted. The answer is asked again each
time something is about to be read, so a switch turned off between two
requests of the same session takes effect at once, whatever was offered
before. And when the answer cannot be read at all, it is no: the lookup is
left out and the work in the folder goes on without it.
"""
from __future__ import annotations

import os
from typing import Any, Iterable, Tuple

#: The tool this permission governs.
TOOL = "project_origin"
_ABSENT = object()


def enabled() -> bool:
    """The setting, read fresh. Absent from readable settings: on. Present:
    on only when it says so plainly. Unreadable: off."""
    try:
        from src.settings import get_setting
        from src.tool_policy import tool_toggle_enabled
        value = get_setting("project_origin_enabled", _ABSENT)
    except Exception:  # noqa: BLE001 - a permission that cannot be read is not given
        return False
    if value is _ABSENT:
        return True
    return tool_toggle_enabled(value)


def _switched_off_in_settings() -> bool:
    try:
        from src.settings import get_setting
        listed = get_setting("disabled_tools", [])
    except Exception:  # noqa: BLE001
        return True
    if listed is None:
        return False
    if not isinstance(listed, (list, tuple, set, frozenset)):
        return True         # not a list of tools: what it switches off cannot be told
    return TOOL in {str(name) for name in listed}


def refused_with_the_network(allow_web_search: Any) -> bool:
    """The person's explicit "off" for network lookups in this request. A switch
    left untouched arrives as nothing at all or as an empty value: neither is a refusal."""
    if allow_web_search is None or (isinstance(allow_web_search, str) and not allow_web_search.strip()):
        return False
    from src.tool_policy import is_web_search_explicitly_denied
    return is_web_search_explicitly_denied(allow_web_search)


def allowed(workspace: Any, disabled_tools: Iterable[str] = ()) -> Tuple[bool, str]:
    """(may it read, why): the reason is recorded with every attempt."""
    try:
        off_here = TOOL in {str(name) for name in (disabled_tools or ())}
    except TypeError:
        off_here = True
    if off_here:
        return False, "reading the project's published source is switched off for this request"
    if _switched_off_in_settings() or not enabled():
        return False, "reading a project's published source is switched off in the settings"
    if not workspace or not os.path.isdir(str(workspace)):
        return False, "this request has no project folder"
    return True, "the setting is on and nothing in this request switches it off"
