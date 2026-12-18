"""Compare a single-line write_file with local OCR of earlier read_file images.

OCR is a second reading, never an answer key. A disagreement can be worth
checking against the original. It cannot justify changing a file on its own.
Shell redirects, partial edits and desktop screenshots are outside this check.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

_TRANSFORM = re.compile(
    r"\b(?:normaliz\w*|normalis\w*|reformat\w*|formatting|reformatea\w*|translate\w*|traduc\w*|"
    r"(?:remove|strip|without|quita\w*|elimina\w*|sin)\s+(?:punctuation|hyphens?|dashes|signos|guiones|puntuación)|"
    r"(?:in|to|as)\s+(?:upper[ -]?case|lower[ -]?case|title case)|case[ -]insensitive|"
    r"(?:a|en)\s+(?:may[uú]sculas?|min[uú]sculas?))\b", re.I)
_MAX_READINGS = 256
_MAX_NATIVE_IMAGES = 16
_MIN_SCORE = 0.9


def _line(text: str) -> tuple[str, str] | None:
    if not isinstance(text, str) or len(text) > 256:
        return None
    text = unicodedata.normalize("NFC", text.strip())
    if not text.isprintable():
        return None
    # Keep spaces and symbols. Only punctuation and case can differ.
    key = "".join(c for c in text if not unicodedata.category(c).startswith("P")).lower()
    if sum(c.isalnum() for c in key) < 6:
        return None
    return key, text


class ImageTextEvidence:
    """Request-local, bounded and never serialized into the ledger or the audit."""

    def __init__(self, request: str):
        # A near-identical whole line is the signal, regardless of how the user asked.
        self._active = not _TRANSFORM.search(request)
        self._seen: set[bytes] = set()
        self._lines: dict[str, str | None] = {}
        self._disagreement: tuple[int, str] | None = None

    def _abstain(self) -> None:
        # Forgetting a competing reading could turn a tie into apparent agreement.
        self._active = False
        self._lines.clear()
        self._disagreement = None

    def observe_native(self, result: dict) -> None:
        """One independent local pass per distinct image, without retaining its bytes."""
        if not self._active:
            return
        from src.screen_ocr import ocr_result_lines
        from src.tool_images import normalize_result_images

        images = normalize_result_images(result)
        if not images:
            return
        data = images[0]["data"]
        if len(data) > 16 * 1024 * 1024:
            self._abstain()
            return
        digest = hashlib.sha256(data.encode("ascii")).digest()
        if digest in self._seen:
            return
        if len(self._seen) >= _MAX_NATIVE_IMAGES:
            self._abstain()
            return
        self._seen.add(digest)
        self.observe(ocr_result_lines(result, max_pixels=4096 * 4096))

    def observe(self, lines: list[dict[str, Any]]) -> None:
        if not self._active:
            return
        for line in lines:
            pair = _line(line.get("text", ""))
            if not pair:
                continue
            key, text = pair
            if key not in self._lines and len(self._lines) >= _MAX_READINGS:
                self._abstain()
                return
            score = line.get("score")
            if (self._lines.get(key, text) != text or type(score) not in (int, float)
                    or not _MIN_SCORE <= score <= 1):
                self._lines[key] = None
            else:
                self._lines[key] = text

    def written(self, event: dict, content: str) -> None:
        if not self._lines or not event or not event.get("ok") or event.get("tool") != "write_file":
            return
        self._disagreement = None
        if not isinstance(content, str) or len(content) > 4096:
            return
        from src.tool_execution import _build_mcp_args

        try:
            args = _build_mcp_args("write_file", content)
        except (ValueError, RecursionError):
            return
        pair = _line(args.get("content", ""))
        if pair and args.get("path"):
            key, text = pair
            reading = self._lines.get(key)
            if reading and reading != text and event.get("epoch") is not None:
                self._disagreement = event["epoch"], key

    def audit_addendum(self, epoch: int) -> str:
        if not self._disagreement:
            return ""
        written_at, key = self._disagreement
        if written_at != epoch or not self._lines.get(key):
            return ""
        return ("\n- The last file write differs in case or punctuation from a line read by local OCR. "
                "OCR can be wrong. Check the original image independently before deciding whether to "
                "change the transcription. Reading back the destination only confirms what was saved.")
