"""A round of practical exams: when the model is there, the marks by subject and what changed between two rounds."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

from src.dojo.practicals import rounds


def record(case, subject, group, score, passed, **more):
    return {"case": case, "fingerprint": "f", "subject": subject, "group": group, "state": "done", "score": score, "passed": passed,
            "turn": {"calls": [1, 2], "rounds": 3, "seconds": 10.0, "tokens": {"input": 900, "output": 100}, "start": {"tokens": 500}}, **more}


def test_two_rounds_are_compared_by_subject_and_group_and_only_where_the_errand_is_the_same(tmp_path):
    before = [record("a", "find", "practice", 4.0, False), record("b", "find", "reserved", 9.0, True), record("c", "undo", "reserved", 5.0, False),
              {**record("d", "stop", "reserved", 0, False), "state": "invalid", "error": "the app does not start"}]
    after = [record("a", "find", "practice", 10.0, True), record("b", "find", "reserved", 6.0, False),
             record("c", "undo", "reserved", 8.0, True, fingerprint="g")]
    found = rounds.compare(before, after)
    assert (found["better"], found["worse"], found["only_in_one"]) == (["a"], ["b"], ["c"])
    marks = rounds.summary(before)
    assert marks["reserved"]["all"] == {"errands": 2, "passed": 1, "score": 7.0, "calls": 2.0, "rounds": 3.0, "seconds": 10.0, "tokens": 1000, "start": 500}
    assert marks["not_set"] == [{"case": "d", "error": "the app does not start"}] and marks["reserved"]["subjects"]["stop"]["errands"] == 0
    text = rounds.table({"antes": marks, "después": rounds.summary(after)}, "es")
    assert "| Encontrar la cosa exacta | 4.0 (0/1) | 10.0 (1/1) | 9.0 (1/1) | 6.0 (0/1) |" in text and "| **Todo** |" in text
    path = tmp_path / "round.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in (*before, record("a", "find", "practice", 7.0, True))), encoding="utf-8")
    assert [(r["case"], r["score"]) for r in rounds.read(path)] == [("b", 9.0), ("c", 5.0), ("d", 0), ("a", 7.0)]


@pytest.fixture
def model():
    says = {"message": {"content": "", "reasoning_content": "6 x 7 = 42"}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(says.get("status", 200))
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": says["message"]}]}).encode())

        def log_message(self, *_args): ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions", says
    server.shutdown()
    server.server_close()


def test_a_model_is_there_when_it_answers_a_question_and_not_when_its_port_is_open(model):
    url, says = model
    assert rounds.answers(url, "m") == ""
    says["message"] = {"content": "loading"}
    assert "loading" in rounds.answers(url, "m")
    says["status"] = 503
    assert rounds.answers(url, "m").startswith("503")
    told = []
    assert rounds.wait_for_model(url, "m", minutes=0.0, tell=told.append) is False and len(told) == 1
