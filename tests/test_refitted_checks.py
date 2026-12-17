"""An assertion of a check written in a command, gone from the next run of it
(src/refitted_checks.py): what is said, and the cases where nothing is."""
from src import refitted_checks as rc
from src.agent_harness import TurnLedger


def _script(*lines):
    return "cd /work && python - <<'EOF'\n" + "\n".join(lines) + "\nEOF"


def _trace(line):
    return ("Traceback (most recent call last):\n"
            f'  File "<stdin>", line {line}, in <module>\nAssertionError\n')


HEAD = ("from shapes import area, scale", "assert area(2, 3) == 6")
FIRST = 'assert str(scale("2x", 3)) == "6x"'
SECOND = 'assert str(scale("2x", 3)) == "2x2x2x"'


def _ledger():
    return TurnLedger(workspace=None, user_text="")


def _edit(ledger):
    ledger.events.append({"round": 1, "tool": "edit_file", "ok": True, "kind": "mutation", "paths": ["shapes.py"]})


def test_the_expected_value_changed_and_no_file_did():
    ledger = _ledger()
    _edit(ledger)                                   # the work itself, before any check
    assert rc.observe(ledger, _script(*HEAD, FIRST, 'print("ok")'), _trace(3), ok=False) == ""
    said = rc.observe(ledger, _script(*HEAD, SECOND, 'print("ok")'), "ok\n", ok=True)
    assert rc.MARK in said and FIRST in said and SECOND in said
    assert "Its expected value was replaced" in said and "No file was edited between the two runs" in said
    assert [(r["line"], r["replaced"], r["line_no"]) for r in ledger.refits] == [(FIRST, True, 3)]
    closing = rc.audit_addendum(ledger.refits)
    assert "line 3 of the check" in closing and "its expected value was replaced" in closing
    assert "scale" not in closing and "2x" not in closing          # places and what happened, never the text


def test_nothing_is_said_when_the_line_is_still_there_or_the_code_changed():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    assert rc.observe(ledger, _script(*HEAD, FIRST, "assert area(1, 1) == 1"), _trace(3), ok=False) == ""
    assert ledger.refits == []
    _edit(ledger)                                   # the code under test was edited: another situation
    assert rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True) == ""
    assert ledger.refits == [] and rc.audit_addendum(ledger.refits) == ""


def test_only_an_assertion_written_in_the_script_counts():
    below = ('Traceback (most recent call last):\n  File "<stdin>", line 3, in <module>\n'
             '  File "/work/shapes.py", line 9, in scale\nAssertionError\n')
    assert rc.failed_assertion(_script(*HEAD, FIRST), below) is None            # raised inside the code it calls
    other = 'Traceback (most recent call last):\n  File "<stdin>", line 3, in <module>\nTypeError: bad\n'
    assert rc.failed_assertion(_script(*HEAD, FIRST), other) is None            # the script broke, no expectation did
    assert rc.failed_assertion(_script(*HEAD, FIRST), _trace(9)) is None        # no such line
    assert rc.failed_assertion("python run_checks.py", _trace(3)) is None       # no script in the command
    two = _script(*HEAD, FIRST) + "\n" + _script(*HEAD, SECOND)
    assert rc.failed_assertion(two, _trace(3)) is None                          # which script is not known
    assert rc.failed_assertion(_script(*HEAD, FIRST), _trace(3))["line"] == FIRST


def test_a_line_left_out_or_turned_into_a_print_is_reported_without_taking_a_side():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    said = rc.observe(ledger, _script(*HEAD, 'print(str(scale("2x", 3)))'), "2x2x2x\n", ok=True)
    assert rc.MARK in said and "replaced" not in said and "still unverified" in said
    assert [(r["line"], r["replaced"]) for r in ledger.refits] == [(FIRST, False)]
    assert "it is no longer checked" in rc.audit_addendum(ledger.refits)


def test_another_script_is_not_the_same_check():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    assert rc.observe(ledger, _script("import os", "print(os.getcwd())"), "/work\n", ok=True) == ""
    assert rc.observe(ledger, "ls -la && git status", "", ok=True) == ""
    assert ledger.refits == [] and len(ledger.inline_failures) == 1            # still waiting for that check
    said = rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True)
    assert rc.MARK in said


def test_a_one_line_script_needs_a_close_assertion_to_be_the_same_check():
    ledger = _ledger()
    out = 'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\nAssertionError\n'
    first = "python -c 'from shapes import area; assert area(2, 3) == 6'"
    rc.observe(ledger, first, out, ok=False)
    assert rc.observe(ledger, "python -c 'import sys; print(sys.version)'", "3.12\n", ok=True) == ""
    said = rc.observe(ledger, "python -c 'from shapes import area; assert area(2, 3) == 5'", "", ok=True)
    assert rc.MARK in said and "== 6" in said and "== 5" in said


def test_the_first_assertion_running_again_and_holding_settles_it():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True)
    assert ledger.refits
    _edit(ledger)                                   # the code is fixed
    assert rc.observe(ledger, _script(*HEAD, FIRST), "", ok=True) == ""
    assert ledger.refits == [] and rc.audit_addendum(ledger.refits) == ""


