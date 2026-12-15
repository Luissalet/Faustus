"""A hint when a traceback shows a plain value where a richer type was expected.

Live, 15-12-2026 (terminal task mteb-retrieve): a library call failed with
``AttributeError: 'str' object has no attribute 'value'`` because it wanted an
enum member, not its name. The agent stopped using the public method and
called an internal one that dropped an argument the result depended on; the
output file existed but was wrong. The winning run looked up the enum and
passed its members to the public call. When a tool result ends in that kind
of error, one line says what it means and where to look.
"""
from __future__ import annotations

import re
from typing import Optional

_BUILTINS = ("str", "int", "float", "bool", "dict", "list", "tuple", "NoneType", "bytes")
_ATTR_RE = re.compile(
    r"AttributeError: '(" + "|".join(_BUILTINS) + r")' object has no attribute '([A-Za-z_]\w*)'"
)
_SCAN_TAIL = 6000


def hint(text: Optional[str]) -> Optional[str]:
    if not isinstance(text, str) or "Traceback" not in text:
        return None
    m = None
    for m in _ATTR_RE.finditer(text[-_SCAN_TAIL:]):
        pass
    if m is None:
        return None
    got, attr = m.group(1), m.group(2)
    return (
        f"\n[Harness note: a plain {got} reached code that reads `.{attr}` on it, so that parameter expects a "
        f"richer type (an enum member, a model or config object). Look up the expected type (the function's "
        f"signature or annotations, the type's members) and pass a proper value to the same public call; "
        f"switching to an internal method can silently drop arguments the result depends on.]"
    )
