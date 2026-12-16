import subprocess

from src.example_constants import (
    audit_addendum, example_constant_hits, example_only_numbers, request_text,
)

REQUEST = (
    "Write extract.js that prints memory values of /app/a.out as JSON.\n\n"
    'Example output format: {"4194304": 1784774249, "4194308": 1718378344, ...}\n\n'
    "You need at least 75% of the values."
)


def test_example_numbers_exclude_those_stated_elsewhere():
    assert 4194304 in example_only_numbers(REQUEST)
    assert 1784774249 in example_only_numbers(REQUEST)
    required = REQUEST + "\nLoad the image at base 4194304."
    assert 4194304 not in example_only_numbers(required)
    assert example_only_numbers("Print the sum of the numbers.") == set()


def test_request_text_skips_harness_notes():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "x", "_harness_note": True},
            {"role": "user", "content": REQUEST}]
    assert request_text(msgs) == REQUEST


def test_shift_taken_from_the_example_is_named(tmp_path):
    (tmp_path / "extract.js").write_text("const BASE = 0x400000;\nout[BASE + addr] = word;\n")
    (tmp_path / "out.json").write_text('{"4194304": 1}')
    (tmp_path / "notes.js").write_text("const SIZE = 64;\n")
    hits = example_constant_hits(str(tmp_path), ["extract.js", "out.json", "notes.js"],
                                 example_only_numbers(REQUEST))
    assert [(h[0], h[1], h[3]) for h in hits] == [("extract.js", 1, 4194304)]
    note = audit_addendum(hits)
    assert "extract.js:1" in note and "0x400000" in note and "same transformation" in note
    assert audit_addendum([]) == ""


def test_constant_already_in_the_original_file_is_not_named(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    src = tmp_path / "loader.py"
    src.write_text("BASE = 0x400000\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "-m", "init"], check=True)
    src.write_text("BASE = 0x400000\nEND = BASE + 16\n")
    assert example_constant_hits(str(tmp_path), ["loader.py"], example_only_numbers(REQUEST)) == []

def test_request_text_skips_injected_context_messages():
    msgs = [
        {"role": "system", "content": "directive", "_agent_injected": "prompt"},
        {"role": "user", "content": "UNTRUSTED SOURCE DATA\nmemory block", "metadata": {}},
        {"role": "user", "content": "[Context - current date/time]", "_agent_injected": "time"},
        {"role": "user", "content": "[Runtime requirement - reply language]", "_agent_injected": "lang"},
        {"role": "user", "content": REQUEST, "_history_index": 0, "metadata": {}},
    ]
    assert request_text(msgs) == REQUEST
    plain = [{"role": "user", "content": "UNTRUSTED SOURCE DATA\nx"}, {"role": "user", "content": REQUEST}]
    assert request_text(plain) == REQUEST