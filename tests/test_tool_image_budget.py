"""Images cost context, and old tool images are pruned from the prompt.

``estimate_tokens`` used to count 0 for an ``image_url`` block, so a run that
took a screenshot every round piled up megabytes of base64 the trim/compaction
gates could not see. Now each image block is charged a flat ~1200 tokens
(``IMAGE_BLOCK_TOKENS``), and ``trim_for_context`` keeps only the LAST
``agent_keep_images`` tool-sourced image blocks — earlier ones are replaced by
the text ``[earlier image omitted]``. User-uploaded images are never touched.
"""
from __future__ import annotations

import pytest

from src import context_compactor as cc
from src.model_context import IMAGE_BLOCK_TOKENS, estimate_tokens


def _img_msg(tool: str, tag: str) -> dict:
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"[image from {tool}]"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tag}"}},
        ],
        "metadata": {"trusted": False, "source": f"tool result: {tool}", "tool_gate_untrusted": True},
    }


def _user_upload(tag: str) -> dict:
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": "look at this"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{tag}"}},
        ],
    }


def _image_tags(messages):
    tags = []
    for m in messages:
        if isinstance(m.get("content"), list):
            for b in m["content"]:
                if b.get("type") == "image_url":
                    tags.append(b["image_url"]["url"].rpartition(",")[2])
    return tags


# ── estimate_tokens ────────────────────────────────────────────────────────

def test_image_block_is_charged():
    assert IMAGE_BLOCK_TOKENS >= 500
    text_only = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    with_image = [{"role": "user", "content": [
        {"type": "text", "text": "hi"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]
    assert estimate_tokens(with_image) == estimate_tokens(text_only) + IMAGE_BLOCK_TOKENS


def test_two_images_cost_twice():
    msg = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,BBBB"}},
    ]}]
    assert estimate_tokens(msg) == 4 + 2 * IMAGE_BLOCK_TOKENS


def test_image_cost_does_not_scale_with_base64_length():
    small = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
    huge = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200000}}]}]
    assert estimate_tokens(small) == estimate_tokens(huge)


# ── prune_tool_images ──────────────────────────────────────────────────────

def test_keeps_only_last_tool_image():
    msgs = [
        {"role": "system", "content": "sys"},
        _img_msg("desktop_screenshot", "ONE"),
        {"role": "assistant", "content": "clicking"},
        _img_msg("desktop_screenshot", "TWO"),
        {"role": "assistant", "content": "typing"},
        _img_msg("mcp__builtin_browser__browser_take_screenshot", "THREE"),
    ]
    out = cc.prune_tool_images(msgs, keep=1)
    assert _image_tags(out) == ["THREE"]
    # Older ones became a plain text marker in place (same position, same role).
    assert out[1]["role"] == "user"
    assert out[1]["content"] == [
        {"type": "text", "text": "[image from desktop_screenshot]"},
        {"type": "text", "text": cc.EARLIER_IMAGE_OMITTED},
    ]
    assert out[1]["metadata"] == msgs[1]["metadata"]
    # Input list untouched (the loop keeps its own copy).
    assert _image_tags(msgs) == ["ONE", "TWO", "THREE"]


def test_keep_two():
    msgs = [_img_msg("t", "A"), _img_msg("t", "B"), _img_msg("t", "C")]
    assert _image_tags(cc.prune_tool_images(msgs, keep=2)) == ["B", "C"]


def test_keep_zero_drops_all_tool_images():
    msgs = [_img_msg("t", "A"), _img_msg("t", "B")]
    assert _image_tags(cc.prune_tool_images(msgs, keep=0)) == []


def test_negative_keep_means_unlimited():
    msgs = [_img_msg("t", "A"), _img_msg("t", "B")]
    assert cc.prune_tool_images(msgs, keep=-1) is msgs


def test_user_uploads_are_never_pruned():
    msgs = [_user_upload("U1"), _img_msg("t", "A"), _user_upload("U2"), _img_msg("t", "B")]
    assert _image_tags(cc.prune_tool_images(msgs, keep=1)) == ["U1", "U2", "B"]


def test_nothing_to_prune_returns_same_object():
    msgs = [{"role": "user", "content": "hi"}, _img_msg("t", "A")]
    assert cc.prune_tool_images(msgs, keep=1) is msgs


# ── trim_for_context integration ───────────────────────────────────────────

def test_trim_for_context_prunes_old_tool_images(monkeypatch):
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: 1 if key in ("agent_keep_images", "agent_keep_images_batch") else default, raising=False)
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "take screenshots"},
        _img_msg("desktop_screenshot", "ONE"),
        {"role": "assistant", "content": "ok"},
        _img_msg("desktop_screenshot", "TWO"),
        {"role": "user", "content": "now?"},
    ]
    # Generous budget: nothing else would be trimmed.
    out = cc.trim_for_context(msgs, 100000, reserve_tokens=10)
    assert _image_tags(out) == ["TWO"]
    marker_cost = int(len(cc.EARLIER_IMAGE_OMITTED) * 0.3)
    assert estimate_tokens(out) == estimate_tokens(msgs) - IMAGE_BLOCK_TOKENS + marker_cost


