"""A reply is one column as wide as the screen gives it. Without the bound the column took the width of the longest line of code,
and on a phone the prose beside that block ran off the right edge (seen at 390 px: a paragraph 1,991 px wide)."""
from pathlib import Path
import re

CSS = Path(__file__).resolve().parent.parent / "studio" / "src" / "screens" / "studio.css"


def test_the_column_of_a_reply_does_not_grow_with_its_code():
    rule = re.search(r"^\.fs-rich \{(.*?)^\}", CSS.read_text(encoding="utf-8"), re.S | re.M).group(1)
    assert "display: grid" in rule and "grid-template-columns: minmax(0, 1fr)" in rule
