"""Independent readings for short transcriptions. No OCR engine or model is run."""
import asyncio
import base64
import io
import json

import pytest

from src import screen_ocr
from src.image_text_evidence import ImageTextEvidence


def _reading(text="North-West", score=0.98):
    return {"text": text, "score": score, "center": [7, 12]}


def _write(book, body, epoch=1, ok=True, structured=False):
    content = json.dumps({"path": "label.txt", "content": body}) if structured else "label.txt\n" + body
    book.written({"ok": ok, "epoch": epoch, "tool": "write_file"}, content)


@pytest.mark.parametrize("body", ["North-west", "NorthWest", "North_West\n", "north-West"])
@pytest.mark.parametrize("structured", [True, False])
def test_one_complete_line_differs_without_repeating_untrusted_text(body, structured):
    book = ImageTextEvidence("Transcribe la etiqueta de la foto sin cambiar mayúsculas ni signos.")
    book.observe([_reading(), _reading()])
    _write(book, body, structured=structured)
    note = book.audit_addendum(1)
    assert "case or punctuation" in note and "OCR can be wrong" in note
    assert "north" not in note.lower() and "label.txt" not in note
    assert not book.audit_addendum(2)  # a later mutation makes the comparison stale
    _write(book, "North-West", epoch=2)
    assert not book.audit_addendum(2)


@pytest.mark.parametrize("body", [
    "North-West\n", "north-west\nsecond line", "North West", "North-Exit", "NW", "North+West",
    "North-West" * 50, "North\tWest", "North-West 2",
])
def test_exact_copy_or_unrelated_output_is_silent(body):
    book = ImageTextEvidence("Copy the text exactly")
    book.observe([_reading()])
    _write(book, body)
    assert not book.audit_addendum(1)


@pytest.mark.parametrize("instruction", [
    "Extract the label in uppercase", "Transcribe en minúsculas", "Translate the exact text",
    "Normalize this transcription", "Copy without hyphens", "Write it in lower case",
])
def test_requested_transformation_is_silent(instruction):
    book = ImageTextEvidence(instruction)
    book.observe([_reading()])
    _write(book, "NORTH-WEST")
    assert not book.audit_addendum(1)


def test_missing_uncertain_disputed_and_late_readings_are_silent():
    book = ImageTextEvidence("Transcribe the label.")
    _write(book, "NORTH-WEST")
    book.observe([_reading()])
    assert not book.audit_addendum(1)
    _write(book, "NORTH-WEST", ok=False)
    assert not book.audit_addendum(1)
    _write(book, "NORTH-WEST", epoch=2)
    assert book.audit_addendum(2)
    book.observe([_reading("North-West", score=0.4)])
    assert not book.audit_addendum(2)
    book.observe([_reading(), _reading("NorthWest")])
    _write(book, "NORTH-WEST", epoch=3)
    assert not book.audit_addendum(3)


def test_distinct_readings_do_not_vote_and_large_inputs_abstain():
    for lines in ([_reading("NorthWest")], [_reading("Signage %d" % i) for i in range(500)]):
        book = ImageTextEvidence("Transcribe this sign.")
        book.observe([_reading()])
        book.observe(lines)
        _write(book, "NORTH-WEST")
        assert not book.audit_addendum(1)


def _image():
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (18, 22)).save(buf, "PNG")
    return {"exit_code": 0, "output": "image", "images": [
        {"data": base64.b64encode(buf.getvalue()).decode("ascii"), "mimeType": "image/png"}]}


def test_listing_uses_the_same_lines_and_survives_missing_reader(monkeypatch):
    monkeypatch.setattr(screen_ocr, "available", lambda: False)
    assert screen_ocr.ocr_result_image(_image()) == ""
    monkeypatch.setattr(screen_ocr, "available", lambda: True)
    monkeypatch.setattr(screen_ocr, "read_text", lambda img: [_reading()] if img.size == (18, 22) else [])
    assert not screen_ocr.ocr_result_lines(_image(), max_pixels=100)
    assert screen_ocr.ocr_result_image(_image()) == screen_ocr.format_lines([_reading()])


@pytest.mark.parametrize("enabled,vision,request_text", [
    (True, True, None), (True, True, "Write in uppercase"), (False, False, "Read this"),
    (False, True, "Read this"),
])
def test_no_extra_ocr_without_active_file_evidence(monkeypatch, enabled, vision, request_text):
    from src import agent_loop as loop

    monkeypatch.setattr(loop, "get_setting", lambda key, default=None: enabled)
    monkeypatch.setattr(loop, "model_supports_vision", lambda *a, **k: vision)
    monkeypatch.setattr(screen_ocr, "ocr_result_lines", lambda *a, **k: pytest.fail("unexpected OCR"))
    book = ImageTextEvidence(request_text) if request_text else None
    extras = asyncio.run(loop._image_record_extras(_image(), "local", "", None, evidence=book))
    assert extras == ({"vision_capable": True} if enabled else {})


