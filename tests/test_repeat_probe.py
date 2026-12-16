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


def test_native_repeat_compares_execution_results_but_keeps_live_clocks(monkeypatch):
    from src import agent_loop, tool_clock
    from src.tool_execution import format_tool_result

    monkeypatch.setattr(tool_clock, "enabled", lambda: True)
    history = []
    marker = "this exact call has now returned"

    def append(i, **changes):
        raw = {
            "output": "same text", "exit_code": 0, "effect_id": f"effect-{i}",
            "attempt_id": f"attempt-{i}", "step_snapshot": {"step": i},
            "execution_target": {"cwd": "/work"}, **changes,
        }
        tool_clock.attach(raw, {"elapsed_ms": i * 1000, "turn_elapsed_ms": i * 2000,
                                "started_at": f"2026-01-01T10:00:0{i}"})
        text = format_tool_result("shell", raw) + f"\nAdditional observation {i}"
        call = {"id": f"call-{i}", "name": "bash", "arguments": '{"command":"ls"}'}
        agent_loop._append_tool_results(
            history, "", [call], [text], [text], True, i, tool_result_records=[{"result": raw}],
        )
        message = history[-1]
        assert message["role"] == "tool" and message["tool_call_id"] == call["id"]
        assert f"started 10:00:0{i}" in message["content"]
        assert f"Additional observation {i}" in message["content"]
        assert raw["effect_id"] == f"effect-{i}"
        return message

    for i in range(1, 4):
        assert marker not in append(i)["content"]
    fourth = append(4)
    assert marker in fourth["content"] and "4 times" in fourth["content"]
    for item in (append(5, exit_code=1), append(6, output="different"),
                 append(7, execution_target={"cwd": "/other"}), append(8, stderr="warning")):
        assert item["_result_hash"] != fourth["_result_hash"]
        assert marker not in item["content"]
    assert marker not in append(9)["content"]


def test_round_stamped_receipts_do_not_hide_an_identical_result():
    from src.repeat_probe import observation_hash

    def raw(round_num, **changes):
        return {
            "output": "None None\n0 0", "exit_code": 0,
            "execution_target": {"kind": "wsl", "cwd": "/app", "shell": "/bin/sh"},
            "schema_validation_receipt": {"stage": "candidate_prepared", "round_num": round_num,
                                          "catalogue_sha256": "abc"},
            "call_id": f"call-{round_num}", "duration_ms": round_num * 3, **changes,
        }

    assert observation_hash(raw(20), "x") == observation_hash(raw(21), "y")
    assert observation_hash(raw(20), "x") != observation_hash(raw(21, output="1 2"), "x")
    assert observation_hash(raw(20), "x") != observation_hash(raw(21, exit_code=1), "x")

def test_a_changed_business_field_still_breaks_the_streak():
    from src.repeat_probe import observation_hash

    base = {"output": "ok", "exit_code": 0, "session_id": "s-1", "updated_at": "10:00",
            "position_ms": 1000, "duration_ms": 5}
    assert observation_hash(base, "x") == observation_hash({**base, "duration_ms": 9}, "x")
    for key, value in (("session_id", "s-2"), ("updated_at", "10:05"), ("position_ms", 2000)):
        assert observation_hash(base, "x") != observation_hash({**base, key: value}, "x")