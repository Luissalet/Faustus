"""Compare complete assertion statements only when the diff accounts for the change."""
import difflib
import subprocess

import pytest

from src import edited_checks as ec


PATH = "tests/test_queue.py"
CHECK = """def test_queue(self):
    self.assertIn(
        "PRIVATE", queue.waiting,
        "an item waiting for delivery"
    )
"""
CHANGED = CHECK.replace("queue.waiting", "queue.delivered").replace("waiting for", "ready for")


def _compare(before, after, *, current=None, original=None):
    diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                        "a/" + PATH, "b/" + PATH, n=0))
    candidates = []
    texts = {PATH: after if current is None else current}
    heads = {PATH: before if original is None else original}
    places = ec._places_in_diff(diff, texts, candidates=candidates)
    return places, ec._shown_forms(candidates, places, texts, heads)


def test_git_diff_locates_the_edited_argument_even_when_the_message_changed(tmp_path):
    (tmp_path / "tests").mkdir()
    check = tmp_path / PATH
    code = tmp_path / "queue.py"
    check.write_text(CHECK, encoding="utf-8")
    code.write_text("limit = 2\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        *args], check=True, capture_output=True)
    check.write_text(CHANGED, encoding="utf-8")
    code.write_text("limit = 3\n", encoding="utf-8")
    pairs = []
    places = ec.edited_checks(str(tmp_path), [PATH, "queue.py"], pairs=pairs)
    assert places == [(PATH, 3, "condition")]
    assert pairs == [(PATH, 3, "condition", "self.assertIn(\u2026, queue.waiting, \u2026)",
                      "self.assertIn(\u2026, queue.delivered, \u2026)")]
    note = ec.audit_addendum(places, pairs)
    for value in ("PRIVATE", "delivery", "ready for"):
        assert value not in note


@pytest.mark.parametrize("expr, replacement, kind", [
    ("packet.size == 391", "packet.limit == 391", "condition"),
    ("packet.size == 391", "packet.size == 487", "value"),
])
def test_wrapped_plain_assert_with_an_earlier_insertion(expr, replacement, kind):
    before = f"def test_packet():\n    assert (\n        {expr}\n    )\n"
    after = "# heading\n" + before.replace(expr, replacement)
    places, pairs = _compare(before, after)
    assert places == [(PATH, 4, kind)]
    assert len(pairs) == 1 and pairs[0][:3] == places[0]
    assert "391" not in repr(pairs) and "487" not in repr(pairs)


def test_changes_outside_the_diff_cannot_supply_a_different_assertion():
    for text, part, other in [(CHANGED, "self.assertIn", "self.assertNotIn"),
                              (CHANGED, "ready for", "in line for"),
                              (CHANGED, "delivered", "unrelated")]:
        assert _compare(CHECK, CHANGED, current=text.replace(part, other))[1] == []
    assert _compare(CHECK, CHANGED, original=CHECK.replace("waiting for", "queued for"))[1] == []


@pytest.mark.parametrize("source", [
    CHECK.replace("    )", "    ); queue.clear()"),
    CHECK.replace("    self.", "    if ok: self."),
    CHECK.replace("self.assertIn", "handler.submit"),
    CHECK.replace("    )", "    "),
    CHECK.replace('"PRIVATE"', '"""PRIVATE\n        still private"""'),
])
def test_ambiguous_or_nonassertion_statements_keep_only_the_location(source):
    places, pairs = _compare(source, source.replace("queue.waiting", "queue.delivered"))
    assert places and pairs == []


def test_two_independent_edits_in_one_statement_do_not_explain_each_other():
    source = CHECK.replace('"an item', 'limit,\n        "an item')
    changed = source.replace("assertIn", "assertNotIn").replace("limit,", "maximum,")
    places, pairs = _compare(source, changed)
    assert len(places) == 2 and pairs == []


def test_diagnostic_only_stays_silent():
    assert _compare(CHECK, CHECK.replace("waiting for", "ready for")) == ([], [])


def test_changed_interpolation_does_not_become_a_value_comparison():
    source = CHECK.replace('"PRIVATE"', 'f"{private()}"')
    places, pairs = _compare(source, source.replace("private()", "other()"))
    assert places and not pairs


def test_assertion_method_is_independent_of_the_receiver_name():
    source = CHECK.replace("self.assertIn", "checks.assertContains")
    places, pairs = _compare(source, source.replace("queue.waiting", "queue.delivered"))
    assert places and pairs[0][3].startswith("checks.assertContains(")


def test_hunk_crossing_statements_does_not_get_a_pair():
    source = CHECK.replace('        "an item waiting for delivery"\n    )', '    )\n    "an item waiting for delivery"')
    changed = source.replace("queue.waiting", "queue.delivered").replace("waiting for", "ready for")
    places, pairs = _compare(source, changed.replace('    )\n    "', '    )  # end\n    "'))
    assert places and not pairs
