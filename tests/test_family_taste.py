"""What the person keeps and discards travels to and from the Hub (src/family_taste.py)."""
from __future__ import annotations

import time

import pytest

from src import family_memory, family_taste


@pytest.fixture
def hub(monkeypatch):
    asked = []

    def call(method, path, body, timeout):
        asked.append((method, path, body))
        return 200, {"ok": True, "text": "- No añadas adverbios en -mente (descartó 18 de 20)" if "writer" in body.get("uri", "") else "", "cases": 1}
    monkeypatch.setattr(family_memory, "hub_call", call)
    monkeypatch.setattr(family_taste, "_quiet_until", 0.0)
    return asked


def test_the_thing_in_front_brings_its_lines(hub):
    said = family_taste.context_message({"origin": {"app_id": "writer"}, "active_objects": [{"type": "chapter", "id": "7", "title": "La casa"}]})
    assert said["role"] == "system" and "-mente" in said["content"] and hub[0][2]["uri"] == "hoard://writer/chapter/7"
    assert family_taste.context_message({"origin": {"app_id": "kafka"}, "active_objects": [{"uri": "hoard://kafka/document/3"}]}) is None
    assert family_taste.context_message({"origin": {"app_id": "kafka"}, "active_objects": []}) is None and len(hub) == 2
    assert family_taste.context_message(None) is None


def test_without_a_hub_it_is_asked_once(monkeypatch):
    asked = []
    monkeypatch.setattr(family_memory, "hub_call", lambda *a: asked.append(a) or (None, None))
    monkeypatch.setattr(family_taste, "_quiet_until", 0.0)
    assert family_taste.brief("hoard://writer/chapter/7") == "" and family_taste.brief("hoard://writer/chapter/8") == "" and len(asked) == 1


def test_a_piece_of_the_night_teaches_change_by_change(hub):
    piece = {"id": "p_1", "title": "Memoria", "ref": {"document_id": "9c"}, "edits": [{"n": 1, "where": "Presupuesto", "before": "", "after": "Poco."}, {"n": 2, "where": "Riesgos", "before": "TODO", "after": "Ninguno."}]}
    rows = family_taste.piece_cases(piece, kept=True, only=[2], why="sobra")
    assert [(r["id"], r["verdict"], r["uri"]) for r in rows] == [(1, "discarded", "hoard://faustus/document/9c"), (2, "kept", "hoard://faustus/document/9c")]
    parts = family_taste.piece_cases({"id": "p_3", "ref": {}}, kept=True, only=[1], parts=[("Uno", "Texto."), ("Dos", "Otro.")])
    assert [(r["label"], r["verdict"]) for r in parts] == [("Uno", "kept"), ("Dos", "discarded")]
    whole = family_taste.piece_cases({"id": "p_2", "ref": {}, "brief": {"form": "reply"}}, kept=False, why="muy largo", parts=[("", "Hola")])
    assert whole[0]["uri"] == "hoard://faustus/reply/p_2" and whole[0]["verdict"] == "discarded" and whole[0]["why"] == "muy largo"
    family_taste.tell("p_1", rows, title="Memoria")
    for _ in range(100):
        if hub:
            break
        time.sleep(0.01)
    assert hub[-1][1] == "/api/taste/cases" and hub[-1][2]["proposal"] == "p_1" and len(hub[-1][2]["cases"]) == 2
