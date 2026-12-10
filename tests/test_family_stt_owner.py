"""Faustus asks the registered owner of the family `stt` service first.

The shared client (src/hoard_link/fam_media.py, vendored from the Hub)
addresses the previous owner's id; the Hub answers that address itself, so
without this Faustus's speech to text went to the old owner even with the
registered one running.
"""
from __future__ import annotations

from src import family_services
from src.hoard_link import _famsvc, fam_media


def _no_hub(monkeypatch):
    monkeypatch.setattr(family_services, "configure", lambda: {})


def test_the_registered_owner_answers_first(monkeypatch, tmp_path):
    _no_hub(monkeypatch)
    audio = tmp_path / "a.webm"
    audio.write_bytes(b"x")
    asked = []

    def run_job(owner, tool, args, status_tool, *, timeout_s, on_data=None, **_kw):
        asked.append((owner, tool))
        return {"ok": True, "data": {"status": "done", "text": "hola", "language": "es",
                                     "segments": [{"start": 0, "end": 1, "text": "hola"}]}}

    monkeypatch.setattr(_famsvc, "run_job", run_job)
    monkeypatch.setattr(fam_media, "transcribe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("old owner asked")))
    out = family_services.transcribe(str(audio), language="es")
    assert asked == [(_famsvc.owner_of("stt"), "transcribe_file")]
    assert asked[0][0] != fam_media.FUNES
    assert out["ok"] and out["text"] == "hola" and out["via"] == _famsvc.owner_of("stt")


def test_a_stopped_owner_falls_back_to_the_shared_client(monkeypatch, tmp_path):
    _no_hub(monkeypatch)
    audio = tmp_path / "a.webm"
    audio.write_bytes(b"x")
    monkeypatch.setattr(_famsvc, "run_job",
                        lambda *a, **k: _famsvc.fail("app_down", "owner is manually stopped"))
    monkeypatch.setattr(fam_media, "transcribe", lambda path, **k: {"ok": True, "text": "reserva", "via": "funes"})
    out = family_services.transcribe(str(audio))
    assert out == {"ok": True, "text": "reserva", "via": "funes"}


def test_an_owner_error_is_not_hidden_behind_the_fallback(monkeypatch, tmp_path):
    _no_hub(monkeypatch)
    audio = tmp_path / "a.webm"
    audio.write_bytes(b"x")
    monkeypatch.setattr(_famsvc, "run_job", lambda *a, **k: _famsvc.fail("tool_error", "bad audio"))
    monkeypatch.setattr(fam_media, "transcribe", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fallback")))
    out = family_services.transcribe(str(audio))
    assert out["ok"] is False and "bad audio" in out["error"]
