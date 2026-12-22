"""The rounds the Dojo keeps: run in a practice house, stopped, brought from a file, compared and taken away with a way back."""
import json
import time

import pytest

from src.dojo.practicals import desk
from src.dojo.practicals.cases import pick


@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setattr("src.constants.DATA_DIR", str(tmp_path))
    sat = []

    class House:
        name = "practice"

        def connect(self, url, model):
            sat.append((url, model))
            return "e1"

    monkeypatch.setattr(desk, "open_folder", lambda _path: House())
    return tmp_path, sat


def _record(case, score=10.0, passed=True):
    return {"case": case.id, "subject": case.subject, "group": case.group, "fingerprint": case.fingerprint, "state": "done", "score": score, "passed": passed,
            "model": "m", "language": "es", "checks": [{"id": "c", "says": {"es": "Está", "en": "It is there"}, "points": 1, "passed": passed, "found": "x" * 900}],
            "turn": {"answer": "Hecho", "seconds": 3, "rounds": 2, "tokens": {"input": 5, "output": 1},
                     "calls": [{"app": "kafka", "tool": "docs_list", "ok": True, "args": {}, "result": "y" * 5000}]}}


def _wait(name, *states):
    for _ in range(200):
        row = desk.overview()["rounds"]
        if row and row[0]["name"] == name and row[0]["state"] in states:
            return row[0]
        time.sleep(0.02)
    raise AssertionError(desk.overview()["rounds"])


def test_a_round_runs_and_the_same_name_goes_on_with_what_it_lacks(place, monkeypatch):
    first, second = pick(group="practice")[:2]
    done = []

    def sit(_house, case, **options):
        done.append((case.id, options["route"]["endpoint_id"]))
        return _record(case)

    monkeypatch.setattr(desk, "sit", sit)
    desk.start("Lunes", house="/h", url="http://m/v1", model="m", ids=[first.id])
    row = _wait("Lunes", "completed")
    assert row["done"] == 1 and row["marks"]["practice"]["all"] == {**row["marks"]["practice"]["all"], "errands": 1, "score": 10.0}
    desk.start("Lunes", house="/h", url="http://m/v1", model="m", ids=[first.id, second.id])
    assert _wait("Lunes", "completed")["done"] == 2 and done == [(first.id, "e1"), (second.id, "e1")]
    read = desk.one("Lunes")["errands"]
    assert [r["case"] for r in read] == [first.id, second.id] and len(read[0]["calls"][0]["result"]) < 1300


def test_one_round_at_a_time_and_stopping_keeps_what_is_done(place, monkeypatch):
    first, second = pick(group="practice")[:2]

    def sit(_house, case, *, cancelled, **_options):
        if case.id == second.id:
            while not cancelled():
                time.sleep(0.01)
        return _record(case)

    monkeypatch.setattr(desk, "sit", sit)
    desk.start("Martes", house="/h", url="http://m/v1", model="m", ids=[first.id, second.id])
    with pytest.raises(desk.RoundError) as busy:
        desk.start("Otra", house="/h", url="http://m/v1", model="m", ids=[first.id])
    assert busy.value.status == 409 and set(busy.value.says) == {"es", "en"}
    while desk.overview()["rounds"][0]["done"] < 1:
        time.sleep(0.01)
    desk.stop("Martes")
    assert _wait("Martes", "stopped")["done"] == 1


def test_a_round_from_the_command_line_is_brought_compared_and_removed_with_a_way_back(place):
    folder, _sat = place
    cases = pick(group="reserved")[:2]
    for name, passed in (("antes", False), ("ahora", True)):
        file = folder / f"{name}.jsonl"
        file.write_text("\n".join(json.dumps(_record(c, 10.0 if passed else 4.0, passed)) for c in cases), encoding="utf-8")
        assert desk.bring(name, str(file))["done"] == 2
    better = desk.compared("antes", "ahora")
    assert better["better"] == [c.id for c in cases] and better["after"]["reserved"]["all"]["score"] == 10.0
    desk.remove("antes")
    assert [r["name"] for r in desk.overview()["rounds"]] == ["ahora"]
    assert desk.restore("antes")["done"] == 2
    with pytest.raises(desk.RoundError):
        desk.bring("ahora", str(folder / "antes.jsonl"))
    (folder / "x.txt").write_text("hola", encoding="utf-8")
    with pytest.raises(desk.RoundError):
        desk.bring("x", str(folder / "x.txt"))
    for name in ("../fuera", "", "a/b"):
        with pytest.raises(desk.RoundError):
            desk.one(name)


def test_the_errands_are_shown_in_both_languages_and_with_todays_dates(place):
    for row in desk.overview()["errands"]:
        assert all(set(row[key]) == {"es", "en"} for key in ("title", "ask", "trap")) and "{{" not in json.dumps(row["ask"])
