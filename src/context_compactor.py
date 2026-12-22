"""
context_compactor.py

Auto-compacts conversation history when approaching context window limits.
Summarizes older messages via the same LLM, preserving key context.
"""

import hashlib
import json
import logging
import re
import time
import uuid
from bisect import bisect_left
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Dict, List, Optional, Tuple

from src.model_context import get_context_length, estimate_tokens, warm_context_length
from src.token_calibration import estimate_tokens_for
from src.llm_core import llm_call_async
from src.endpoint_resolver import resolve_endpoint
from src.settings import get_setting
from src.contracts.base import now_iso
from src.contracts.tool import EvidenceLocator, EvidenceRef
from core.models import ChatMessage

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tool images (FAUSTUS)
#
# A tool result that carries a picture (an MCP browser screenshot, the builtin
# desktop_screenshot) reaches the model as a synthetic user message whose
# metadata.source is "tool result: <tool>" (see `_tool_image_messages` in
# src/agent_loop.py). A desktop-driving run takes one every round, and each is
# ~1200 tokens the model only needs while it is the CURRENT view of the
# screen. So the prompt keeps the last `agent_keep_images` of them and turns
# the older ones into a one-line text marker, in place, so the round structure
# (assistant / tool / image) is untouched. Images the user attached are never
# pruned — they are the user's own words.
# ---------------------------------------------------------------------------

TOOL_IMAGE_SOURCE_PREFIX = "tool result: "
EARLIER_IMAGE_OMITTED = "[earlier image omitted]"
DEFAULT_KEEP_IMAGES = 1
#: A picture the agent opened on purpose (a scanned invoice, a chart, a photo
#: read with read_file) is content, not a passing view of a screen. Keeping
#: only the newest one made a run over a folder of scans forget each page as
#: soon as it opened the next, and re-open all of them in a cycle until the
#: step cap (live, a seventeen-document run of 15-12: 150 rounds, 140 of them
#: re-reads, nothing delivered). Content images get their own, larger budget.
DEFAULT_KEEP_CONTENT_IMAGES = 24
#: Below this window a content image keeps the screen-view budget's spirit.
KEEP_CONTENT_IMAGES_SMALL_CONTEXT = 131072
KEEP_CONTENT_IMAGES_SMALL = 4
EARLIER_CONTENT_IMAGE_OMITTED = (
    "[earlier image omitted to save context: use what you already noted from it; "
    "open it again only for a detail you did not note]"
)
#: Tools whose pictures are views of a screen or a page that the next one replaces.
_VIEW_IMAGE_TOOL_MARKERS = ("screenshot", "desktop_", "browser", "screen", "computer")


def _is_tool_image_message(msg: Any) -> bool:
    if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
        return False
    metadata = msg.get("metadata")
    if not isinstance(metadata, dict):
        return False
    source = metadata.get("source")
    if not isinstance(source, str) or not source.startswith(TOOL_IMAGE_SOURCE_PREFIX):
        return False
    return any(
        isinstance(block, dict) and block.get("type") in ("image_url", "image", "input_image")
        for block in msg["content"]
    )


def _tool_image_tool(msg: Dict) -> str:
    source = str((msg.get("metadata") or {}).get("source") or "")
    return source[len(TOOL_IMAGE_SOURCE_PREFIX):] if source.startswith(TOOL_IMAGE_SOURCE_PREFIX) else source


def is_view_image_message(msg: Dict) -> bool:
    """True for a tool picture of a screen or page (replaced by the next one), False for content the agent opened."""
    tool = _tool_image_tool(msg).lower()
    return any(marker in tool for marker in _VIEW_IMAGE_TOOL_MARKERS)


def _without_image_blocks(msg: Dict, marker: str = EARLIER_IMAGE_OMITTED) -> Dict:
    out = dict(msg)
    new_content: List[Dict] = []
    replaced = False
    for block in msg["content"]:
        if isinstance(block, dict) and block.get("type") in ("image_url", "image", "input_image"):
            if not replaced:
                new_content.append({"type": "text", "text": marker})
                replaced = True
            continue
        new_content.append(block)
    out["content"] = new_content
    return out


def keep_images_setting() -> int:
    """`agent_keep_images`: how many tool images stay in the prompt (-1 = all)."""
    try:
        return int(get_setting("agent_keep_images", DEFAULT_KEEP_IMAGES))
    except Exception:  # noqa: BLE001 - settings unavailable / malformed
        return DEFAULT_KEEP_IMAGES


#: Tool images are dropped in batches of this many on a model with a large
#: window, not one by one (`agent_keep_images_batch`).
DEFAULT_KEEP_IMAGES_BATCH = 4
#: Below this window every extra image matters more than the prompt cache.
KEEP_IMAGES_BATCH_MIN_CONTEXT = 32768


def keep_content_images_setting(context_length: int = 0) -> int:
    """`agent_keep_content_images`: how many pictures the agent opened itself stay (-1 = all).

    The default follows the window: a model that holds a long context keeps a
    folder's worth of scans, a small one only a few."""
    default = DEFAULT_KEEP_CONTENT_IMAGES
    if context_length and context_length < KEEP_CONTENT_IMAGES_SMALL_CONTEXT:
        default = KEEP_CONTENT_IMAGES_SMALL
    try:
        value = get_setting("agent_keep_content_images", 0)
        return default if value in (None, 0, "0", "") else int(value)
    except Exception:  # noqa: BLE001 - settings unavailable / malformed
        return default


def keep_images_batch_setting(context_length: int = 0) -> int:
    """`agent_keep_images_batch`, or 1 on a model whose window is small."""
    if context_length and context_length < KEEP_IMAGES_BATCH_MIN_CONTEXT:
        return 1
    try:
        return max(1, min(int(get_setting("agent_keep_images_batch", DEFAULT_KEEP_IMAGES_BATCH)), 32))
    except Exception:  # noqa: BLE001 - settings unavailable / malformed
        return DEFAULT_KEEP_IMAGES_BATCH