def test_one_after_another_each_is_said_up_to_a_limit():
    ledger = _ledger()
    lines = [f"assert area({n}, 1) == {n}" for n in range(2, 9)]
    said = []
    for at in range(len(lines)):
        body = [HEAD[0]] + [ln if i >= at else ln.replace("==", "!=") for i, ln in enumerate(lines)]
        text = rc.observe(ledger, _script(*body), _trace(at + 2), ok=False)
        said.append(bool(text))
    assert said[0] is False and sum(said) == rc.MAX_NOTES
    assert len(ledger.refits) == len(lines) - 1     # the close-out still names them all


def test_the_place_is_read_from_another_runtime_too():
    out = "[stdin]:2\nassert.strictEqual(area(2, 3), 6)\n^\n\nAssertionError [ERR_ASSERTION]: 5 !== 6\n    at [stdin]:2:8\n"
    cmd = "node - <<'EOF'\nconst {area} = require('./shapes')\nassert.strictEqual(area(2, 3), 6)\nEOF"
    assert rc.failed_assertion(cmd, out)["line"] == "assert.strictEqual(area(2, 3), 6)"


def test_a_tool_that_takes_code_is_its_own_script():
    ledger = _ledger()
    out = 'Traceback (most recent call last):\n  File "<string>", line 3, in <module>\nAssertionError\n'
    rc.observe(ledger, "\n".join([*HEAD, FIRST]), out, ok=False, whole=True)
    assert rc.MARK in rc.observe(ledger, "\n".join([*HEAD, SECOND]), "", ok=True, whole=True)


def test_the_note_reaches_the_model_with_the_result_of_the_second_run(tmp_path, monkeypatch):
    """Through the loop: a check of its own that fails at an assertion, then
    the same check with that assertion changed. The model's next request
    carries the note in the result of the second run."""
    import os
    import src.agent_loop as al
    from tests.test_agent_harness_functional import _collect, _events, _patch_common, _scripted_stream
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path / "data"))
    import src.constants as consts
    monkeypatch.setattr(consts, "DATA_DIR", str(tmp_path / "data"), raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "shapes.py").write_text("def area(a, b):\n    return a + b\n", encoding="utf-8")
    runs = []

    def _exec(block):
        if block.tool_type == "bash":
            runs.append(block.content)
            if len(runs) == 1:
                return {"output": "", "stderr": _trace(3), "exit_code": 1, "error": "exit code 1"}
            return {"output": "ok\n", "exit_code": 0}
        return None
    _patch_common(monkeypatch, settings={}, tool_exec=_exec)
    # Whether a second command needs a go-ahead is another module's question.
    from src.tool_capabilities import ToolGateDecision, ToolRunSecurityContext
    monkeypatch.setattr(ToolRunSecurityContext, "decision_for", lambda self, tool, content=None: ToolGateDecision(True))
    first = _script("from shapes import area", "assert area(1, 1) == 1", "assert area(2, 3) == 6")
    second = _script("from shapes import area", "assert area(1, 1) == 1", "assert area(2, 3) == 5")
    calls = _scripted_stream(monkeypatch, [
        ("```bash\n" + first + "\n```", "tool_calls"),
        ("```bash\n" + second + "\n```", "tool_calls"),
        ("Hecho.", "stop"),
    ])
    gen = al.stream_agent_loop(
        "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Comprueba area en shapes.py"}],
        max_rounds=6, relevant_tools={"read_file", "edit_file", "bash"}, workspace=str(ws),
        session_id="sess-refit", unattended=True, harness_options={"trusted_workspace": os.path.realpath(str(ws))})
    _events(_collect(gen))
    assert len(runs) == 2
    seen = [str(m.get("content")) for m in calls["messages"][2]]
    told = [text for text in seen if rc.MARK in text]
    assert len(told) == 1 and "assert area(2, 3) == 6" in told[0] and "assert area(2, 3) == 5" in told[0]
    assert not any(rc.MARK in str(m.get("content")) for m in calls["messages"][1])    # nothing after the first run


