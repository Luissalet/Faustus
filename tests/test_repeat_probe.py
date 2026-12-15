from src.repeat_probe import call_signature, identical_streak, repeat_note, result_hash


def _tool(sig, digest):
    return {"role": "tool", "content": "x", "_call_sig": sig, "_result_hash": digest}


def test_the_fourth_identical_result_gets_a_note():
    sig = call_signature("bash", '{"command": "sqlite3 db .tables"}')
    same = result_hash("main\n")
    other = call_signature("bash", '{"command": "ls"}')
    history = [_tool(sig, same), _tool(other, result_hash("a")), _tool(sig, same), _tool(sig, same)]
    streak = identical_streak(history, sig, same)
    assert streak == 3
    assert "4 times" in repeat_note(streak)
    assert repeat_note(2) is None


def test_a_changed_output_ends_the_streak():
    sig = call_signature("bash", {"command": "cat out.txt"})
    history = [_tool(sig, result_hash("old")), _tool(sig, result_hash("old")),
               _tool(sig, result_hash("new")), _tool(sig, result_hash("old"))]
    assert identical_streak(history, sig, result_hash("old")) == 1
    assert identical_streak(history, call_signature("bash", {"command": "cat other"}), result_hash("old")) == 0