def test_trim_for_context_honours_keep_setting(monkeypatch):
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: 3 if key == "agent_keep_images" else default, raising=False)
    msgs = [_img_msg("t", "A"), _img_msg("t", "B"), {"role": "user", "content": "x"}]
    out = cc.trim_for_context(msgs, 100000, reserve_tokens=10)
    assert _image_tags(out) == ["A", "B"]


def test_trim_for_context_setting_failure_is_safe(monkeypatch):
    def _boom(key, default=None):
        raise RuntimeError("no settings here")
    monkeypatch.setattr(cc, "get_setting", _boom, raising=False)
    msgs = [_img_msg("t", "A"), _img_msg("t", "B"), {"role": "user", "content": "x"}]
    out = cc.trim_for_context(msgs, 100000, reserve_tokens=10)
    assert _image_tags(out) == ["A", "B"]  # defaults: keep=1, dropped 4 at a time on a 100k window


# ── batches: the dropped set only changes every `batch` images ─────────────

def test_batches_keep_the_prefix_steady():
    msgs = [{"role": "user", "content": "go"}]
    seen = []
    for n in range(1, 10):
        msgs = msgs + [_img_msg("t", f"I{n}")]
        seen.append(_image_tags(cc.prune_tool_images(msgs, keep=1, batch=4)))
    assert seen[0] == ["I1"] and seen[3] == ["I1", "I2", "I3", "I4"]
    assert seen[4] == ["I5"] and seen[7] == ["I5", "I6", "I7", "I8"] and seen[8] == ["I9"]


def test_small_windows_still_drop_one_by_one(monkeypatch):
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: default, raising=False)
    assert cc.keep_images_batch_setting(8192) == 1
    assert cc.keep_images_batch_setting(235008) == cc.DEFAULT_KEEP_IMAGES_BATCH
    msgs = [_img_msg("t", "A"), _img_msg("t", "B"), {"role": "user", "content": "x"}]
    assert _image_tags(cc.trim_for_context(msgs, 200000, reserve_tokens=10)) == ["A", "B"]


# ── content pictures vs screen views ──────────────────────────────────────

def test_content_images_have_their_own_budget():
    msgs = [_img_msg("read_file", f"DOC{i}") for i in range(6)] + [
        _img_msg("desktop_screenshot", "S1"), _img_msg("desktop_screenshot", "S2")]
    out = cc.prune_tool_images(msgs, keep=1, keep_content=4)
    assert _image_tags(out) == ["DOC2", "DOC3", "DOC4", "DOC5", "S2"]
    # A dropped scan says how to recover what it showed; a dropped screen view keeps the short marker.
    assert out[0]["content"][-1] == {"type": "text", "text": cc.EARLIER_CONTENT_IMAGE_OMITTED}
    assert out[6]["content"][-1] == {"type": "text", "text": cc.EARLIER_IMAGE_OMITTED}


def test_content_budget_unset_keeps_the_single_budget():
    msgs = [_img_msg("read_file", "A"), _img_msg("read_file", "B")]
    assert _image_tags(cc.prune_tool_images(msgs, keep=1)) == ["B"]


def test_content_budget_minus_one_keeps_every_content_image():
    msgs = [_img_msg("read_file", f"D{i}") for i in range(30)] + [_img_msg("browser_take_screenshot", "V1"),
                                                                   _img_msg("browser_take_screenshot", "V2")]
    assert _image_tags(cc.prune_tool_images(msgs, keep=1, keep_content=-1)) == [f"D{i}" for i in range(30)] + ["V2"]


def test_content_budget_follows_the_window(monkeypatch):
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: default)
    assert cc.keep_content_images_setting(1_000_000) == cc.DEFAULT_KEEP_CONTENT_IMAGES
    assert cc.keep_content_images_setting(32_768) == cc.KEEP_CONTENT_IMAGES_SMALL
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: 7 if key == "agent_keep_content_images" else default)
    assert cc.keep_content_images_setting(1_000_000) == 7


def test_trim_keeps_a_folder_of_scans_on_a_long_context(monkeypatch):
    monkeypatch.setattr(cc, "get_setting", lambda key, default=None: default)
    msgs = [{"role": "system", "content": "sys"}] + [_img_msg("read_file", f"P{i}") for i in range(10)]
    out = cc.trim_for_context(msgs, 1_000_000)
    assert _image_tags(out) == [f"P{i}" for i in range(10)]


def test_picture_label_names_the_file():
    from src import agent_loop as al
    assert al._tool_image_subject("/app/documents/a.jpg") == "/app/documents/a.jpg"
    assert al._tool_image_subject('{"path": "/tmp/x.png", "page": 2}') == "/tmp/x.png"
    assert al._tool_image_subject("{}") == ""
    assert al._tool_image_subject("line1\nline2") == ""
