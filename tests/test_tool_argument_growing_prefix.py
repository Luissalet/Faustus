import json

from src.llm_core import tool_argument_growing_prefix


def _cmd(strings):
    return json.dumps({"command": "for e in " + " ".join(json.dumps(s) for s in strings) + "; do ./run \"$e\"; done"})


def test_a_string_that_grows_one_piece_at_a_time_is_caught():
    cases, cur = [], "echo case: 1 2 + 3 4 5"
    for tok in ["3", "4", "+", "2", "*", "5", "-", "1"] * 4:
        cur += " " + tok
        cases.append(cur)
    assert "grows by one piece" in tool_argument_growing_prefix(_cmd(cases))


def test_independent_short_or_repeated_strings_are_not_flagged():
    assert tool_argument_growing_prefix(_cmd(["independent case number %d here" % i for i in range(200)])) is None
    assert tool_argument_growing_prefix(_cmd(["abcdefghijklmnopqrstuvwxyz"[:i] for i in range(1, 27)] * 3)) is None
    eleven, cur = [], "a fairly long starting value"
    for i in range(11):
        cur += " x"
        eleven.append(cur)
    assert tool_argument_growing_prefix(_cmd(eleven * 1 + ["unrelated tail string that ends it"] * 40)) is None


def test_a_list_that_grows_one_element_at_a_time_is_caught():
    items, cur = [], ["10", "20", "30", "40", "50"]
    for i in range(40):
        cur = cur + [str(i)]
        items.append("[" + ", ".join(cur) + "]")
    args = json.dumps({"command": "python3 - <<'EOF'\ncases = [" + ", ".join(items) + "]\nEOF"})
    assert "grows by one piece" in tool_argument_growing_prefix(args)
    flat = json.dumps({"command": "python3 -c 'print(" + ", ".join("[%d, %d, %d, %d, %d, %d]" % ((i,) * 6) for i in range(300)) + ")'"})
    assert tool_argument_growing_prefix(flat) is None
