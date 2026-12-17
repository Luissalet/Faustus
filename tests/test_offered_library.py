"""Instruction, inventory and question about a package are three different things."""
import json

import pytest

from src import named_library as nl


def _calls(*commands):
    return [{"role": "user", "content": "task"}] + [
        {"role": "assistant", "tool_calls": [{"function": {"name": "bash", "arguments": json.dumps({"command": c})}}]}
        for c in commands
    ]


@pytest.mark.parametrize("request_text,expected", [
    ("Rank the lines of data.txt by similarity. You have the fastrank package at version 2.1 installed.", ["fastrank"]),
    ("The `geokit` library is available in this environment.", ["geokit"]),
    ("Convierte las coordenadas. El paquete geokit ya está instalado.", ["geokit"]),
    ("El paquete geokit versión 2.1 está instalado.", ["geokit"]),
    ("The geokit library is not available.", []),                             # denied
    ("El paquete geokit no está instalado.", []),
    ("Is the geokit library installed?", []),                                 # asked, not stated
    ("Sort the file. A standard library is available.", []),                 # a description, not a name
    ("Rank the lines of data.txt by similarity.", []),
    ("```\nthe fastrank package is installed\n```\nSummarise the log.", []),  # carried material
])
def test_what_counts_as_a_statement_that_a_package_is_at_hand(request_text, expected):
    assert nl.offered_packages(request_text) == expected


def test_inventory_is_context_the_note_names_nothing_and_orders_no_route():
    request = "Rank the lines of data.txt. You have the fastrank package at version 2.1 installed."
    only_version = _calls('python -c "import fastrank; print(fastrank.__version__)"', "python rank_by_hand.py")
    assert nl.unused_offered_packages(request, only_version) == ["fastrank"]
    used = _calls("python - <<'EOF'\nimport fastrank\nprint(fastrank.rank(open('data.txt')))\nEOF")
    assert nl.unused_offered_packages(request, used) == []
    note = nl.offered_addendum(["fastrank"])
    assert "fastrank" not in note
    assert "That is context, not an order" in note
    assert "Where it is relevant and the request allows it" in note
    assert "consider whether the route you took can behave differently" in note
    for order in ("you must", "use it", "run it through", "redo"):
        assert order not in note.lower()
    assert nl.offered_addendum([]) == ""


@pytest.mark.parametrize("request_text", [
    "The fastrank package is installed. Use only the standard library.",
    "The fastrank package is installed, but use only the standard library.",     # same meaning, other punctuation
    "Do not use fastrank. The fastrank package is installed.",
    "The fastrank package is installed. Use only the first ten rows.",
])
def test_however_the_request_limits_the_work_the_note_stays_nameless(request_text):
    # The statement of inventory is the same in all of them; whether it applies is for the run to settle.
    note = nl.offered_addendum(nl.unused_offered_packages(request_text, _calls("python by_hand.py")))
    assert "fastrank" not in note


def test_a_package_the_request_orders_is_named_as_an_obligation_and_not_asked_about_twice():
    request = "Use the fastrank package to rank the lines. The fastrank package is installed."
    assert nl.named_packages(request) == ["fastrank"]
    assert nl.unused_offered_packages(request, _calls("python by_hand.py")) == []
    assert "`fastrank`" in nl.audit_addendum(nl.unused_named_packages(request, _calls("python by_hand.py")))


def test_an_attempt_that_broke_while_loading_the_package_did_not_use_it():
    request = "Rank the lines of data.txt. You have the fastrank package at version 2.1 installed."
    call = {"id": "c1", "function": {"name": "bash", "arguments": json.dumps(
        {"command": "python - <<'EOF'\nfrom fastrank.models import meta\nprint(meta('x'))\nEOF"})}}
    broke = [{"role": "user", "content": "task"}, {"role": "assistant", "tool_calls": [call]},
             {"role": "tool", "tool_call_id": "c1",
              "content": "Traceback (most recent call last):\n  File \"<stdin>\", line 1\nImportError: cannot import name 'meta'"}]
    assert nl.unused_offered_packages(request, broke) == ["fastrank"]
    worked = [broke[0], broke[1], {"role": "tool", "tool_call_id": "c1", "content": "ModelMeta(name='x')"}]
    assert nl.unused_offered_packages(request, worked) == []