def test_independent_reading_is_bounded_and_never_uses_an_incomplete_set(monkeypatch):
    from src import image_text_evidence

    calls = []
    monkeypatch.setattr(image_text_evidence, "_MAX_NATIVE_IMAGES", 1)
    monkeypatch.setattr(screen_ocr, "ocr_result_lines", lambda result, **kw: calls.append(1) or [_reading()])
    book = ImageTextEvidence("¿Qué pone en el cartel?")
    book.observe_native(_image())
    book.observe_native(_image())
    _write(book, "north-West")
    assert book.audit_addendum(1)
    book.observe_native({"images": [{"data": "YWJj"}]})
    assert calls == [1]
    assert not book.audit_addendum(1)


@pytest.mark.parametrize("broken", [True, False])
def test_vision_survives_broken_or_missing_local_reader(monkeypatch, broken):
    from src import agent_loop as loop

    def reader():
        if broken:
            raise RuntimeError("offline")
        return False

    monkeypatch.setattr(loop, "get_setting", lambda key, default=None: True)
    monkeypatch.setattr(loop, "model_supports_vision", lambda *a, **k: True)
    monkeypatch.setattr(screen_ocr, "available", reader)
    book = ImageTextEvidence("What does the label say?")
    assert asyncio.run(loop._image_record_extras(_image(), "local", "", None, evidence=book)) == {
        "vision_capable": True}
    _write(book, "north-West")
    assert not book.audit_addendum(1)


def test_conflicting_readings_after_a_write_make_the_advice_stale():
    book = ImageTextEvidence("Transcribe this sign.")
    book.observe([_reading()])
    _write(book, "NorthWest")
    book.observe([_reading("NorthWest")])
    assert not book.audit_addendum(1)


@pytest.mark.parametrize("vision", [False, True])
def test_each_route_compares_once_in_the_existing_completion_audit(monkeypatch, tmp_path, vision):
    from src import agent_loop as loop, vision_routing

    calls = []
    seen = []
    monkeypatch.setattr(loop, "get_setting", lambda key, default=None: default)
    monkeypatch.setattr(loop, "get_mcp_manager", lambda: None)
    monkeypatch.setattr(loop, "estimate_tokens", lambda *a, **k: 10)
    monkeypatch.setattr(loop, "blocked_tools_for_owner", lambda owner: set())
    monkeypatch.setattr(loop, "model_supports_vision", lambda *a, **k: vision)
    monkeypatch.setattr(vision_routing, "resolve_vision_route", lambda *a, **k: {})
    monkeypatch.setattr("src.plan_tracker.PLAN_TRACKER_DIR", str(tmp_path / "tracker"))
    monkeypatch.setattr(screen_ocr, "available", lambda: True)

    def read(img):
        calls.append(img.size)
        return [_reading()]

    async def execute(block, *args, **kwargs):
        return block.tool_type, _image() if block.tool_type == "read_file" else {"exit_code": 0, "output": "Saved"}

    async def stream(candidates, messages, **kwargs):
        steps = ["```read_file\nlabel.png\n```", "```write_file\nlabel.txt\nNorthWest\n```"]
        i = len(seen)
        seen.append(messages[-1]["content"])
        text = steps[i] if i < 2 else "The label is in the file."
        yield "data: " + json.dumps({"delta": text}) + "\n\n"
        yield "data: " + json.dumps({"type": "finish", "finish_reason": "tool_calls" if i < 2 else "stop"}) + "\n\n"
        yield "data: [DONE]\n\n"

    monkeypatch.setattr(screen_ocr, "read_text", read)
    monkeypatch.setattr(loop, "execute_tool_block", execute)
    monkeypatch.setattr(loop, "stream_llm_with_fallback", stream)

    async def run():
        async for _ in loop.stream_agent_loop(
            "http://127.0.0.1:11434/v1", "vision" if vision else "text-only",
            [{"role": "user", "content": "What does label.png say? Write it into label.txt."}],
            workspace=str(tmp_path), unattended=True, max_rounds=7, relevant_tools={"read_file", "write_file"},
        ):
            pass

    asyncio.run(run())
    assert calls == [(18, 22)]
    if vision:
        assert "image_url" in str(seen[1]) and "North-West" not in str(seen[1])
    else:
        assert "North-West" in str(seen[1])
    audits = [text for text in seen if isinstance(text, str) and text.startswith(loop.COMPLETION_AUDIT_NOTE)]
    assert len(audits) == 1 and "OCR can be wrong" in audits[0]
    assert "North-West" not in audits[0]