def prune_tool_images(messages: List[Dict], keep: int = DEFAULT_KEEP_IMAGES, batch: int = 1,
                      keep_content: Optional[int] = None) -> List[Dict]:
    """Keep only the LAST `keep` tool-sourced image messages; older ones get
    their image blocks replaced by ``EARLIER_IMAGE_OMITTED``.

    With ``batch`` > 1 the older images go ``batch`` at a time: up to
    ``keep + batch - 1`` stay, and the set that is dropped only changes when
    the count crosses the next multiple. Dropping the previous image on
    every new one rewrote an earlier message each round, and a server's
    prompt cache then re-read everything after it (live on the exam, 26-09).

    Returns the very same list object when nothing changes (callers rely on
    identity to mean "untouched"); otherwise a new list with copied rows for
    the pruned messages only. `keep < 0` disables pruning.

    With ``keep_content`` set, pictures the agent opened itself (not screen
    or page views, see `is_view_image_message`) are counted on their own
    against that budget and, when dropped, say so in a marker that tells the
    model to rely on what it noted instead of reopening them.
    """
    if not messages:
        return messages
    step = max(1, int(batch or 1))
    tool_images = [i for i, m in enumerate(messages) if _is_tool_image_message(m)]
    if keep_content is None:
        groups = [(tool_images, keep, EARLIER_IMAGE_OMITTED)]
    else:
        views = [i for i in tool_images if is_view_image_message(messages[i])]
        content = [i for i in tool_images if not is_view_image_message(messages[i])]
        groups = [(views, keep, EARLIER_IMAGE_OMITTED), (content, keep_content, EARLIER_CONTENT_IMAGE_OMITTED)]
    to_prune: List[Tuple[int, str]] = []
    for indices, limit, marker in groups:
        if limit < 0:
            continue
        excess = max(0, len(indices) - limit)
        to_prune += [(i, marker) for i in indices[: (excess // step) * step]]
    if not to_prune:
        return messages
    out = list(messages)
    for i, marker in to_prune:
        out[i] = _without_image_blocks(out[i], marker)
    return out


def _content_as_text(content: Any) -> str:
    """Flatten a message's content to plain text.

    Handles the three shapes that flow through history: a plain string, a
    multimodal list of content blocks (vision/image attachments), and None
    (assistant turns that carried only native tool_calls persist content as
    None). Returns "" for anything without text so callers can safely slice
    the result.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            b.get("text", "") for b in content
            if isinstance(b, dict) and b.get("text")
        )
    return ""


# ---------------------------------------------------------------------------
# History correspondence
#
# The prompt sent to the model is NOT ``session.history`` with the system
# messages in front.  routes/chat_helpers.py builds it as
# ``preface + session.get_context_messages()``, and:
#   * the preface contributes system messages *and* user-role blocks — memory,
#     RAG and web context are ``role: "user"`` untrusted-context messages
#     (src/prompt_security.py), so counting system messages does not describe
#     the offset;
#   * a date/time context message is spliced in just before the last turn;
#   * ``get_context_messages()`` filters slash-command chatter out of the
#     history, so history positions and prompt positions drift apart.
#
# No arithmetic on indices can map a position in the prompt back to a row of
# the durable transcript.  Instead the prompt builder stamps every message that
# actually came from the history with its real history index, and compaction
# covers a row with the summary only when it carries that stamp *and* still
# matches the row it names.  Covered rows are never deleted: they stay in the
# chat and stop being sent (core/message_folds.py).
# ---------------------------------------------------------------------------

HISTORY_INDEX_KEY = "_history_index"

# Marker left on a message the trimmer shortened, carrying a fingerprint of the
# text it was made from.  It lets callers recognise a shortened rendering as the
# same message instead of comparing text (see ``message_is_truncation_of``).
TRUNCATED_ORIGINAL_KEY = "_truncated_original"


def _text_fingerprint(text: Any) -> str:
    """Stable fingerprint of a piece of message text."""
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()


def _row_fingerprint(role: Any, content: Any) -> str:
    """Stable identity for one history row (role + length + flattened text)."""
    text = _content_as_text(content)
    return _text_fingerprint(f"{role}\x00{len(text)}\x00{text}")


def annotate_history_positions(session, context_messages: List[Dict]) -> int:
    """Stamp prompt messages with the history row each one came from.

    ``context_messages`` is what ``Session.get_context_messages()`` returned:
    by construction an order-preserving subsequence of ``session.history``
    (the filter drops rows, it never reorders them or rewrites role/content).
    Align the two greedily; if the alignment cannot consume every context
    message that assumption no longer holds, so stamp nothing and let
    compaction fall back to "summarize the prompt, touch no history".

    Returns the number of messages stamped (0 when no mapping could be proved).
    """
    history = getattr(session, "history", None)
    if not isinstance(history, list) or not history or not context_messages:
        return 0

    from core.message_folds import folded_rows
    folded = folded_rows(history)
    pairs: List[Tuple[Dict, int]] = []
    cursor = 0
    for msg in context_messages:
        if not isinstance(msg, dict):
            return 0
        role = msg.get("role")
        content = msg.get("content")
        while cursor < len(history):
            if cursor in folded:
                # "ok" said again today is not the "ok" a summary covers.
                cursor += 1
                continue
            entry = history[cursor]
            if getattr(entry, "role", None) == role and getattr(entry, "content", None) == content:
                break
            cursor += 1
        if cursor >= len(history):
            return 0
        pairs.append((msg, cursor))
        cursor += 1

    for msg, index in pairs:
        msg[HISTORY_INDEX_KEY] = index
    return len(pairs)


def _history_targets(older: List[Dict], kept: List[Dict]) -> List[Dict[str, Any]]:
    """Rows the summary stands for: summarized AND no longer in the prompt.

    Built from the stamps only — never from index arithmetic — and explicitly
    minus every row still present in the prompt we are about to send.
    """
    kept_indices = {
        m.get(HISTORY_INDEX_KEY)
        for m in kept
        if isinstance(m, dict) and isinstance(m.get(HISTORY_INDEX_KEY), int)
    }
    targets: Dict[int, Dict[str, Any]] = {}
    for msg in older:
        if not isinstance(msg, dict):
            continue
        index = msg.get(HISTORY_INDEX_KEY)
        if not isinstance(index, int) or index in kept_indices:
            continue
        targets[index] = {
            "index": index,
            "fingerprint": _row_fingerprint(msg.get("role"), msg.get("content")),
        }
    return [targets[i] for i in sorted(targets)]


COMPACT_THRESHOLD = 0.85  # Trigger compaction at 85% of context window
SUMMARY_MAX_TOKENS = 1024
SMALL_CONTEXT_LIMIT = 8192  # Models with context <= this get aggressive trimming

# Mid-turn pressure (overnight / long agent loops). Soft ceiling is lower than
# COMPACT_THRESHOLD so local prefills do not crawl near the hard window.
DEFAULT_MIDTURN_COMPACT_PCT = 0.70
DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS = 6
DEFAULT_MIDTURN_SPILL_CHARS = 8000
OVERFLOW_STUB_HEAD_CHARS = 400
_OVERFLOW_ID_RE = re.compile(r"\[overflow id=([0-9a-f]{64})\b")

# PENDIENTES §90 (20-09): keep_tool_rounds was a flat 6 regardless of the
# model's real window, so a 200K-context model still spilled everything but
# its last 6 tool rounds into overflow stubs — often ~13-15K tokens of live
# history — and the model burned rounds re-running tools (re-locating the
# workspace root, re-listing a directory) to reacquire data that was still
# comfortably within its actual budget. DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS was
# tuned for small local-context models around this baseline window.
MIDTURN_KEEP_ROUNDS_BASE_CONTEXT = 32_000
# Upper bound so a 1M+ context model does not keep an unbounded number of
# rounds verbatim; a round-count cap, kept conservative on purpose since the
# token-budget ceiling (COMPACT_THRESHOLD / soft_pct) still governs when
# pressure kicks in at all.
MIDTURN_KEEP_ROUNDS_HARD_MAX = 24


def scale_keep_tool_rounds(
    configured: int,
    context_length: int,
    *,
    default: int = DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS,
    base_context: int = MIDTURN_KEEP_ROUNDS_BASE_CONTEXT,
    hard_max: int = MIDTURN_KEEP_ROUNDS_HARD_MAX,
) -> int:
    """Scale how many recent tool rounds stay verbatim with the model's window.

    Only the DEFAULT value scales — an operator's explicit
    ``agent_midturn_keep_tool_rounds`` (anything other than the default) is
    honoured exactly, same contract as ``compute_input_token_budget``. A
    small-context model (window <= ``base_context``) is completely
    unaffected: it keeps exactly ``default`` rounds, as before.
    """
    try:
        configured = int(configured or 0) or default
    except (TypeError, ValueError):
        configured = default
    try:
        context_length = int(context_length or 0)
    except (TypeError, ValueError):
        context_length = 0
    if configured != default:
        return max(0, configured)
    if context_length <= base_context:
        return default
    scale = context_length / base_context
    return min(int(default * scale), hard_max)

# Cursor-style self-summarization prompt — produces structured, dense summaries
SELF_SUMMARY_SYSTEM_PROMPT = """You are summarizing a conversation to preserve context after compaction. Produce a structured summary that lets the conversation continue seamlessly.

Use this format:

## Conversation Summary
**Turns summarized:** {count}  |  **Compactions so far:** {n}

### User Goal
One sentence describing what the user is trying to accomplish.

### What Was Done
- Bullet points of completed actions, decisions made, and key outputs
- Include specific file paths, function names, variable names, URLs, and config values
- Note any errors encountered and how they were resolved

### Current State
What is the system/code/task state right now? What was the last thing discussed?

### Pending / Next Steps
- What remains to be done
- Any open questions or blockers

### Key Context
- Important constraints, preferences, or decisions that must not be forgotten
- Specific values: model names, ports, paths, credentials references, versions

Keep the summary under 1000 tokens. Be dense — every token should carry information. Do not include pleasantries or meta-commentary."""


def normalize_compaction_summary(summary: str) -> str:
    """Remove redundant leading title text before adding our wrapper."""
    text = (summary or "").strip()
    text = re.sub(r"^(?:#{1,3}\s*)?Conversation Summary\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\*\*Conversation Summary\*\*\s*", "", text, flags=re.IGNORECASE)
    return text.lstrip()


# Extractive compaction (radar #309): the older half is folded by quoting and
# cutting, never by asking a model to rewrite it. Each row keeps its role and
# its opening; user turns keep the most (they hold the task and the
# constraints), tool results the least. No model call, so it costs nothing,
# works when the summarizer is down or blocked by the privacy profile, and a
# second pass never summarizes a summary.
_EXTRACT_ROW_CHARS = {"user": 500, "assistant": 260, "tool": 140}
_EXTRACT_TOTAL_CHARS = SUMMARY_MAX_TOKENS * 4


def compaction_summary_mode() -> str:
    try:
        mode = str(get_setting("compaction_summary_mode") or "model").strip().lower()
    except Exception:  # noqa: BLE001 - a broken settings read keeps the default
        mode = "model"
    return mode if mode in ("model", "extract") else "model"


def extractive_digest(rows: List[Dict[str, Any]], *, max_chars: int = _EXTRACT_TOTAL_CHARS) -> str:
    """One line per row, cut to a per-role budget; when the whole digest is
    still over ``max_chars`` the middle rows go first (the opening states the
    task, the end is what led to the kept half)."""
    lines: List[str] = []
    for row in rows or []:
        role = str(row.get("role") or "user")
        text = re.sub(r"\s+", " ", _content_as_text(row.get("content"))).strip()
        calls = _tool_call_names(row) if role == "assistant" else []
        if not text and not calls:
            continue
        cap = _EXTRACT_ROW_CHARS.get(role, 200)
        if len(text) > cap:
            text = text[: cap - 1].rstrip() + "…"
        label = role.upper()
        if role == "tool" and row.get("name"):
            label = f"TOOL {row.get('name')}"
        if calls:
            text = (text + " " if text else "") + "[called " + ", ".join(calls[:6]) + "]"
        lines.append(f"- {label}: {text}")
    if sum(len(l) + 1 for l in lines) <= max_chars:
        return "\n".join(lines)
    head, tail = lines[:4], lines[4:]
    budget = max_chars - sum(len(l) + 1 for l in head) - 40
    kept: List[str] = []
    for line in reversed(tail):
        if budget - (len(line) + 1) < 0:
            break
        kept.insert(0, line)
        budget -= len(line) + 1
    dropped = len(tail) - len(kept)
    return "\n".join(head + [f"- … {dropped} earlier message(s) left out …"] + kept)


def _with_excerpts_if_thin(summary: str, older: List[Dict[str, Any]]) -> str:
    """The summary, with quotes of what it replaces when it says next to nothing.

    The folded messages leave the saved conversation, so a model that answers
    the request for a summary with "All right." would take a thousand messages
    with it. A long stretch told in a couple of lines keeps the quotes too.
    """
    if len(summary.strip()) >= 300 or sum(len(_content_as_text(r.get("content"))) for r in older) < 12_000:
        return summary
    from src.compaction_guard import guard_compaction_summary
    excerpts, _report = guard_compaction_summary(
        extractive_digest(older), "\n".join(_content_as_text(r.get("content")) for r in older))
    return f"{summary.strip()}\n\nQuoted excerpts of those messages:\n{excerpts}" if excerpts.strip() else summary


def _sanitize_tool_messages(msgs: List[Dict]) -> List[Dict]:
    """Repair tool-call adjacency after the history was trimmed.

    OpenAI's API requires every `role:"tool"` message to immediately follow an
    assistant message that carries `tool_calls`. Front-trimming can cut the
    assistant parent and keep its results, or cut results and keep the call.
    The repair now runs on the canonical history (src/history_projection.py):
      - a result whose call was cut is left out, with a receipt;
      - a call whose result was cut keeps its place and gets an explicit
        "result not part of this context" item instead of disappearing.
    Private keys on messages are preserved. ``llm_projection_mode`` = legacy
    restores the previous pruning.
    """
    from src import history_projection as hp
    if hp.projection_mode() == "legacy":
        return _sanitize_tool_messages_legacy(msgs)
    repaired, _receipts = hp.repair_tool_pairs(msgs)
    return repaired


def _sanitize_tool_messages_legacy(msgs: List[Dict]) -> List[Dict]:
    """Drop orphaned `tool` messages and dangling assistant `tool_calls`.

    OpenAI's API requires every `role:"tool"` message to immediately
    follow an assistant message that carries `tool_calls` (or another
    tool message in the same batch). Front-trimming the history can cut
    the assistant `tool_calls` parent while keeping its tool responses,
    which triggers: "messages with role 'tool' must be a response to a
    preceding message with 'tool_calls'". This pass repairs that:
      - drops `tool` messages with no valid preceding tool_calls
      - drops assistant `tool_calls` messages whose tool responses were
        all trimmed away (some providers reject unanswered tool_calls)
    """
    # Pass 1: drop orphan tool messages.
    cleaned: List[Dict] = []
    in_batch = False  # are we right after an assistant tool_calls (or mid-batch)?
    for m in msgs:
        role = m.get("role")
        if role == "tool":
            if in_batch:
                cleaned.append(m)
            # else: orphan — drop
            continue
        if role == "assistant" and m.get("tool_calls"):
            in_batch = True
        else:
            in_batch = False
        cleaned.append(m)

    # Pass 2: drop assistant tool_calls messages that have NO following
    # tool response (dangling) — walk backwards so we know what follows.
    out: List[Dict] = []
    for i, m in enumerate(cleaned):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            nxt = cleaned[i + 1] if i + 1 < len(cleaned) else None
            if not (nxt and nxt.get("role") == "tool"):
                # Dangling tool_calls — keep the message but strip the
                # tool_calls so it's a plain assistant turn (preserves any
                # text content the model produced alongside the calls).
                m = {k: v for k, v in m.items() if k != "tool_calls"}
                if not (m.get("content") or "").strip():
                    continue  # nothing left worth keeping
        out.append(m)
    return out


def _message_text_token_estimate(text: str) -> int:
    if not isinstance(text, str):
        return 4
    return int(len(text) * 0.3) + 4


# The three reasons a message can come back shortened. They are distinct on
# purpose: claiming "the pasted message was too large" when the message was
# perfectly reasonable and merely lost a race for room is a lie the user cannot
# check, and it made large-paste bugs look like user error.
OVERSIZED_NOTICE = (
    "\n\n[Notice: the pasted message was too large for this model's context "
    "window, so Faustus kept the beginning and end.]"
)
ROOM_NOTICE = (
    "\n\n[Notice: this message was shortened to fit the remaining context "
    "window; the beginning and end were kept.]"
)
CONTEXT_NOTICE = "\n\n[Notice: shortened to fit the model's context window.]"
_TRUNCATION_NOTICES = (OVERSIZED_NOTICE, ROOM_NOTICE, CONTEXT_NOTICE)

OMITTED_PLACEHOLDER = "[Current user message omitted: it exceeded the model context window.]"


def truncation_fragments(text: Any) -> Optional[Tuple[str, str]]:
    """Split a trimmer-shortened text back into its (head, tail) fragments.

    Returns None when the text carries no truncation notice.
    """
    if not isinstance(text, str):
        return None
    for notice in _TRUNCATION_NOTICES:
        marker = notice.strip()
        if marker and marker in text:
            head, _, tail = text.partition(marker)
            return head.strip(), tail.strip()
    return None


def truncated_text_matches(shortened: Any, original: Any) -> bool:
    """Is `shortened` a trimmed rendering of `original`?

    Text-level recovery for callers that only have the two strings: the head
    and tail the trimmer kept are a prefix and a suffix of the original, so
    both must still be found in it.
    """
    fragments = truncation_fragments(shortened)
    if not fragments:
        return False
    head, tail = fragments
    if not head:
        return False
    original_text = str(original or "")
    if head not in original_text:
        return False
    return not tail or tail in original_text


def message_is_truncation_of(message: Any, original_text: Any) -> bool:
    """Identity check: was `message` produced by shortening `original_text`?

    Reads the marker the trimmer stamps on a message it shortened, so callers
    do not have to guess from the text — a notice spliced into the middle of a
    message defeats every substring comparison.
    """
    if not isinstance(message, dict):
        return False
    marker = message.get(TRUNCATED_ORIGINAL_KEY)
    if not isinstance(marker, str) or not marker:
        return False
    text = str(original_text or "")
    return marker in (_text_fingerprint(text), _text_fingerprint(text.strip()))


def _truncate_text_to_token_budget(
    text: str,
    token_budget: int,
    notice: str = OVERSIZED_NOTICE,
    placeholder: Optional[str] = None,
) -> str:
    """Trim a too-large current user message instead of dropping it entirely."""
    if token_budget <= 32:
        return OMITTED_PLACEHOLDER if placeholder is None else placeholder

    if not isinstance(text, str):
        # This helper is typed/used as text downstream, so return an empty
        # string rather than the raw non-string (which would move the crash
        # into the caller that concatenates/measures the result).
        return ""
    # Match src.model_context.estimate_tokens' rough chars * 0.3 estimate.
    max_chars = max(200, int((token_budget - 16) / 0.3))
    if len(text) <= max_chars:
        return text

    keep_chars = max(200, max_chars - len(notice))
    head_len = max(100, int(keep_chars * 0.7))
    tail_len = max(80, keep_chars - head_len)
    return text[:head_len].rstrip() + notice + "\n\n" + text[-tail_len:].lstrip()


def _truncate_tool_call_args(msg: Dict[str, Any], token_budget: int) -> Dict[str, Any]:
    """Shrink oversized assistant ``tool_calls`` arguments to fit ``token_budget``.

    A tool-only turn persists ``content=None`` with its whole payload in
    ``tool_calls[].function.arguments`` (e.g. a large create_document body), which
    the text-content truncation can't reach — so the message could stay over
    budget and the upstream call would 400. Replace each argument string that
    overflows its share of the budget with a small valid-JSON placeholder,
    preserving ``id``/``type``/``function.name`` so tool/result pairing and
    provider validation are unaffected. Returns msg unchanged when there is
    nothing oversized.
    """
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return msg
    # Budget left after whatever content survived (estimate_tokens counts tool
    # arguments too, so measure content alone here).
    content_tokens = estimate_tokens([{"role": msg.get("role", "assistant"), "content": msg.get("content")}])
    per_call = max(16, (max(0, token_budget - content_tokens)) // len(tool_calls))
    new_calls = []
    changed = False
    for tc in tool_calls:
        fn = tc.get("function") if isinstance(tc, dict) else None
        args = fn.get("arguments") if isinstance(fn, dict) else None
        if isinstance(args, str) and int(len(args) * 0.3) > per_call:
            new_fn = dict(fn)
            new_fn["arguments"] = json.dumps({"_truncated_for_context": len(args)})
            new_tc = dict(tc)
            new_tc["function"] = new_fn
            new_calls.append(new_tc)
            changed = True
        else:
            new_calls.append(tc)
    if not changed:
        return msg
    out = dict(msg)
    out["tool_calls"] = new_calls
    return out


def _truncate_message_to_token_budget(
    msg: Dict[str, Any],
    token_budget: int,
    notice: str = OVERSIZED_NOTICE,
    placeholder: Optional[str] = None,
) -> Dict[str, Any]:
    """Return a copy of msg whose text content (and tool-call args) fit token_budget.

    When the text actually changed, the copy is stamped with a fingerprint of
    the text it came from so downstream code can recognise it as the same
    message (see ``message_is_truncation_of``).
    """
    out = dict(msg)
    content = out.get("content", "")
    original_text = _content_as_text(content)
    if isinstance(content, str):
        out["content"] = _truncate_text_to_token_budget(content, token_budget, notice, placeholder)
    elif isinstance(content, list):
        remaining = token_budget
        new_content = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                new_content.append(item)
                continue
            text = item.get("text", "")
            truncated = _truncate_text_to_token_budget(text, remaining, notice, placeholder)
            cloned = dict(item)
            cloned["text"] = truncated
            new_content.append(cloned)
            remaining -= _message_text_token_estimate(truncated)
        out["content"] = new_content
    if original_text and _content_as_text(out.get("content")) != original_text:
        out[TRUNCATED_ORIGINAL_KEY] = _text_fingerprint(original_text)
    # A tool-only turn (content=None) carries its payload in tool_calls args,
    # which the branches above can't shrink — handle it so the message can fit.
    return _truncate_tool_call_args(out, token_budget)


def _shrink_messages_to_budget(msgs: List[Dict], budget: int) -> List[Dict]:
    """Shorten `msgs` (biggest first) until together they fit `budget`."""
    out = list(msgs)
    if estimate_tokens(out) <= budget:
        return out
    order = sorted(range(len(out)), key=lambda i: estimate_tokens([out[i]]), reverse=True)
    for i in order:
        total = estimate_tokens(out)
        if total <= budget:
            break
        own = estimate_tokens([out[i]])
        out[i] = _truncate_message_to_token_budget(
            out[i],
            max(0, own - (total - budget)),
            notice=CONTEXT_NOTICE,
            placeholder="[Omitted: it did not fit the model's context window.]",
        )
    return out


def _force_within_budget(messages: List[Dict], budget: int) -> List[Dict]:
    """Absolute last resort behind ``trim_for_context``'s hard invariant.

    Every structured strategy has already run by the time this is reached; it
    exists so the function can never hand back a prompt the model would
    reject, whatever shape the input had.
    """
    out = list(messages)
    while len(out) > 1 and estimate_tokens(out) > budget:
        out.pop(0)  # the newest turn is the anchor
    if not out or estimate_tokens(out) <= budget:
        return out
    msg = dict(out[0])
    msg.pop("tool_calls", None)
    text = _content_as_text(msg.get("content"))
    msg["content"] = text[: max(0, int((budget - 8) / 0.3))]
    out = [msg]
    while out and estimate_tokens(out) > budget:
        text = out[0].get("content") or ""
        if not text:
            return []
        out = [{**out[0], "content": text[: len(text) // 2]}]
    return out


def _is_essential_system(msg: Dict) -> bool:
    """System messages that must survive trimming, whatever else is dropped.

    Two kinds qualify, for the same reason: nothing else in the prompt carries
    their content.

      * a research-spinoff primer (the seeded report that grounds a "Discuss"
        chat) — it is the conversation's whole knowledge base;
      * a compaction summary — the messages it replaced have already been
        deleted from the transcript, so dropping it loses the conversation
        outright.  It used to land in ``extra_system`` with the same priority
        as a memory or RAG blob, and the blob won.
    """
    metadata = msg.get("metadata") or {}
    if metadata.get("research_spinoff_from") or metadata.get("compacted"):
        return True
    if is_pinned_note(msg):
        return True
    content = msg.get("content")
    return isinstance(content, str) and content.lstrip().startswith("[Conversation summary")


#: `metadata` flags of the runtime notes the loop adds once, at the start of a
#: turn, that nothing else in the prompt repeats: the contract criteria start
#: note (src/contract_criteria.py NOTE_META), the active-plan note, and studio lessons.
PINNED_NOTE_KEYS = ("contract_criteria", "plan_note", "studio_tutor_lessons")


def is_pinned_note(msg: Dict) -> bool:
    """A runtime note that trimming must keep, in whatever role it travels."""
    metadata = msg.get("metadata") if isinstance(msg, dict) else None
    return isinstance(metadata, dict) and any(metadata.get(k) for k in PINNED_NOTE_KEYS)


def _trim_around_pinned(messages: List[Dict], context_length: int, reserve_tokens: int,
                        preserve_current_request: bool) -> Optional[List[Dict]]:
    """`trim_for_context` for a list that holds pinned notes: they are taken
    out, their cost is reserved, the rest is trimmed as usual, and each note
    goes back in front of the message it preceded (or, if that one is gone,
    in front of the first conversation message left). None when there are no
    pinned notes."""
    pinned = [(i, m) for i, m in enumerate(messages) if is_pinned_note(m) and m.get("role") != "system"]
    if not pinned:
        return None
    rest = [m for m in messages if not any(m is p for _, p in pinned)]
    successors = []
    for idx, note in pinned:
        nxt = next((m for m in messages[idx + 1:] if not any(m is p for _, p in pinned)), None)
        successors.append((note, nxt))
    reserve = reserve_tokens + estimate_tokens([n for _, n in pinned])
    trimmed = trim_for_context(rest, context_length, reserve,
                               preserve_current_request=preserve_current_request)
    out = list(trimmed)
    for note, nxt in successors:
        pos = next((k for k, m in enumerate(out) if m is nxt), None)
        if pos is None:
            # The anchor was copied or dropped: put the note in front of the
            # person's current request, where it was written.
            pos = next((k for k in range(len(out) - 1, -1, -1)
                        if out[k].get("role") == "user" and not out[k].get("_harness_note")
                        and not out[k].get("_agent_injected")), None)
            if pos is None:
                pos = next((k for k, m in enumerate(out) if m.get("role") != "system"), len(out))
        out.insert(pos, note)
    return out


def _current_request_residents(messages: List[Dict]) -> List[Dict]:
    from src.context_budget import current_request_start

    systems, protected, conversation = [], [], []
    for message in messages:
        if message.get("_protected"):
            protected.append(message)
        elif message.get("role") == "system":
            systems.append(message)
        else:
            conversation.append(message)
    essential = [m for m in systems if _is_essential_system(m)]
    primary = [m for m in systems if not _is_essential_system(m)][:1]
    anchor = current_request_start(conversation)
    return (primary + essential + protected
            + [m for m in conversation[:anchor] if is_pinned_note(m)]
            + (conversation[anchor:] if anchor is not None else []))


def _fit_editing_snapshot(messages: List[Dict], residents: List[Dict], budget: int,
                          ceiling: Optional[int] = None) -> List[Dict]:
    """Shrink the editing snapshot toward `budget`. When what is left still
    does not fit `ceiling` (the room the current request may use, `budget`
    by default), the snapshot is left out: the request wins, as before the
    panel was pinned."""
    from services.hoard_copilot import fit_editing_context, is_editing_context

    if not any(is_editing_context(message) for message in residents):
        return messages
    ceiling = budget if ceiling is None else max(budget, ceiling)
    resident_cost = estimate_tokens(residents)
    remaining = budget - resident_cost
    if remaining >= 0:
        return messages
    spare = ceiling - resident_cost

    fitted = []
    for message in messages:
        if remaining < 0 and is_editing_context(message):
            cost = estimate_tokens([message])
            message = fit_editing_context(message, cost + remaining)
            saved = cost - estimate_tokens([message])
            remaining += saved
            spare += saved
            if spare < 0:
                left = estimate_tokens([message])
                remaining += left
                spare += left
                continue
        fitted.append(message)
    return fitted


def prepare_current_request_input(
    messages: List[Dict], soft_budget: int, context_length: int, *,
    output_reserve: int, tool_reserve: int, explicit: bool,
) -> tuple[List[Dict], int]:
    """Fit the active source snapshot before estimating the required input."""
    from services.hoard_copilot import is_editing_context
    from src.context_budget import current_request_input_budget

    def residents_after_image_pruning(items):
        # trim_for_context drops older tool screenshots before anything else,
        # so they are not part of what the request needs.
        pruned = prune_tool_images(items, keep_images_setting(),
                                   batch=keep_images_batch_setting(context_length),
                                   keep_content=keep_content_images_setting(context_length))
        return _current_request_residents(pruned)

    residents = residents_after_image_pruning(messages)
    if any(is_editing_context(message) for message in residents):
        available = context_length - max(0, output_reserve) - max(0, tool_reserve)
        # The snapshot shrinks toward the input budget either way. Under AUTO
        # an intact request may still use the window, so what is left of the
        # snapshot stays while it fits there; an explicit budget bounds both.
        if context_length <= 0:
            panel_cap = ceiling = soft_budget
        else:
            panel_cap = min(soft_budget, available)
            ceiling = panel_cap if explicit else available
        messages = _fit_editing_snapshot(messages, residents, panel_cap, ceiling)
        residents = residents_after_image_pruning(messages)
    allowance = current_request_input_budget(
        soft_budget, context_length, estimate_tokens(residents),
        output_reserve=output_reserve, tool_reserve=tool_reserve,
        explicit=explicit,
    )
    return messages, allowance


_SYSTEM_CUT_MARK = "\n[System prompt shortened for context limits]\n"


def _system_prompt_cut(message: Dict[str, Any], keep: int) -> Dict[str, Any]:
    """`message` with `keep` characters of its text: two thirds from the start (who the assistant is and its
    rules) and one from the end, where each turn adds what only holds for that turn."""
    text = message.get("content")
    if not isinstance(text, str) or len(text) <= keep:
        return message
    tail = keep // 3
    return {**message, "content": text[:keep - tail].rstrip() + _SYSTEM_CUT_MARK + text[-tail:].lstrip()}


def _widest_system_prompt(message: Dict[str, Any], fits) -> Dict[str, Any]:
    """The longest cut of `message` that still `fits`, never under 2000 characters."""
    if fits(message):
        return message
    low, high = 2000, len(message.get("content") or "")
    while high - low > 200:
        middle = (low + high) // 2
        if fits(_system_prompt_cut(message, middle)):
            low = middle
        else:
            high = middle
    return _system_prompt_cut(message, low)


def trim_for_context(messages: List[Dict], context_length: int, reserve_tokens: int = 512, *,
                     preserve_current_request: bool = False) -> List[Dict]:
    """Trim messages to fit within context_length.

    For small-context models, progressively strips:
    1. RAG/memory system messages (keep preset system prompt and essentials)
    2. Older conversation turns — including the recent ones, if that is what
       it takes; a protected window is a preference, not a licence to return
       an over-budget prompt
    3. Room clawed back from the resident system/document payload
    4. Only then, the current turn itself

    Hard invariant: ``estimate_tokens(trim_for_context(m, ctx, r)) <= ctx - r``.
    Callers (src/llm_core.py included) do not re-trim, so anything this returns
    is what the model is asked to accept.
    """
    budget = context_length - reserve_tokens
    # Tool images first, budget or not: only the newest screen view is worth
    # its ~1200 tokens (see `prune_tool_images`). Non-destructive — the loop's
    # own message list keeps every image; this shapes the request only.
    messages = prune_tool_images(messages, keep_images_setting(),
                                 batch=keep_images_batch_setting(context_length),
                                 keep_content=keep_content_images_setting(context_length))
    used = estimate_tokens(messages)
    if used <= budget:
        return messages

    logger.info(f"Trimming messages: {used} tokens > {budget} budget (ctx={context_length})")

    # The turn's start notes (contract criteria, active plan) are kept whole:
    # trim everything else around them.
    _around = _trim_around_pinned(messages, context_length, reserve_tokens, preserve_current_request)
    if _around is not None:
        return _around

    # The active source body and manifest are optional once the resident prompt
    # fills the allowance. Keep its guide and target before dropping history.
    if any(m.get("_protected") for m in messages):
        messages = _fit_editing_snapshot(messages, _current_request_residents(messages), budget)

    # Separate system messages from conversation.
    # Messages marked _protected (e.g. active document) are never dropped, but
    # they are counted against the budget like everything else.
    system_msgs = []
    protected_msgs = []
    convo_msgs = []
    for msg in messages:
        if msg.get("_protected"):
            protected_msgs.append(msg)
        elif msg.get("role") == "system":
            system_msgs.append(msg)
        else:
            convo_msgs.append(msg)

    # Priority: keep the first system msg (preset prompt) plus every essential
    # one (research primer, compaction summary); drop the rest (memory, RAG,
    # memo) first.
    _essential_marked = [m for m in system_msgs if _is_essential_system(m)]
    _plain = [m for m in system_msgs if not _is_essential_system(m)]
    essential_system = (_plain[:1] if _plain else []) + _essential_marked
    extra_system = _plain[1:]

    def _fits(convo, systems=None, protected=None):
        resident = essential_system if systems is None else systems
        held = protected_msgs if protected is None else protected
        return estimate_tokens(resident) + estimate_tokens(held) + estimate_tokens(convo) <= budget

    # 1. Try dropping extra system messages one by one (from the end)
    if _fits(convo_msgs):
        # Dropping extras was enough — try adding back some
        result = list(essential_system)
        for msg in extra_system:
            if _fits(convo_msgs, systems=result + [msg]):
                result.append(msg)
            else:
                break
        return _sanitize_tool_messages(result + protected_msgs + convo_msgs)

    # 2. Still too big — shorten the first system message, only as far as needed
    whole_system = None
    if essential_system and not preserve_current_request:
        sys_text = essential_system[0].get("content", "")
        if isinstance(sys_text, str) and len(sys_text) > 2000:
            whole_system = essential_system[0]
            essential_system = [_system_prompt_cut(whole_system, 2000)] + essential_system[1:]
            if _fits(convo_msgs):
                essential_system[0] = _widest_system_prompt(
                    whole_system, lambda first: _fits(convo_msgs, systems=[first] + essential_system[1:]))
                return _sanitize_tool_messages(essential_system + protected_msgs + convo_msgs)

    # 3. Still too big — drop older conversation turns BUT always keep the
    # current user turn.  Hermes-style: recent context matters more than old
    # context, so the last PROTECT_RECENT turns go last — but they do go.
    # Keeping them pinned while the total stayed over budget is what made this
    # function return prompts at ~2x the window and then "compensate" by
    # mangling the user's own message.
    PROTECT_RECENT = 10
    current_start = len(convo_msgs) - 1
    if preserve_current_request:
        from src.context_budget import current_request_start
        anchor = current_request_start(convo_msgs)
        if anchor is not None:
            current_start = anchor
    current_msg = convo_msgs[current_start:] if convo_msgs else []
    prior_convo = list(convo_msgs[:current_start]) if convo_msgs else []
    # In the middle of a turn the last message is a tool result: alone it says
    # nothing. What the person asked and the call it answers stay with it.
    whole_convo, in_a_tool_round, last = convo_msgs, False, -1
    if not preserve_current_request:
        from src.context_budget import current_request_start
        last = len(convo_msgs) - 1
        while (last >= 0 and convo_msgs[last].get("role") == "user" and not _belongs_to_tool_batch(convo_msgs[last])
               and current_request_start(convo_msgs[last:last + 1]) is None):
            last -= 1                                         # a note of the loop, not a message of the person
    if last >= 0 and _belongs_to_tool_batch(convo_msgs[last]):
        call = _before_tool_batch(convo_msgs, last)
        asked = current_request_start(convo_msgs[:call])
        in_a_tool_round = True
        current_msg = ([] if asked is None else [convo_msgs[asked]]) + convo_msgs[call:]
        prior_convo = [m for i, m in enumerate(convo_msgs[:call]) if i != asked]
    if len(prior_convo) >= PROTECT_RECENT:
        keep = PROTECT_RECENT - 1
        old_msgs = prior_convo[:-keep]
        recent_msgs = prior_convo[-keep:]
    else:
        old_msgs = prior_convo
        recent_msgs = []
    while old_msgs and not _fits(old_msgs + recent_msgs + current_msg):
        old_msgs.pop(0)
    while recent_msgs and not _fits(old_msgs + recent_msgs + current_msg):
        recent_msgs.pop(0)
    convo_msgs = old_msgs + recent_msgs + current_msg
    if in_a_tool_round:                                       # each message back where it was said
        kept = {id(m) for m in convo_msgs}
        convo_msgs = [m for m in whole_convo if id(m) in kept]
    if whole_system is not None and _fits(convo_msgs):
        # The turns that went may have left more room than the cut prompt needs.
        essential_system[0] = _widest_system_prompt(
            whole_system, lambda first: _fits(convo_msgs, systems=[first] + essential_system[1:]))

    # 4. Everything droppable is gone.  Before touching the user's own words,
    # claw back room from what is still resident (system prompt, primer,
    # summary, pinned document) — the current turn is the request itself.
    if current_msg and not _fits(convo_msgs) and not preserve_current_request:
        own_tokens = estimate_tokens(current_msg)
        if own_tokens <= budget:
            held = len(essential_system)
            resident = _shrink_messages_to_budget(
                essential_system + protected_msgs, budget - own_tokens
            )
            essential_system, protected_msgs = resident[:held], resident[held:]

    # 5. If the current message still does not fit, shrink only that message.
    # The "too large to paste" notice is reserved for a message that does not
    # fit the budget on its own merits; anything else gets an honest one.
    if current_msg and not _fits(convo_msgs):
        if preserve_current_request:
            from src.context_budget import CurrentRequestCapacityError
            raise CurrentRequestCapacityError(
                "The intact current request does not fit the prepared input allowance "
                "after history compaction (token counts are estimated)."
            )
        if in_a_tool_round:
            # The results give way before the request and the call they answer.
            results = [i for i, m in enumerate(convo_msgs) if _belongs_to_tool_batch(m)]
            rest = essential_system + protected_msgs + [m for i, m in enumerate(convo_msgs) if i not in results]
            shorter = _shrink_messages_to_budget([convo_msgs[i] for i in results], max(0, budget - estimate_tokens(rest)))
            convo_msgs = list(convo_msgs)
            for i, message in zip(results, shorter):
                convo_msgs[i] = message
    if current_msg and not _fits(convo_msgs):
        prefix = essential_system + protected_msgs + convo_msgs[:-1]
        available_for_current = budget - estimate_tokens(prefix)
        oversized = estimate_tokens(convo_msgs[-1:]) > budget
        convo_msgs = list(convo_msgs)
        convo_msgs[-1] = _truncate_message_to_token_budget(
            convo_msgs[-1],
            available_for_current,
            notice=OVERSIZED_NOTICE if oversized else ROOM_NOTICE,
        )

    result = _sanitize_tool_messages(essential_system + protected_msgs + convo_msgs)
    # 6. Hard invariant. Nothing downstream re-trims, so a prompt that is still
    # over budget here is a prompt the model is asked to reject.
    if estimate_tokens(result) > budget:
        if preserve_current_request:
            from src.context_budget import CurrentRequestCapacityError
            raise CurrentRequestCapacityError("The intact current request exceeds the estimated prepared allowance.")
        result = _sanitize_tool_messages(_force_within_budget(result, budget))
    logger.info(f"Trimmed to {estimate_tokens(result)} tokens ({len(result)} messages)")
    return result


def post_compact_reminder(session, owner: Optional[str] = None) -> Optional[Dict]:
    """A system message re-injecting what compaction tends to lose mid-session:
    the project's objectives and a pointer to its standing instructions.

    A summary is lossy by design, and the plan is the first thing it loses —
    the model then "forgets the plan mid-session". This rebuilds the standing
    context from disk right after the summary. Returns None outside a project
    (or when there is nothing to remind about), and swallows every failure:
    a broken objectives file must never break compaction.
    """
    try:
        session_id = getattr(session, "id", None)
        if session_id is None and isinstance(session, dict):
            session_id = session.get("id")
        if not session_id:
            return None
        from services.projects import project_for_session
        project = project_for_session(str(session_id), owner)
        if not project:
            return None

        parts: List[str] = []
        try:
            from services import objectives as _objectives
            obj_block = _objectives.objectives_block(
                project, cap=_objectives.MAX_REMINDER_CHARS
            )
            if obj_block:
                parts.append(obj_block)
        except Exception:  # noqa: BLE001 - best effort
            pass

        workspace = project.get("workspace") or ""
        if workspace:
            try:
                from src import project_instructions as _pinstr
                # Same gate as the system prompt itself (src/agent_loop.py): the
                # post-compact reminder re-injects these rules, so an unapproved
                # folder's file must not come back in through this door either.
                # Defaults to trusted on any failure — never blank the user's own
                # rules because a config file would not parse.
                _trusted = True
                _snapshot = None
                try:
                    from src import workspace_trust as _wtrust
                    _snapshot = _wtrust.instructions_snapshot(workspace)
                    _trusted = _snapshot.trusted
                except Exception:  # noqa: BLE001 - import-time only
                    _trusted = True
                info = (_pinstr.read_snapshot(_snapshot) if _snapshot is not None
                        else _pinstr.read(workspace) if _trusted else {})
                if info.get("text"):
                    pointer = (
                        f"The project's standing rules in {info.get('rel')} still apply "
                        "after this compaction."
                    )
                    rules = (_pinstr.block_from_snapshot(_snapshot) if _snapshot is not None
                             else _pinstr.block(workspace)).strip()
                    if rules and len(rules) <= 1500:
                        parts.append(pointer + "\n" + rules)
                    else:
                        parts.append(pointer)
                elif not _trusted:
                    note = (_pinstr.block_from_snapshot(_snapshot) if _snapshot is not None
                            else _pinstr.block(workspace, trusted=False)).strip()
                    if note:
                        parts.append(note)
            except Exception:  # noqa: BLE001 - best effort
                pass

        if not parts:
            return None
        return {
            "role": "system",
            # Marked like the summary so trim_for_context keeps it resident.
            "metadata": {"compacted": True},
            "content": "[Post-compaction reminder]\n" + "\n\n".join(parts),
        }
    except Exception as e:  # noqa: BLE001 - compaction path, never raise
        logger.debug("post_compact_reminder failed: %s", e)
        return None


async def summarize_rows(
    rows: List[Dict[str, Any]],
    *,
    endpoint_url: str,
    model: str,
    headers: Optional[Dict] = None,
    owner: Optional[str] = None,
    compaction_count: int = 0,
    timeout: int = 30,
    session_id: Optional[str] = None,
    _usage_observer=None,
) -> str:
    """Summarize a list of `{"role","content"}` rows with the self-summary
    prompt, model resolution and privacy gate `maybe_compact` has always
    used — pulled out (CONTRATO_CABLES2 F3) so `src.condense`'s manual
    condense can reuse the exact same "which endpoint, which prompt, which
    gate" instead of re-deriving it a second time. `maybe_compact` itself now
    calls this too, so both paths stay byte-identical by construction rather
    than by two implementations kept in sync by hand.

    `compaction_count` is the caller's own running count of prior
    compactions for this conversation (`maybe_compact` derives it from
    `system_msgs`; a one-off manual condense has none, so it defaults to 0)
    — it only feeds the prompt's cosmetic "Compactions so far: {n}" line.

    Raises `src.privacy_policy.PrivacyPolicyError` when the resolved
    endpoint is blocked for this owner's privacy profile, and whatever
    `llm_call_async` itself raises on a failed call. Callers decide how to
    degrade: `maybe_compact` catches both and leaves the conversation
    uncompacted (a background best-effort); `src.condense.condense` lets its
    route turn either into a flat error, since a manual condense is an
    explicit user action, not something that should fail silently.
    """
    convo_text = "\n".join(
        f"{row.get('role', 'user').upper()}: {_content_as_text(row.get('content'))[:2000]}"
        for row in rows
    )

    # Use utility model if configured, otherwise fall back to session model
    util_url, util_model, util_headers = resolve_endpoint("utility", owner=owner)
    compact_url = util_url or endpoint_url
    compact_model = util_model or model
    compact_headers = util_headers if util_url else headers

    prompt = SELF_SUMMARY_SYSTEM_PROMPT.replace(
        "{count}", str(len(rows))
    ).replace(
        "{n}", str(compaction_count + 1)
    )
    summary_messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": convo_text},
    ]

    # SEC-04/QA-29: the compaction summarizer ships these rows to whatever
    # endpoint `compact_url` resolves to (the Utility model, or the session
    # model as a fallback) — under a local-only privacy profile that must be
    # gated exactly like a reranker or embedding call, not left to whichever
    # endpoint the user happened to configure. A `PrivacyPolicyError` here is
    # a real block and propagates; any OTHER failure of the check itself
    # must not block a summary the policy never actually forbade.
    try:
        from src.privacy_policy import assert_outbound, PrivacyPolicyError
        assert_outbound("context_compactor", compact_url, owner=owner)
    except PrivacyPolicyError:
        raise
    except Exception as e:  # noqa: BLE001 - a broken policy check must not break compaction
        logger.debug(f"privacy_policy check unavailable for compaction ({e}); proceeding")

    try:
        from src.llm_trace import call_phase
        with call_phase("compaction"):
            summary = await llm_call_async(
                compact_url,
                compact_model,
                summary_messages,
                temperature=0.2,
                max_tokens=SUMMARY_MAX_TOKENS,
                headers=compact_headers,
                timeout=timeout,
                session_id=session_id,
                _usage_observer=_usage_observer,
            )
    except Exception as e:
        logger.error(f"Compaction summary failed: {e}")
        raise
    # The summary is stored as a system message: an injection copied from a
    # tool result, or an order the summarizer made up, must not gain that
    # authority (src/compaction_guard.py).
    from src.compaction_guard import guard_compaction_summary
    guarded, _report = guard_compaction_summary(normalize_compaction_summary(summary), convo_text)
    return guarded


def _belongs_to_tool_batch(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    return row.get("role") == "tool" or (
        row.get("role") == "user" and str(meta.get("source") or "").startswith(TOOL_IMAGE_SOURCE_PREFIX)
    )


def _before_tool_batch(rows: List[Dict], cut: int) -> int:
    """Keep a parallel call and all its consecutive results on the same side."""
    while cut > 0 and _belongs_to_tool_batch(rows[cut]):
        cut -= 1
    return cut


async def maybe_compact(
    session,
    endpoint_url: str,
    model: str,
    messages: List[Dict],
    headers: Optional[Dict] = None,
    owner: Optional[str] = None,
    *,
    persist: bool = True,
    compaction_state: Optional[Dict[str, Any]] = None,
    _usage_observer=None,
    force: bool = False,
) -> tuple:
    """Check context usage and compact if above threshold.

    ``force`` skips the threshold check: the provider itself just refused the
    request as too long, so the window the model really has is smaller than
    the one we believed.

    Returns (messages, context_length, was_compacted).
    """
    started = time.perf_counter()
    source = messages
    context_length = await warm_context_length(endpoint_url, model, get_context_length)
    messages = refresh_compaction_approvals(source)
    # Calibrated: `model` is known here, so the compaction-threshold gate
    # uses this model's real chars->tokens ratio instead of the generic
    # chars*0.3 guess (src/token_calibration.py).
    used = estimate_tokens_for(messages, model)
    pct = (used / context_length) * 100 if context_length else 0

    if pct < COMPACT_THRESHOLD * 100 and not force:
        return messages, context_length, False

    logger.info(
        f"Context at {pct:.1f}% ({used}/{context_length} tokens) — compacting"
    )

    # Split into system preface and conversation
    system_msgs = []
    convo_msgs = []
    # The pinned start notes (contract criteria, active plan) are user-role
    # messages, but folding them into the summary would lose the very text
    # the run is judged on: they are set aside like the system preface and
    # put back, in order, right before the kept half.
    pinned_msgs = []
    for msg in messages:
        if msg.get("role") == "system":
            system_msgs.append(msg)
        elif is_pinned_note(msg):
            pinned_msgs.append(msg)
        else:
            convo_msgs.append(msg)

    if len(convo_msgs) < 4:
        return messages, context_length, False

    # Split conversation: summarize older half, keep recent half
    split_point = _before_tool_batch(convo_msgs, len(convo_msgs) // 2)
    if not split_point:
        return messages, context_length, False
    older = convo_msgs[:split_point]
    recent = convo_msgs[split_point:]

    # Approval refresh builds a separate list but shares message objects.
    # A shallow copy misses in-place edits while the summarizer is running.
    before = tuple(_text_fingerprint(row) for row in source)

    # Count prior compactions from existing summary messages
    compaction_count = sum(
        1 for m in system_msgs
        if "[Conversation summary" in m.get("content", "")
    )

    # Same prompt, model resolution, privacy gate and LLM call `condense`
    # (CONTRATO_CABLES2 F3) now reuses — see `summarize_rows`'s own
    # docstring for why this was pulled out. Both failure modes it can raise
    # degrade this background best-effort compaction the same way the
    # inline version always did: keep the conversation intact, report
    # `was_compacted=False`, and let `trim_for_context` handle length.
    if compaction_summary_mode() == "extract":
        from src.compaction_guard import guard_compaction_summary
        kept_receipts: List[Dict[str, Any]] = []
        verbatim = ""
        try:
            from src import decision_forks
            if decision_forks.fork_enabled(decision_forks.FORK_COMPACTION):
                # The last messages are pinned: the fold never reaches them.
                pinned = len(convo_msgs) - decision_forks.PINNED_TAIL_MESSAGES
                if 2 <= pinned < split_point:
                    split_point = _before_tool_batch(convo_msgs, pinned)
                    if not split_point:
                        return messages, context_length, False
                    older = convo_msgs[:split_point]
                    recent = convo_msgs[split_point:]
                goal = next((_content_as_text(m.get("content")) for m in reversed(older + recent)
                             if m.get("role") == "user"), "")
                _trace, _restore = decision_forks.begin_turn()
                try:
                    kept = await decision_forks.choose_verbatim(
                        older, _content_as_text, goal=goal, owner=owner)
                    kept_receipts = list(_trace.receipts)
                finally:
                    _restore()
                verbatim = decision_forks.verbatim_block(older, kept, _content_as_text)
        except Exception:  # noqa: BLE001 - the fork is optional; the digest below is the old behaviour
            logger.debug("compaction keep fork failed", exc_info=True)
            verbatim = ""
        convo_text = "\n".join(_content_as_text(r.get("content")) for r in older)
        digest = extractive_digest(older)
        if verbatim:
            digest = f"{digest}\n\n{verbatim}"
        summary, _report = guard_compaction_summary(digest, convo_text)
        if not summary.strip() or before != tuple(_text_fingerprint(row) for row in source):
            return refresh_compaction_approvals(source), context_length, False
        if kept_receipts and isinstance(compaction_state, dict):
            compaction_state["decision_receipts"] = kept_receipts
        return _finish_compaction(
            session, messages, system_msgs, older, recent, summary, used,
            context_length, owner, persist, compaction_state, split_point,
            kind="extract", pinned_msgs=pinned_msgs, model=model, started=started,
        )

    try:
        from src.privacy_policy import PrivacyPolicyError
        summary = await summarize_rows(
            older,
            endpoint_url=endpoint_url,
            model=model,
            headers=headers,
            owner=owner,
            compaction_count=compaction_count,
            session_id=(session.get("id") if isinstance(session, dict) else getattr(session, "id", None)),
            _usage_observer=_usage_observer,
        )
    except PrivacyPolicyError as e:
        logger.warning(f"Compaction summary blocked by privacy policy: {e.error_info.message}")
        return refresh_compaction_approvals(source), context_length, False
    except Exception as e:
        logger.error(f"Compaction summary failed: {e}")
        return refresh_compaction_approvals(source), context_length, False

    if not summary.strip() or before != tuple(_text_fingerprint(row) for row in source):
        return refresh_compaction_approvals(source), context_length, False
    summary = _with_excerpts_if_thin(summary, older)
    return _finish_compaction(
        session, messages, system_msgs, older, recent, summary, used,
        context_length, owner, persist, compaction_state, split_point,
        kind="llm_summary", pinned_msgs=pinned_msgs, model=model, started=started,
    )


def _finish_compaction(session, messages, system_msgs, older, recent, summary, used,
                       context_length, owner, persist, compaction_state, split_point,
                       *, kind: str, pinned_msgs=(), model=None, started: Optional[float] = None):
    """The part of ``maybe_compact`` after the summary text exists, shared by
    the model summary and the extractive digest."""
    # A14: what the LLM summary above must not be allowed to lose — built
    # from the raw `older` rows, never from the (lossy) `summary` text
    # itself, and appended verbatim, not summarized a second time. The
    # objective is the FIRST user turn of the whole conversation (the task
    # that started it), looked up across both halves so it survives even
    # when that very message is the one being folded.
    objective_text = ""
    for msg in (older + recent):
        if _is_user_instruction_message(msg):
            objective_text = _content_as_text(msg.get("content"))[:300]
            break
    preserve = build_compaction_preserve(older, objective=objective_text)
    preserve_block = preserve.to_block()

    header = ("[Conversation summary — earlier messages were compacted]" if kind != "extract"
              else "[Conversation summary — earlier messages were compacted; quoted excerpts, not a rewrite]")
    summary_content = f"{header}\n{summary}"
    if preserve_block:
        summary_content += "\n\n" + preserve_block

    summary_msg = {
        "role": "system",
        # Marked so trim_for_context treats it as essential: the messages it
        # stands in for are no longer sent.
        "metadata": {
            "compacted": True,
            "compaction_preserve": {
                "approvals": preserve.approvals,
                "constraints": preserve.constraints,
                "objective": preserve.objective,
                "source_refs": preserve.source_refs,
            },
        },
        "content": summary_content,
    }

    # Measure the complete replacement with the same model calibration as the
    # original, including the reminder and the pinned messages.
    reminder = post_compact_reminder(session, owner)
    compacted = (system_msgs + [summary_msg] + ([reminder] if reminder else [])
                 + list(pinned_msgs) + recent)
    new_used = estimate_tokens_for(compacted, model)

    # CTX-02: same log compact_with_integrity writes to, for the LLM-summary
    # fallback path — a session that never crosses the deterministic path
    # (few protected turns, or an error there) still leaves a record of what
    # got folded.
    try:
        from src.context_engine import compaction_pins
        session_id_for_log = getattr(session, "id", None)
        if session_id_for_log is None and isinstance(session, dict):
            session_id_for_log = session.get("id")
        from src.context_engine import compaction_retention
        try:
            retention = compaction_retention.measure(
                messages, compacted, tokens_before=used, tokens_after=new_used,
                ms=(time.perf_counter() - started) * 1000 if started is not None else None)
        except Exception:  # noqa: BLE001 - a failed measurement never costs the event
            logger.debug("maybe_compact: could not measure retention", exc_info=True)
            retention = None
        compaction_pins.record_event(
            owner or "", str(session_id_for_log or ""), kind=kind,
            marker_text=summary, folded_count=len(older),
            tokens_before=used, tokens_after=new_used, retention=retention,
        )
    except Exception:  # noqa: BLE001 - the log is diagnostic, never load-bearing
        logger.debug("maybe_compact: could not record compaction event", exc_info=True)

    # Update the session history to match. The rows the summary covers are named
    # individually by the history stamps the prompt builder left on them
    # (see annotate_history_positions), minus everything still present in the
    # prompt we are about to send — never by adding an offset to a prompt
    # index. When the prompt carries no stamps the mapping is unknown, so the
    # transcript is left alone and only the prompt is compacted.
    history_targets = _history_targets(older, system_msgs + recent)
    if compaction_state is not None:
        compaction_state.update({
            "split_point": split_point,
            "summary": summary,
            "preserve_block": preserve_block,
            "compaction_preserve": summary_msg["metadata"]["compaction_preserve"],
            "system_msg_count": len(system_msgs),
            "history_targets": history_targets,
            "summarized_count": len(older),
            "applied": False,
        })
    if persist:
        _update_session_history(
            session, summary, history_targets, summarized_count=len(older),
            preserve_block=preserve_block,
            compaction_preserve=summary_msg["metadata"]["compaction_preserve"],
        )
        if compaction_state is not None:
            compaction_state["applied"] = True

    logger.info(
        f"Compacted: {used} -> {new_used} tokens "
        f"({len(older)} messages summarized, {len(recent)} kept)"
    )

    return compacted, context_length, True

def apply_compaction_state(session, compaction_state: Optional[Dict[str, Any]]) -> bool:
    """Persist a route-specific compaction after that route commits output.

    Candidate prompts may be compacted speculatively while an explicit
    foreground fallback chain is being tried.  Persisting at construction time
    would let an unavailable route rewrite history before another route answers,
    so callers hold this small plan and apply only the winning route's plan.
    """

    state = compaction_state if isinstance(compaction_state, dict) else None
    if not state or state.get("applied"):
        return False
    summary = state.get("summary")
    split_point = state.get("split_point")
    if not isinstance(summary, str) or not isinstance(split_point, int):
        return False
    summarized_count = state.get("summarized_count")
    _update_session_history(
        session,
        summary,
        state.get("history_targets") or [],
        summarized_count=summarized_count if isinstance(summarized_count, int) else split_point,
        preserve_block=state.get("preserve_block", ""),
        compaction_preserve=state.get("compaction_preserve"),
    )
    state["applied"] = True
    return True


def apply_compaction_state_for_session(
    session_id: Optional[str],
    compaction_state: Optional[Dict[str, Any]],
) -> bool:
    """Resolve an in-memory session and apply a deferred compaction plan."""

    if not session_id:
        return False
    try:
        from core.models import get_session_manager_instance

        manager = get_session_manager_instance()
        session = manager.get_session(session_id) if manager else None
    except Exception:
        session = None
    return apply_compaction_state(session, compaction_state) if session else False


def _update_session_history(session, summary: str,
                            history_targets: Optional[List[Dict[str, Any]]] = None,
                            summarized_count: int = 0, *,
                            preserve_block: str = "",
                            compaction_preserve: Optional[Dict[str, Any]] = None) -> bool:
    """Add the compaction summary to the chat and stop sending what it covers.

    Every message stays stored (SessionManager.fold_messages); only the prompt
    of the next turns changes. ``history_targets`` names each covered row by its
    real index in ``session.history`` together with a fingerprint of the row
    that occupied that index when the prompt was built. Every target is verified
    before anything is written, and one mismatch aborts the whole update: the
    transcript may have been edited, forked or already compacted since.

    Returns True when the summary was added. Refusing is cheap — the
    conversation merely stays uncompacted.
    """
    if not session or not hasattr(session, "history"):
        return False
    history = getattr(session, "history", None)
    if not isinstance(history, list) or not history:
        return False
    if not history_targets:
        logger.info(
            "Compaction: no provable prompt-to-history mapping — "
            "compacting the prompt only, transcript left intact"
        )
        return False

    from core.message_folds import FOLD_ID, fold_in_place, folded_rows
    already = folded_rows(history)
    covered = set()
    for target in history_targets:
        if not isinstance(target, dict):
            return False
        index = target.get("index")
        if not isinstance(index, int) or not 0 <= index < len(history):
            logger.warning(
                "Compaction: history target %r is out of range (%d rows) — "
                "leaving the transcript intact", index, len(history),
            )
            return False
        entry = history[index]
        if _row_fingerprint(getattr(entry, "role", None), getattr(entry, "content", None)) != target.get("fingerprint"):
            logger.warning(
                "Compaction: history row %d no longer matches the message it was "
                "summarized from — leaving the transcript intact", index,
            )
            return False
        if index in already:
            logger.warning("Compaction: history row %d is already covered by a summary", index)
            return False
        covered.add(index)

    if not covered:
        return False
    if max(covered) >= len(history) - 1:
        # The newest row is never old context; a mapping that says otherwise
        # is a mapping we do not trust.
        logger.warning("Compaction: refusing to summarize away the newest history row")
        return False

    summary = normalize_compaction_summary(summary)
    if isinstance(preserve_block, str) and preserve_block:
        summary += "\n\n" + preserve_block
    metadata = {"compacted": True, "summarized_count": len(covered), FOLD_ID: uuid.uuid4().hex}
    if isinstance(compaction_preserve, dict):
        metadata["compaction_preserve"] = compaction_preserve
    summary_msg = ChatMessage(
        role="system",
        content=f"[Conversation summary]\n{summary}",
        metadata=metadata,
    )

    try:
        from core.models import get_session_manager_instance
        manager = get_session_manager_instance()
    except Exception:
        manager = None
    if manager and getattr(session, "id", None):
        if not manager.fold_messages(session.id, sorted(covered), summary_msg):
            return False
        stored = manager.get_session(session.id)
        if stored is not session:
            session.history = stored.history
        return True
    fold_in_place(history, sorted(covered), summary_msg, metadata[FOLD_ID])
    return True


# ---------------------------------------------------------------------------
# CTX-02: compression with semantic integrity (docs/spec/v2 backlog)
#
# ``maybe_compact`` above is an LLM self-summary: a model call, prose output,
# and a real chance that a path, hash or exact number simply is not in the
# summary the model chose to write. It stays exactly as it is (rule 3, no
# capability lost) for when a model is available and approximate prose is
# acceptable.
#
# ``compact_with_integrity`` is a second, DETERMINISTIC compaction path —
# no model call, no paraphrase — for the content CTX-02 says must never be
# summarized away: identifiers (paths, IDs, hashes, URLs, numbers-with-unit),
# code the user pasted, the user's own decisions (answers to ``ask_user``),
# and the current user message. Everything else in an "older" span is folded
# into one ``[compactado: N mensajes, M tokens → K]`` marker that still
# carries every identifier found in that span verbatim, plus an
# ``EvidenceRef`` at the untouched originals (stamped on the marker's own
# ``metadata["evidence_refs"]`` — see ``context_ledger.evidence_index`` for
# how that shows up as "in window").
# ---------------------------------------------------------------------------

#: File/module paths: at least one path separator, word-ish segments.
#: Matches both POSIX (``src/context_budget.py``) and Windows
#: (``C:\Users\x\file.py``) forms the repo's own paths take. Without a prefix it
#: only starts where a run of word characters does: trying again from every
#: letter of one endless word (pasted base64, minified text) finds nothing new
#: and holds the whole server for minutes.
_PATH_RE = re.compile(r'(?:[A-Za-z]:[\\/]|\.{1,2}/|~/|/|(?<![\w.\-]))(?:[\w.\-]+[\\/]){1,}[\w.\-]+')
_URL_RE = re.compile(r'https?://[^\s)>\]"\']+')
#: A run of 7-64 hex chars. Filtered afterwards for at least one a-f letter
#: so a plain decimal number (all-digit) is never misread as a hash.
_HASH_RE = re.compile(r'\b[0-9a-fA-F]{7,64}\b')
#: The digits are bounded for the same reason: a line of numbers with commas and
#: no spaces would be read to its end from every number.
_NUMBER_UNIT_RE = re.compile(
    r'\b\d[\d,]{0,63}(?![\d,])(?:\.\d+)?\s?(?:tokens?|ms|s|secs?|seconds?|min|mins?|minutes?'
    r'|h|hrs?|hours?|KB|MB|GB|TB|px|%|USD|\$|GHz|MHz)\b',
    re.IGNORECASE,
)
_CODE_BLOCK_RE = re.compile(r'```.*?```', re.DOTALL)


def extract_protected_strings(text: str) -> List[str]:
    """Identifiers that CTX-02 says must survive compaction verbatim.

    Finds URLs, file/module paths, hex hashes (>=7 chars, at least one
    a-f letter), and numbers-with-unit, in that order. Order-preserving and
    NOT deduplicated — a caller counting occurrences needs the real count;
    dedupe (e.g. before building a marker message) is the caller's job.
    """
    if not isinstance(text, str) or not text:
        return []
    found: List[str] = []
    consumed: List[Tuple[int, int]] = []

    def _take(pattern: "re.Pattern[str]", predicate=None, strip_trailing_punct=False) -> None:
        # The spans of the earlier patterns never overlap each other, and neither
        # do the matches of this one, so only the last claimed span that starts
        # before a match ends can touch it.
        claimed = sorted(consumed)
        starts = [s for s, _ in claimed]
        for m in pattern.finditer(text):
            span = m.span()
            before = bisect_left(starts, span[1])
            if before and claimed[before - 1][1] > span[0]:
                continue  # already claimed by an earlier, higher-priority pattern
            candidate = m.group(0)
            if strip_trailing_punct:
                # A path/URL that ends a sentence picks up the sentence's own
                # punctuation (".", ",", ...) because those characters are
                # otherwise legal inside one — trim it back off.
                candidate = candidate.rstrip('.,;:!?')
                if not candidate:
                    continue
            if predicate and not predicate(candidate):
                continue
            found.append(candidate)
            consumed.append((span[0], span[0] + len(candidate)))

    _take(_URL_RE, strip_trailing_punct=True)
    _take(_PATH_RE, lambda c: "/" in c or "\\" in c, strip_trailing_punct=True)
    _take(_HASH_RE, lambda c: re.search(r'[a-fA-F]', c) is not None)
    _take(_NUMBER_UNIT_RE)
    # Restore document order — each pass above is already ordered within
    # itself, but interleaving across passes is not, and a caller comparing
    # this to the original text reads more naturally left-to-right.
    found_with_pos = sorted(
        zip(found, consumed), key=lambda item: item[1][0]
    )
    return [s for s, _ in found_with_pos]


def _dedupe_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# A14 — CompactionPreserve: what compaction (either path) must never deform.
#
# Four things a compacted history has to keep LITERAL, never paraphrased,
# whether they survive as their own untouched messages or as a preserved
# block re-injected after the summary/marker:
#   1) the identity of every NOT-YET-RESOLVED approval mentioned anywhere in
#      the span being folded (approval_id, tool/action, args fingerprint) —
#      "you asked for permission" is not enough, the model needs the exact
#      card to check `approval_store.get()` against;
#   2) explicit user constraints from earlier turns (imperative
#      prohibition/obligation sentences, ES/EN);
#   3) the turn/task's declared objective;
#   4) source references (paths, URLs, overflow ids, artifact ids) the
#      surviving text points at.
# ---------------------------------------------------------------------------

#: apr_<20 hex chars> — `src.approval_store.request()`'s id shape.
_APPROVAL_ID_RE = re.compile(r'\bapr_[0-9a-f]{20}\b')
#: art_<...> / artifact_<...> style ids seen in tool-result stubs.
_ARTIFACT_ID_RE = re.compile(r'\b(?:art|artifact)_[0-9a-zA-Z]{6,40}\b')
# NOTE: overflow-id stubs ("[overflow id=<sha256>]") are matched with the
# module-level `_OVERFLOW_ID_RE` already defined above (spill_large_tool_results
# / _overflow_stub's own pattern) — reused here rather than redefined.

#: Bilingual, bounded heuristic for user-stated prohibitions/obligations.
#: Deliberately conservative (bounded lookahead, sentence-ish stop) — false
#: negatives are safer here than turning half the transcript into
#: "constraints". Captures the trigger phrase through the next sentence
#: boundary.
_CONSTRAINT_RE = re.compile(
    r'(?:'
    r'\b(?:never|don\'t|do not|always|must(?:\s+not)?|please\s+(?:don\'t|never|always)|'
    r'make sure (?:to|you)|do not touch|never touch)\b'
    r'|'
    r'\b(?:nunca|no toques|no hagas|no uses|no modifiques|siempre|debes|no debes|'
    r'asegúrate de|aseg[úu]rate de)\b'
    r')[^.\n!?]{0,160}[.\n!?]?',
    re.IGNORECASE,
)


@dataclass
class CompactionPreserve:
    """What `build_compaction_preserve` found in a span about to be folded,
    and what must be re-injected verbatim after summarizing/marking it."""

    approvals: List[Dict[str, str]] = dataclass_field(default_factory=list)
    constraints: List[str] = dataclass_field(default_factory=list)
    objective: str = ""
    source_refs: List[str] = dataclass_field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.approvals or self.constraints or self.objective
                    or self.source_refs)

    def to_block(self) -> str:
        """Render as one literal, greppable block. Never passed through an
        LLM — built here and re-injected verbatim by the caller."""
        if self.is_empty():
            return ""
        lines: List[str] = ["Preserved (compaction-safe):"]
        if self.objective:
            lines.append(f"Objective: {self.objective}")
        if self.approvals:
            lines.append("Pending approvals:")
            for a in self.approvals:
                lines.append(
                    f"  - approval_id={a.get('approval_id', '')} "
                    f"tool={a.get('tool', '')} args_digest={a.get('args_digest', '')}"
                )
        if self.constraints:
            lines.append("Constraints:")
            for c in self.constraints:
                lines.append(f"  - {c}")
        if self.source_refs:
            lines.append("Sources: " + ", ".join(self.source_refs))
        return "\n".join(lines)


def refresh_compaction_approvals(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Refresh generated pending-card references in a prompt copy, never consent.

    Free prose is untouched. An unmatched block or unavailable store is labelled
    historical; the approval store remains the sole authorization authority.
    """
    from datetime import datetime, timezone

    refreshed = []
    for message in messages:
        metadata = message.get("metadata") if isinstance(message, dict) else None
        preserve_data = metadata.get("compaction_preserve") if isinstance(metadata, dict) else None
        if not (isinstance(message, dict) and message.get("role") == "system"
                and metadata and metadata.get("compacted") and isinstance(preserve_data, dict)):
            refreshed.append(message)
            continue
        previous = metadata.get("approval_refresh", {})
        # Legacy metadata is diagnostic, never allowed to break prompt assembly.
        # Do not coerce invalid fields into a plausible generated/current block.
        def valid_cards(value):
            return isinstance(value, list) and all(
                isinstance(card, dict) and all(
                    isinstance(card.get(key, ""), str)
                    for key in ("approval_id", "tool", "args_digest"))
                for card in value)

        if not (
            isinstance(previous, dict)
            and isinstance(previous.get("annotation", ""), str)
            and isinstance(previous.get("matched", False), bool)
            and valid_cards(preserve_data.get("approvals", []))
            and valid_cards(previous.get("references", []))
            and isinstance(preserve_data.get("objective", ""), str)
            and all(isinstance(preserve_data.get(key, []), list)
                    and all(isinstance(item, str) for item in preserve_data.get(key, []))
                    for key in ("constraints", "source_refs"))
        ):
            refreshed.append(message)
            continue
        cards = previous.get("references", preserve_data.get("approvals", []))
        if not isinstance(cards, list) or not cards:
            refreshed.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, str):
            refreshed.append(message)
            continue
        annotation = previous.get("annotation", "")
        if annotation and content.endswith("\n\n" + annotation):
            content = content[:-len("\n\n" + annotation)]
        old = CompactionPreserve(**{key: preserve_data.get(key, default) for key, default in
                                   (("approvals", []), ("constraints", []),
                                    ("objective", ""), ("source_refs", []))})
        block = old.to_block()
        exact = bool(block and content.endswith("\n\n" + block)) or (
            not block and previous.get("matched") and annotation
            and message["content"].endswith("\n\n" + annotation))
        pending, states = [], []
        for card in cards:
            if not isinstance(card, dict) or not isinstance(card.get("approval_id"), str):
                continue
            card_id = card["approval_id"]
            try:
                from src import approval_store
                current = approval_store.get(card_id)
                from src.contracts.approval import APPROVAL_STATUSES
                status = current.status if current is not None else "missing"
                if status not in (*APPROVAL_STATUSES, "missing"):
                    status = "unknown"
            except Exception:
                status = "unknown"
            states.append({"approval_id": card_id, "status": status})
            if status == "pending" and exact:
                pending.append(dict(card))
        updated = dict(preserve_data)
        updated["approvals"] = pending
        if exact:
            new_block = CompactionPreserve(pending, old.constraints, old.objective, old.source_refs).to_block()
            content = content[:-len(block)] + new_block if block else content + new_block
        checked_at = datetime.now(timezone.utc).isoformat()
        historical = not exact or any(state["status"] == "unknown" for state in states)
        annotation = ("Approval references (historical context; not authorization): " if historical else
                      "Approval status checked (not authorization): ")
        annotation += ", ".join(state["approval_id"] + "=" + state["status"] for state in states)
        annotation += "; checked_at=" + checked_at
        copied_metadata = dict(metadata)
        copied_metadata["compaction_preserve"] = updated
        copied_metadata["approval_refresh"] = {
            "references": [dict(card) for card in cards if isinstance(card, dict)],
            "states": states, "checked_at": checked_at, "matched": exact,
            "historical": historical, "annotation": annotation,
        }
        refreshed.append({**message, "metadata": copied_metadata,
                          "content": content + "\n\n" + annotation})
    return refreshed


def _find_pending_approvals(text: str) -> List[Dict[str, str]]:
    """Resolve every `apr_...` id mentioned in `text` against the real
    `approval_store`; keep only cards still `pending` (a granted/denied/
    expired one is already resolved — nothing to preserve identity-wise)."""
    out: List[Dict[str, str]] = []
    seen: set = set()
    for approval_id in _APPROVAL_ID_RE.findall(text or ""):
        if approval_id in seen:
            continue
        seen.add(approval_id)
        try:
            from src import approval_store
            approval = approval_store.get(approval_id)
        except Exception:  # noqa: BLE001 - never let a lookup break compaction
            approval = None
        if approval is None or approval.status != "pending":
            continue
        out.append({
            "approval_id": approval.id,
            "tool": approval.plan.action,
            "args_digest": approval.plan.fingerprint(),
        })
    return out


def _extract_constraints(text: str) -> List[str]:
    found = []
    for m in _CONSTRAINT_RE.finditer(text or ""):
        snippet = m.group(0).strip()
        if snippet:
            found.append(snippet)
    return _dedupe_preserve_order(found)


def _is_user_instruction_message(msg: Any) -> bool:
    """Synthetic user-role source rows are data, not user constraints/goals.

    This filters explicit provenance only; it does not infer authorization
    from arbitrary user text or treat quoted instructions as consent.
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    # Runtime notes ride in the user role for the models that ignore
    # mid-prompt system messages; they are the harness talking, never an
    # objective or a constraint of the person.
    if msg.get("_harness_note") or msg.get("_agent_injected"):
        return False
    metadata = msg.get("metadata")
    if not isinstance(metadata, dict):
        return True
    source = metadata.get("source")
    return not (
        metadata.get("trusted") is False
        or (isinstance(source, str) and source.startswith(TOOL_IMAGE_SOURCE_PREFIX))
    )


def build_compaction_preserve(
    messages: List[Dict[str, Any]],
    *,
    objective: str = "",
) -> "CompactionPreserve":
    """Scan `messages` (the span a compaction pass is about to fold) and
    build the literal block that must survive it.

    `objective` is passed in by the caller — usually the most recent real
    user message in the FULL conversation, not just the folded span, since
    the objective can predate the fold but must still survive it.
    """
    approvals: List[Dict[str, str]] = []
    constraints: List[str] = []
    refs: List[str] = []
    seen_approval_ids: set = set()

    last_user_text = ""
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        text = _content_as_text(msg.get("content"))
        if not text:
            continue
        for a in _find_pending_approvals(text):
            if a["approval_id"] not in seen_approval_ids:
                seen_approval_ids.add(a["approval_id"])
                approvals.append(a)
        if _is_user_instruction_message(msg):
            constraints.extend(_extract_constraints(text))
            last_user_text = text
        refs.extend(extract_protected_strings(text))
        refs.extend(f"overflow:{oid}" for oid in _OVERFLOW_ID_RE.findall(text))
        refs.extend(_ARTIFACT_ID_RE.findall(text))

    if not objective:
        objective = last_user_text[:300]

    return CompactionPreserve(
        approvals=approvals,
        constraints=_dedupe_preserve_order(constraints),
        objective=objective,
        source_refs=_dedupe_preserve_order(refs),
    )


def _tool_call_names(msg: Dict[str, Any]) -> List[str]:
    calls = msg.get("tool_calls") if isinstance(msg, dict) else None
    if not isinstance(calls, list):
        return []
    names: List[str] = []
    for tc in calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
        name = fn.get("name") if isinstance(fn, dict) else None
        if name:
            names.append(str(name))
    return names


def _is_ask_user_decision(messages: List[Dict[str, Any]], index: int) -> bool:
    """Is ``messages[index]`` (a user turn) the user's answer to ``ask_user``?

    True when the nearest preceding assistant turn with ``tool_calls`` named
    ``ask_user`` among them — the tool's own description in
    ``src/agent_loop.py`` is exact: "Calling this ENDS your turn and their
    answer comes back as your next message", so the user message that
    follows (through any intervening ``tool`` result rows) is that decision.
    """
    if not (0 <= index < len(messages)):
        return False
    if not isinstance(messages[index], dict) or messages[index].get("role") != "user":
        return False
    for j in range(index - 1, -1, -1):
        msg = messages[j]
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            return False  # an earlier turn — not this message's prompt
        if role == "assistant" and msg.get("tool_calls"):
            return "ask_user" in _tool_call_names(msg)
    return False


def _has_pasted_code_block(msg: Dict[str, Any]) -> bool:
    if not isinstance(msg, dict):
        return False
    return bool(_CODE_BLOCK_RE.search(_content_as_text(msg.get("content"))))


def _last_convo_user_index(convo: List[Dict[str, Any]]) -> Optional[int]:
    """The person's latest turn. Runtime notes the loop appends with role
    "user" (`_harness_note` / `_agent_injected`: a context nudge, the
    reply-language reminder) come after it and are not what must survive;
    they only count when there is no real turn at all."""
    fallback: Optional[int] = None
    for i in range(len(convo) - 1, -1, -1):
        msg = convo[i]
        if isinstance(msg, dict) and msg.get("role") == "user":
            # Fenced tool replies also use the user role. They must never
            # replace the person's request as the turn preserved verbatim.
            if not _is_user_instruction_message(msg):
                continue
            if msg.get("_harness_note") or msg.get("_agent_injected"):
                if fallback is None:
                    fallback = i
                continue
            return i
    return fallback


def _tool_batch_starts(messages: List[Dict[str, Any]]) -> List[int]:
    """Indices of assistant messages that open a tool-call batch."""
    starts: List[int] = []
    for i, msg in enumerate(messages):
        if isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("tool_calls"):
            starts.append(i)
    return starts


def _tool_batch(messages: List[Dict[str, Any]], start: int) -> range:
    end = start + 1
    while end < len(messages) and _belongs_to_tool_batch(messages[end]):
        end += 1
    return range(start, end)


def _indices_in_last_tool_rounds(messages: List[Dict[str, Any]], keep_rounds: int) -> set:
    """Message indices belonging to the last ``keep_rounds`` tool batches."""
    starts = _tool_batch_starts(messages)
    if keep_rounds <= 0 or not starts:
        return set()
    return {i for start in starts[-keep_rounds:] for i in _tool_batch(messages, start)}


def _overflow_stub(
    *,
    content_sha256: str,
    tool: str,
    call_id: str,
    nbytes: int,
    head: str,
    durable: bool,
) -> str:
    where = "disk" if durable else "memory-only (incognito)"
    lines = [
        f"[overflow id={content_sha256} tool={tool or 'unknown'} bytes={nbytes}"
        f" call_id={call_id or '-'} storage={where}]",
        "Full tool output spilled out of the live prompt. Re-read the workspace "
        "file if this was a write, or restore via the overflow id.",
    ]
    head = (head or "").strip()
    if head:
        lines.append("--- head ---")
        lines.append(head[:OVERFLOW_STUB_HEAD_CHARS])
    return "\n".join(lines)


#: A fenced result shorter than this is left alone: its stub would not be
#: smaller than the result itself.
FENCED_SPILL_MIN_CHARS = 600


def _persist_or_digest(text: str, *, session_id: str, tool: str, call_id: str,
                       durable: bool, run_id: str, round_num: int) -> Tuple[str, int, bool]:
    from src import context_overflow as overflow
    nbytes = len(text.encode("utf-8", "replace"))
    if durable:
        try:
            rec = overflow.persist(
                session_id=session_id, content=text, tool=tool, call_id=call_id,
                role="tool", run_id=run_id, round_num=round_num, durable=True,
            )
            return rec["content_sha256"], int(rec.get("bytes") or nbytes), True
        except Exception as e:  # noqa: BLE001
            logger.warning("midturn spill persist failed: %s", e)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest(), nbytes, False


def _spill_stub_for(text: str, *, digest: str, tool: str, call_id: str,
                    nbytes: int, durable: bool) -> str:
    ids = extract_protected_strings(text)
    head_bits = []
    if ids:
        head_bits.append("ids: " + ", ".join(_dedupe_preserve_order(ids)[:12]))
    head_bits.append(text[:OVERFLOW_STUB_HEAD_CHARS])
    return _overflow_stub(content_sha256=digest, tool=tool, call_id=call_id,
                          nbytes=nbytes, head="\n".join(head_bits), durable=durable)


def _spill_fenced_results(
    messages: List[Dict[str, Any]],
    *,
    session_id: str,
    keep_tool_rounds: int,
    spill_chars: int,
    durable: bool,
    run_id: str,
    round_num: int,
    pinned: set,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The fenced-call half of ``spill_large_tool_results``: old (or
    oversized) results inside "tool execution results" user messages."""
    from src import tool_result_segments as trs

    fenced_idx = [i for i, m in enumerate(messages) if trs.is_fenced_results(m)]
    if not fenced_idx:
        return messages, []
    recent = set(fenced_idx[-keep_tool_rounds:]) if keep_tool_rounds > 0 else set()
    limit = max(1, int(spill_chars))
    out: Optional[List[Dict[str, Any]]] = None
    ids: List[str] = []
    for i in fenced_idx:
        msg = messages[i]
        if pinned and _row_fingerprint(msg.get("role"), msg.get("content")) in pinned:
            continue
        is_recent = i in recent
        current = msg
        segs = trs.segments(current)
        if segs:
            for j, seg in enumerate(segs):
                text = trs.segment_text(current, seg)
                if len(text) < FENCED_SPILL_MIN_CHARS or _OVERFLOW_ID_RE.search(text):
                    continue
                if is_recent and len(text) < limit:
                    continue
                tool = str(seg.get("tool") or "")
                call_id = str(seg.get("call_id") or "")
                digest, nbytes, wrote = _persist_or_digest(
                    text, session_id=session_id, tool=tool, call_id=call_id,
                    durable=durable, run_id=run_id, round_num=round_num)
                stub = _spill_stub_for(text, digest=digest, tool=tool, call_id=call_id,
                                       nbytes=nbytes, durable=wrote)
                current = trs.replace_segment(current, j, stub)
                ids.append(digest)
        else:
            span = trs.body_span(current)
            if span is None:
                continue
            body = str(current.get("content") or "")[span[0]:span[1]]
            if len(body) < FENCED_SPILL_MIN_CHARS or _OVERFLOW_ID_RE.search(body):
                continue
            if is_recent and len(body) < limit:
                continue
            digest, nbytes, wrote = _persist_or_digest(
                body, session_id=session_id, tool="tool execution results", call_id="",
                durable=durable, run_id=run_id, round_num=round_num)
            stub = _spill_stub_for(body, digest=digest, tool="tool execution results",
                                   call_id="", nbytes=nbytes, durable=wrote)
            current = trs.replace_body(current, stub)
            ids.append(digest)
        if current is not msg:
            meta = dict(current.get("metadata") or {})
            meta["overflow_spilled"] = True
            current["metadata"] = meta
            if out is None:
                out = list(messages)
            out[i] = current
    return (out if out is not None else messages), ids


def spill_large_tool_results(
    messages: List[Dict[str, Any]],
    *,
    session_id: str,
    keep_tool_rounds: int = DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS,
    spill_chars: int = DEFAULT_MIDTURN_SPILL_CHARS,
    durable: bool = True,
    run_id: str = "",
    round_num: int = 0,
    pinned: Optional[set] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Replace old / oversized tool bodies with overflow stubs.

    Native routes: each ``role:"tool"`` message is one body. Fenced-call
    routes (local models) get a round's results back as ONE user-role
    "tool execution results" message; its results are spilled one by one
    inside that message (src/tool_result_segments.py), or — for a message
    whose per-result offsets are unknown — its whole body at once. Either way
    the wrapper stays intact and every stub is reacquirable by its id.

    ``pinned`` (row fingerprints, see ``compaction_pins``) are never spilled.

    Returns ``(new_messages, report)``. ``messages`` is not mutated when
    nothing changes (same list identity).
    """
    if not messages:
        return messages, {"spilled": 0, "overflow_ids": [], "changed": False}

    recent = _indices_in_last_tool_rounds(messages, keep_tool_rounds)
    from src import context_overflow as overflow

    out: Optional[List[Dict[str, Any]]] = None
    spilled = 0
    overflow_ids: List[str] = []
    pinned = set(pinned or ())

    fenced_out, fenced_ids = _spill_fenced_results(
        messages, session_id=session_id, keep_tool_rounds=keep_tool_rounds,
        spill_chars=spill_chars, durable=durable, run_id=run_id,
        round_num=round_num, pinned=pinned,
    )
    if fenced_ids:
        out = fenced_out
        spilled += len(fenced_ids)
        overflow_ids.extend(fenced_ids)

    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue
        content = msg.get("content")
        if not isinstance(content, str) or not content:
            continue
        if _OVERFLOW_ID_RE.search(content):
            continue
        if pinned and _row_fingerprint(msg.get("role"), content) in pinned:
            continue
        oversized = len(content) >= max(1, int(spill_chars))
        if i in recent and not oversized:
            continue

        meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
        tool = ""
        source = str(meta.get("source") or "")
        if source.startswith(TOOL_IMAGE_SOURCE_PREFIX):
            tool = source[len(TOOL_IMAGE_SOURCE_PREFIX):].strip()
        call_id = str(msg.get("tool_call_id") or "")
        if not tool:
            for j in range(i - 1, -1, -1):
                prev = messages[j]
                if not isinstance(prev, dict):
                    continue
                if prev.get("role") == "assistant" and prev.get("tool_calls"):
                    for tc in prev["tool_calls"]:
                        if isinstance(tc, dict) and tc.get("id") == call_id:
                            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                            tool = str(fn.get("name") or "")
                            break
                    break
                if prev.get("role") in ("user", "system"):
                    break

        digest = ""
        nbytes = len(content.encode("utf-8", "replace"))
        wrote_disk = False
        if durable:
            try:
                rec = overflow.persist(
                    session_id=session_id,
                    content=content,
                    tool=tool,
                    call_id=call_id,
                    role="tool",
                    run_id=run_id,
                    round_num=round_num,
                    durable=True,
                )
                digest = rec["content_sha256"]
                nbytes = int(rec.get("bytes") or nbytes)
                wrote_disk = True
            except Exception as e:  # noqa: BLE001
                logger.warning("midturn spill persist failed: %s", e)
                digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
        else:
            digest = hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()

        ids = extract_protected_strings(content)
        head_bits = []
        if ids:
            head_bits.append("ids: " + ", ".join(_dedupe_preserve_order(ids)[:12]))
        head_bits.append(content[:OVERFLOW_STUB_HEAD_CHARS])
        stub = _overflow_stub(
            content_sha256=digest,
            tool=tool,
            call_id=call_id,
            nbytes=nbytes,
            head="\n".join(head_bits),
            durable=wrote_disk,
        )
        if out is None:
            out = list(messages)
        new_msg = dict(msg)
        new_msg["content"] = stub
        meta_out = dict(meta) if meta else {}
        meta_out["overflow_id"] = digest
        meta_out["overflow_spilled"] = True
        new_msg["metadata"] = meta_out
        out[i] = new_msg
        spilled += 1
        overflow_ids.append(digest)

    if out is None:
        return messages, {"spilled": 0, "overflow_ids": [], "changed": False}
    return out, {"spilled": spilled, "overflow_ids": overflow_ids, "changed": spilled > 0}


async def apply_midturn_pressure(
    messages: List[Dict[str, Any]],
    *,
    endpoint_url: str,
    model: str,
    session_id: str = "",
    owner: Optional[str] = None,
    headers: Optional[Dict] = None,
    round_num: int = 0,
    run_id: str = "",
    durable_overflow: bool = True,
    force: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Keep a long agent turn under the soft context ceiling.

    ``force`` runs every stage whatever the pressure reads (and keeps fewer
    recent tool rounds verbatim): the provider refused the request as too
    long, which is better evidence of the real window than our estimate.

    Pipeline: spill fat/old tool results → ``compact_with_integrity`` →
    ``maybe_compact`` if still hot. Never raises; on failure returns the
    input messages with ``changed=False``.
    """
    report: Dict[str, Any] = {
        "changed": False,
        "reason": "midturn_pressure",
        "tokens_before": 0,
        "tokens_after": 0,
        "context_length": 0,
        "spilled": 0,
        "integrity_folded": False,
        "llm_summarized": False,
        "overflow_ids": [],
        "skipped": None,
        # A15: what the model has since paid to re-read back in, for this
        # run — cumulative at report time, not just this pass's own spill.
        "reacquired_count": 0,
        "reacquired_chars": 0,
    }
    try:
        enabled = bool(get_setting("agent_midturn_compact_enabled", True))
    except Exception:  # noqa: BLE001
        enabled = True
    if not enabled:
        report["skipped"] = "disabled"
        return messages, report

    try:
        soft_pct = float(get_setting("agent_midturn_compact_pct", DEFAULT_MIDTURN_COMPACT_PCT)
                         or DEFAULT_MIDTURN_COMPACT_PCT)
    except Exception:  # noqa: BLE001
        soft_pct = DEFAULT_MIDTURN_COMPACT_PCT
    soft_pct = min(0.95, max(0.40, soft_pct))

    try:
        keep_rounds = int(get_setting("agent_midturn_keep_tool_rounds",
                                      DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS)
                          or DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS)
    except Exception:  # noqa: BLE001
        keep_rounds = DEFAULT_MIDTURN_KEEP_TOOL_ROUNDS
    try:
        spill_chars = int(get_setting("agent_midturn_spill_chars",
                                      DEFAULT_MIDTURN_SPILL_CHARS)
                          or DEFAULT_MIDTURN_SPILL_CHARS)
    except Exception:  # noqa: BLE001
        spill_chars = DEFAULT_MIDTURN_SPILL_CHARS

    context_length = await warm_context_length(endpoint_url, model, get_context_length)
    report["context_length"] = context_length
    if not context_length:
        report["skipped"] = "unknown_context_length"
        return messages, report

    # PENDIENTES §90: a flat keep_rounds spilled everything but the last 6
    # tool rounds even on a 200K-context model with plenty of room left —
    # scale the DEFAULT up with the model's real window (small-context models
    # are unaffected; an explicit operator setting is always honoured as-is).
    keep_rounds = scale_keep_tool_rounds(keep_rounds, context_length)
    report["keep_tool_rounds"] = keep_rounds

    # Calibrated: `model` is a required kwarg here, so every pressure gate
    # below uses this model's real chars->tokens ratio (src/token_calibration.py)
    # instead of the generic chars*0.3 guess.
    if force:
        soft_pct = 0.0
        keep_rounds = max(1, keep_rounds // 3)
        report["keep_tool_rounds"] = keep_rounds
        report["forced"] = True
    used = estimate_tokens_for(messages, model)
    report["tokens_before"] = used
    if used < soft_pct * context_length:
        report["skipped"] = "under_threshold"
        report["tokens_after"] = used
        return messages, report

    current = messages
    try:
        from src.context_engine import compaction_pins as _pins
        _pinned = _pins.pinned_fingerprints(owner or "system", session_id or "")
    except Exception:  # noqa: BLE001 - pins are never load-bearing
        _pinned = set()
    try:
        current, spill_report = spill_large_tool_results(
            current,
            session_id=session_id or "session",
            keep_tool_rounds=max(0, keep_rounds),
            spill_chars=max(500, spill_chars),
            durable=durable_overflow,
            run_id=run_id,
            round_num=round_num,
            pinned=_pinned,
        )
        report["spilled"] = int(spill_report.get("spilled") or 0)
        report["overflow_ids"] = list(spill_report.get("overflow_ids") or [])
        if spill_report.get("changed"):
            report["changed"] = True
    except Exception as e:  # noqa: BLE001
        logger.warning("apply_midturn_pressure spill failed: %s", e)

    used = estimate_tokens_for(current, model)
    if used >= soft_pct * context_length:
        try:
            folded, evidence = compact_with_integrity(
                current,
                owner_id=owner or "system",
                session_id=session_id or "",
                keep_recent=max(4, keep_rounds),
            )
            if evidence:
                current = folded
                report["integrity_folded"] = True
                report["changed"] = True
        except Exception as e:  # noqa: BLE001
            logger.warning("apply_midturn_pressure integrity failed: %s", e)

    used = estimate_tokens_for(current, model)
    if used >= soft_pct * context_length:
        try:
            compacted, _ctx, was = await maybe_compact(
                {"id": session_id} if session_id else None,
                endpoint_url,
                model,
                current,
                headers,
                owner=owner,
                persist=False,
                force=force,
            )
            if was:
                current = compacted
                report["llm_summarized"] = True
                report["changed"] = True
        except Exception as e:  # noqa: BLE001
            logger.warning("apply_midturn_pressure maybe_compact failed: %s", e)

    report["tokens_after"] = estimate_tokens_for(current, model)

    if durable_overflow and session_id:
        try:
            from src import context_overflow as overflow
            overflow.prune(
                session_id=session_id,
                referenced_ids=overflow.referenced_overflow_ids(current),
            )
        except Exception:  # noqa: BLE001
            pass

    if session_id:
        try:
            from src import context_overflow as overflow
            summary = overflow.reacquisition_summary(session_id, run_id)
            report["reacquired_count"] = summary["reacquired_count"]
            report["reacquired_chars"] = summary["reacquired_chars"]
        except Exception:  # noqa: BLE001
            pass

    return current, report


def compact_with_integrity(
    messages: List[Dict[str, Any]],
    *,
    owner_id: str = "system",
    session_id: str = "",
    keep_recent: int = 4,
    record: bool = True,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Deterministic, model-free compaction that never paraphrases identifiers away.

    Kept verbatim, as their own untouched messages:
      - the last ``keep_recent`` conversation turns;
      - the very last user message (today's real question), always;
      - any message carrying a fenced ``` code block (the user's own paste);
      - a user message that is the direct answer to an ``ask_user`` question.

    Every other conversation message ("older") is folded into ONE marker
    message, ``[compactado: N mensajes, M tokens → K]``, that still lists
    every identifier ``extract_protected_strings`` found in the folded span,
    verbatim, plus an ``EvidenceRef`` at the untouched originals (stamped on
    the marker's ``metadata["evidence_refs"]``).

    Returns ``(new_messages, evidence_refs)``; ``messages`` itself is never
    mutated. A no-op (returns ``messages`` unchanged, no evidence) when there
    are ``keep_recent`` or fewer conversation turns, or when everything
    present is protected. ``record=False`` leaves no event (a measurement, see
    ``compaction_retention.measure_session``).
    """
    if not messages:
        return list(messages or []), []
    started = time.perf_counter()
    original = messages
    messages = refresh_compaction_approvals(messages)

    system_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
    convo = [m for m in messages if not (isinstance(m, dict) and m.get("role") == "system")]
    if len(convo) <= max(0, keep_recent):
        return list(messages), []

    last_user_idx = _last_convo_user_index(convo)
    protected_idx = set(range(max(0, len(convo) - keep_recent), len(convo)))
    if last_user_idx is not None:
        protected_idx.add(last_user_idx)
    # CTX-02: fragments the user explicitly pinned are never folded, on top of
    # the rules above. Looked up by session_id alone — no change anywhere a
    # pin gets set is needed for this to take effect, since every caller of
    # compact_with_integrity already passes session_id.
    try:
        from src.context_engine import compaction_pins
        pinned = compaction_pins.pinned_fingerprints(owner_id, session_id)
    except Exception:  # noqa: BLE001 - pins are never load-bearing
        pinned = set()
    pinned_skipped = 0
    for i, msg in enumerate(convo):
        if not isinstance(msg, dict):
            protected_idx.add(i)  # never fold a malformed entry silently
            continue
        if is_pinned_note(msg):
            # the contract and plan start notes are never folded
            protected_idx.add(i)
            continue
        if _has_pasted_code_block(msg) or _is_ask_user_decision(convo, i):
            protected_idx.add(i)
            continue
        if pinned and _row_fingerprint(msg.get("role"), msg.get("content")) in pinned:
            if i not in protected_idx:
                protected_idx.add(i)
                pinned_skipped += 1

    # A pin, a code fence or the tail can protect just one result in a
    # parallel batch. Retain its parent and siblings as one valid exchange.
    for start in _tool_batch_starts(convo):
        batch = _tool_batch(convo, start)
        if not protected_idx.isdisjoint(batch):
            protected_idx.update(batch)

    older_idx = [i for i in range(len(convo)) if i not in protected_idx]
    if not older_idx:
        return list(messages), []

    older = [convo[i] for i in older_idx]
    # Tool-call arguments count too: a path or URL the assistant only ever
    # passed to a tool (read_file docs/x.md) is still an identifier the
    # conversation depends on, and the fold must keep it verbatim.
    older_text = "\n".join(
        f"{m.get('role', 'user').upper()}: {_content_as_text(m.get('content'))}"
        + "".join(f"\n{((c or {}).get('function') or {}).get('name', '')} {((c or {}).get('function') or {}).get('arguments', '')}"
                  for c in (m.get("tool_calls") or []) if isinstance(c, dict))
        for m in older if isinstance(m, dict)
    )
    protected_strings = _dedupe_preserve_order(extract_protected_strings(older_text))
    tokens_before = estimate_tokens(older)

    # A14: the FIRST user turn in the conversation is the declared task
    # objective \u2014 the ask that started it, which later approval/tool-result
    # exchanges (the usual folded span) do not restate. Looked up over the
    # whole conversation, not just `older`, so it survives even once its own
    # message is folded away.
    objective_text = ""
    for msg in convo:
        if _is_user_instruction_message(msg):
            objective_text = _content_as_text(msg.get("content"))[:300]
            break
    preserve = build_compaction_preserve(older, objective=objective_text)

    marker_lines = [f"[compactado: {len(older)} mensajes, {tokens_before} tokens \u2192 0]"]
    if protected_strings:
        marker_lines.append("Identifiers preserved verbatim: " + ", ".join(protected_strings))
    preserve_block = preserve.to_block()
    if preserve_block:
        marker_lines.append(preserve_block)
    provisional_text = "\n".join(marker_lines)
    tokens_after = estimate_tokens([{"role": "system", "content": provisional_text}])
    marker_text = provisional_text.replace(
        f"tokens \u2192 0]", f"tokens \u2192 {tokens_after}]"
    )

    digest = hashlib.sha256(older_text.encode("utf-8", "replace")).hexdigest()
    evidence_id = "evi_ctx02_" + hashlib.sha256(
        f"{session_id}:{older_idx[0]}:{older_idx[-1]}:{digest}".encode("utf-8", "replace")
    ).hexdigest()[:24]
    evidence = EvidenceRef(
        evidence_id=evidence_id,
        owner_id=owner_id or "system",
        project_id=None,
        # L18/CTX: evidence that lives only in the turn's own transcript
        # (src/contracts/tool.py's EVIDENCE_SOURCE_TYPES) — this pointer is
        # at the folded conversation span, not a tool call's output.
        source_type="conversation",
        source_ref=f"session:{session_id or 'unknown'}",
        source_revision=digest[:16],
        content_sha256=digest,
        captured_at=now_iso(),
        # "lines" repurposed as a message-index range (no message-range
        # locator kind exists either); same convention as
        # context_ledger.evidence_for_read uses for real file line ranges.
        locator=EvidenceLocator(kind="lines", value=f"{older_idx[0]}-{older_idx[-1]}"),
        derived_from=(),
        retention="task",
    )
    evidence_mapping = evidence.to_mapping()

    marker_msg = {
        "role": "system",
        "content": marker_text,
        "metadata": {
            "compacted": True,
            "ctx02_compacted": True,
            "evidence_refs": [evidence_mapping],
            "compaction_preserve": {
                "approvals": preserve.approvals,
                "constraints": preserve.constraints,
                "objective": preserve.objective,
                "source_refs": preserve.source_refs,
            },
        },
    }

    new_convo: List[Dict[str, Any]] = []
    inserted = False
    older_idx_set = set(older_idx)
    for i, msg in enumerate(convo):
        if i in older_idx_set:
            if not inserted:
                new_convo.append(marker_msg)
                inserted = True
            continue
        new_convo.append(msg)

    # CTX-02: leave a record a route can read back later — "what did
    # compaction do to this session, most recently" — without the caller
    # (agent_loop.py) having to do anything beyond the compact_with_integrity
    # call it already makes.
    compacted = system_msgs + new_convo
    if record:
        try:
            from src.context_engine import compaction_pins, compaction_retention
            try:
                retention = compaction_retention.measure(
                    original, compacted, tokens_before=tokens_before, tokens_after=tokens_after,
                    ms=(time.perf_counter() - started) * 1000)
            except Exception:  # noqa: BLE001 - a failed measurement never costs the event
                logger.debug("compact_with_integrity: could not measure retention", exc_info=True)
                retention = None
            compaction_pins.record_event(
                owner_id, session_id, kind="integrity", marker_text=marker_text,
                folded_count=len(older), tokens_before=tokens_before,
                tokens_after=tokens_after, evidence_refs=[evidence_mapping],
                pinned_skipped=pinned_skipped, retention=retention,
            )
        except Exception:  # noqa: BLE001 - the log is diagnostic, never load-bearing
            logger.debug("compact_with_integrity: could not record compaction event", exc_info=True)

    return compacted, [evidence_mapping]
