"""A resource the request says is at hand, and nothing used, is asked about at the audit."""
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
    ("Sort the file. A standard library is available.", []),                 # a description, not a name
    ("Rank the lines of data.txt by similarity.", []),
    ("The fastrank package is installed. Use only the standard library.", []),      # the means are limited elsewhere
    ("The fastrank package is installed, but do not use fastrank here.", []),      # refused
    ("The fastrank package is installed. Use only fastrank for the ranking.", ["fastrank"]),
    ("```\nthe fastrank package is installed\n```\nSummarise the log.", []),  # carried material
])
def test_what_counts_as_a_resource_the_request_says_is_at_hand(request_text, expected):
    assert nl.offered_packages(request_text) == expected


def test_asked_only_when_nothing_visible_used_it():
    request = "Rank the lines of data.txt. You have the fastrank package at version 2.1 installed."
    only_version = _calls('python -c "import fastrank; print(fastrank.__version__)"', "python rank_by_hand.py")
    assert nl.unused_offered_packages(request, only_version) == ["fastrank"]
    used = _calls("python - <<'EOF'\nimport fastrank\nprint(fastrank.rank(open('data.txt')))\nEOF")
    assert nl.unused_offered_packages(request, used) == []
    note = nl.offered_addendum(["fastrank"])
    assert "`fastrank`" in note and "usually part of the intended way" in note
    assert "Check, on a sample, whether doing the task through it gives the same result" in note
    assert "if it does not apply, say why" in note
    assert nl.offered_addendum([]) == ""


def test_a_package_the_request_orders_is_not_asked_about_twice():
    request = "Use the fastrank package to rank the lines. The fastrank package is installed."
    assert nl.named_packages(request) == ["fastrank"]
    assert nl.unused_offered_packages(request, _calls("python by_hand.py")) == []