def test_a_command_held_for_a_go_ahead_is_not_a_run(tmp_path, monkeypatch):
    """The second command never ran: nothing is read from it and nothing is
    said, and the first failure is still waiting for the run that follows."""
    import os
    import src.agent_loop as al
    from tests.test_agent_harness_functional import _collect, _events, _patch_common, _scripted_stream
    monkeypatch.setenv("ODYSSEUS_DATA_DIR", str(tmp_path / "data"))
    import src.constants as consts
    monkeypatch.setattr(consts, "DATA_DIR", str(tmp_path / "data"), raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    runs = []

    def _exec(block):
        if block.tool_type != "bash":
            return None
        runs.append(block.content)
        if len(runs) == 1:
            return {"output": "", "stderr": _trace(3), "exit_code": 1, "error": "exit code 1"}
        return {"output": "bash: NOT RUN", "error": "held", "exit_code": None, "blocked": True}
    _patch_common(monkeypatch, settings={}, tool_exec=_exec)
    from src.tool_capabilities import ToolGateDecision, ToolRunSecurityContext
    monkeypatch.setattr(ToolRunSecurityContext, "decision_for", lambda self, tool, content=None: ToolGateDecision(True))
    first = _script("from shapes import area", "assert area(1, 1) == 1", "assert area(2, 3) == 6")
    second = _script("from shapes import area", "assert area(1, 1) == 1", "assert area(2, 3) == 5")
    calls = _scripted_stream(monkeypatch, [
        ("```bash\n" + first + "\n```", "tool_calls"),
        ("```bash\n" + second + "\n```", "tool_calls"),
        ("Hecho.", "stop"),
    ])
    gen = al.stream_agent_loop(
        "http://127.0.0.1:11434/v1", "qwen3-coder:30b",
        [{"role": "user", "content": "Comprueba area en shapes.py"}],
        max_rounds=6, relevant_tools={"read_file", "edit_file", "bash"}, workspace=str(ws),
        session_id="sess-refit-held", unattended=True, harness_options={"trusted_workspace": os.path.realpath(str(ws))})
    _events(_collect(gen))
    assert len(runs) == 2
    assert not any(rc.MARK in str(m.get("content")) for request in calls["messages"] for m in request)


def test_another_input_or_another_message_is_not_a_replaced_expectation():
    ledger = _ledger()
    first = 'assert area(4, 1) == 10, "four"'
    rc.observe(ledger, _script(*HEAD, first), _trace(3), ok=False)
    # the same test with its message reworded is the same assertion: nothing to say
    assert rc.observe(ledger, _script(*HEAD, 'assert area(4, 1) == 10, "area of four by one"'), _trace(3), ok=False) == ""
    assert ledger.refits == []
    # another input is another case: the first one is no longer checked, and that is all that is said
    said = rc.observe(ledger, _script(*HEAD, 'assert area(5, 1) == 10, "four"'), "", ok=True)
    assert rc.MARK in said and "replaced" not in said and "still unverified" in said
    assert rc.expectation_replaced("assert f(1) == 2", "assert f(1) == 3")
    assert rc.expectation_replaced('assert "a" == g(x)', 'assert "b" == g(x)')
    assert not rc.expectation_replaced("assert f(1) == 2", "assert f(1) != 3")          # another operator
    assert not rc.expectation_replaced("assert f(1) == 2", "assert f(1) == limit")      # not a literal
    assert not rc.expectation_replaced("assert f(1) == 2", "assert f(2) == 3")          # both sides moved
    assert not rc.expectation_replaced("assert.equal(f(1), 2)", "assert.equal(f(1), 3)")  # not parsed: no claim


def test_a_failure_that_ran_again_and_held_is_forgotten_before_anything_changes():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    assert rc.observe(ledger, _script(*HEAD, FIRST), "", ok=True) == ""       # the same check, and it held
    assert ledger.inline_failures == []
    assert rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True) == ""      # so a later change follows no failure
    assert ledger.refits == []


def test_the_original_failing_again_is_not_settled_by_the_rest_of_the_command():
    ledger = _ledger()
    rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
    rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True)
    assert len(ledger.refits) == 1
    # the first assertion runs again and fails; the command still ends well because of what follows it
    again = _script(*HEAD, FIRST) + "\necho done"
    assert rc.observe(ledger, again, _trace(3) + "done\n", ok=True) == ""
    assert len(ledger.refits) == 1 and rc.audit_addendum(ledger.refits)


def test_the_line_being_present_is_not_the_assertion_running_again():
    def _refitted():
        ledger = _ledger()
        rc.observe(ledger, _script(*HEAD, FIRST), _trace(3), ok=False)
        rc.observe(ledger, _script(*HEAD, SECOND), "", ok=True)
        assert len(ledger.refits) == 1
        return ledger
    shown = "cat <<'EOF'\n" + "\n".join([*HEAD, FIRST]) + "\nEOF"
    stored = "cat > /tmp/check.txt <<'EOF'\n" + "\n".join([*HEAD, FIRST]) + "\nEOF"
    uncalled = _script(*HEAD, "def later():", "    " + FIRST, 'print("ok")')
    not_taken = _script(*HEAD, "if False:", "    " + FIRST)
    for command in (shown, stored, uncalled, not_taken):
        ledger = _refitted()
        rc.observe(ledger, command, "ok\n", ok=True)
        assert len(ledger.refits) == 1, command                    # still not known to hold
    ledger = _refitted()
    rc.observe(ledger, "cd /work && PYTHONPATH=. /usr/bin/python3.12 - <<'EOF'\n" + "\n".join([*HEAD, FIRST]) + "\nEOF", "", ok=True)
    assert ledger.refits == []                                      # an interpreter ran it, and it held
    assert rc.run_statements("python -c 'assert area(2, 3) == 6'") == ["assert area(2, 3) == 6"]
    assert rc.run_statements("echo -e 'assert area(2, 3) == 6'") == []
