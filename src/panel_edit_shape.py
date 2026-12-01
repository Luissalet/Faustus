"""Shape-only evidence for rejected edits from an editor panel.

Values are inspected transiently at the parser boundary. Only counts and
fixed enums are retained by a round or put on the stream. Each measured
wire field records whether its string is a top-level argument or is nested
in a JSON parameter.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice, zip_longest
import json
from json.decoder import scanstring

EDIT_TOOLS = frozenset({
    "app_project_patch", "app_project_edit_source", "app_project_update", "app_project_canvas_edit",
})
FINISH_REASONS = frozenset({
    "tool_calls", "function_call", "stop", "length", "content_filter", "end_turn", "max_tokens",
    "tool_use", "stop_sequence", "interrupted", "cancelled",
})
_FIELD_LIMIT = 64
_COUNT_LIMIT = 16_777_216
_TOP_LEVEL_STRING = "top_level_string"
_NESTED_JSON = "nested_json"
_TEXT_ROUND = ContextVar("panel_edit_shape_text_round", default=None)


def _json(value):
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def _text(value):
    return value if isinstance(value, str) else None


def _fields(args, *, wire=False, nested=False):
    """Project literal replacements, source changes and whole-file updates."""
    if isinstance(args, list):  # wire body of the textual replacements parameter
        args = {"replacements": args}
    if not isinstance(args, dict):
        return []
    replacements = args.get("replacements")
    if wire and isinstance(replacements, str):
        replacements = _json(replacements)
    if isinstance(replacements, list):
        return [(_text(row.get("old")), _text(row.get("new")), _NESTED_JSON)
                if isinstance(row, dict) else (None, None, _NESTED_JSON)
                for row in replacements[:_FIELD_LIMIT]]
    files = args.get("files")
    if isinstance(files, dict):
        return [(None, _text(value), _NESTED_JSON) for value in islice(files.values(), _FIELD_LIMIT)]
    change = args.get("change")
    if wire and isinstance(change, str):
        change = _json(change)
    if isinstance(change, dict):
        args = change
        nested = True
    old = _text(args.get("old"))
    if old is None:
        old = _text(args.get("original"))
    new = _text(args.get("new"))
    if new is None:
        new = _text(args.get("value"))
    if new is None:
        new = _text(args.get("text"))
    form = _NESTED_JSON if nested else _TOP_LEVEL_STRING
    return [(old, new, form)] if old is not None or new is not None else []


def _prefix(text, start):
    """Decode a measurable prefix of an unterminated JSON string."""
    raw = text[start:]
    if (len(raw) - len(raw.rstrip("\\"))) % 2:
        raw = raw[:-1]
    return _text(_json('"' + raw + '"'))


def _partial_fields(source, *, nested=False, wrapped=False):
    """Recover only visible prefixes from malformed JSON, never repair a call."""
    aliases = {"old": "old", "new": "new", "original": "old", "value": "new", "text": "new"}
    objects, rows = [], []
    nested = nested or source.lstrip().startswith("[")
    pos, cause = 0, "none"
    while pos < len(source) and len(rows) < _FIELD_LIMIT:
        char = source[pos]
        pos += 1
        if char == "{":
            objects.append({})
        elif char == "}" and objects:
            objects.pop()
        elif char == '"':
            try:
                key, pos = scanstring(source, pos)
            except ValueError:
                break
            is_argument_object = wrapped and len(objects) == 1 and key == "arguments"
            if not objects or (key not in aliases and not is_argument_object):
                continue
            start = pos
            while start < len(source) and source[start].isspace():
                start += 1
            if source[start:start + 1] != ":":
                continue
            start += 1
            while start < len(source) and source[start].isspace():
                start += 1
            if is_argument_object:
                if source[start:start + 1] == "{":
                    return _partial_fields(source[start:])
                continue
            if source[start:start + 1] != '"':
                continue
            frame = objects[-1]
            if not frame:
                argument_form = _NESTED_JSON if nested or len(objects) > 1 else _TOP_LEVEL_STRING
                rows.append((frame, argument_form))
            try:
                value, pos = scanstring(source, start + 1)
            except ValueError as exc:
                frame[aliases[key]] = _prefix(source, start + 1)
                if str(exc).startswith("Unterminated string"):
                    cause = "end_of_stream"
                break
            frame[aliases[key]] = value
            following = source[pos:pos + 1]
            if following and (following.isalnum() or following in "<=>"):
                cause = "straight_quote"
                break
    return [(row.get("old"), row.get("new"), form) for row, form in rows], cause


def _wire_fields(raw, *, raw_context):
    obj = _json(raw)
    nested = raw_context == "parameter_body"
    if obj is None and isinstance(raw, str):
        return _partial_fields(raw, nested=nested, wrapped=raw_context == "wrapped_call")
    return _fields(obj, wire=True, nested=nested), "none"


def _measure(raw, parsed, hint, *, raw_context):
    received, cause = _wire_fields(raw, raw_context=raw_context)
    analysed = _fields(_json(parsed))
    cut = hint if hint != "none" else cause
    shrank = False
    fields = []
    for before, after in zip_longest(received, analysed, fillvalue=(None, None, None)):
        *sent_values, argument_form = before
        row = {}
        for side, sent, got in zip(("old", "new"), sent_values, after[:2], strict=True):
            if sent is not None and (got is None or len(got) < len(sent)):
                shrank = True
                if cut == "none" and got is not None and sent.startswith(got) and sent[len(got)] == '"':
                    cut = "straight_quote"
            row[side] = {
                "raw": min(len(sent), _COUNT_LIMIT) if sent is not None else None,
                "parsed": min(len(got), _COUNT_LIMIT) if got is not None else None,
            }
            if sent is not None:
                row[side]["argument_form"] = argument_form
        fields.append(row)
    return fields, cut, shrank


class PanelEditRound:
    def __init__(self, server, *, round_num, finish_reason, tools_sent, context_tokens):
        self.prefix = f"mcp__{server}__"
        self.common = {
            "type": "panel_edit_shape", "round": round_num, "tools_sent": tools_sent,
            "context_tokens": context_tokens,
            "finish_reason": (finish_reason if isinstance(finish_reason, str) and finish_reason in FINISH_REASONS
                              else "other" if finish_reason else "unknown"),
        }
        self.parser_rejections = []
        self.pending = {}
        self.reported = set()

    def tracks(self, tool):
        return isinstance(tool, str) and tool.startswith(self.prefix) and tool[len(self.prefix):] in EDIT_TOOLS

    def capture(self, transport, tool, raw, block, *,
                rejected=False, cut="none", parsed=None, raw_context="arguments"):
        if not self.tracks(tool):
            return
        if parsed is None and block is not None:
            parsed = block.content
        fields, cut, shrank = _measure(raw, parsed, cut, raw_context=raw_context)
        if rejected and cut == "none" and self.common["finish_reason"] in {"length", "max_tokens"}:
            cut = "end_of_stream"
        event = {**self.common, "transport": transport, "cut": cut, "fields": fields}
        if rejected:
            self.parser_rejections.append({**event, "stage": "parser"})
        elif block is not None:
            self.pending[id(block)] = (event, shrank)

    def rejected_block(self, block):
        item = self.pending.pop(id(block), None)
        if item is not None:
            event, _ = item
            self.parser_rejections.append({**event, "stage": "parser", "cut": "reserved_marker"})
        else:
            self.capture("text", block.tool_type, None, block, rejected=True, cut="reserved_marker")

    def before_dispatch(self):
        yield from self.parser_rejections
        for block_id, (event, shrank) in self.pending.items():
            if shrank:
                self.reported.add(block_id)
                yield {**event, "stage": "truncated"}

    def result(self, block, result):
        if not self.tracks(block.tool_type) or id(block) in self.reported:
            return None
        item = self.pending.pop(id(block), None)
        if item is None:
            self.capture("text", block.tool_type, None, block)
            item = self.pending.pop(id(block))
        event, shrank = item
        if result.get("approval_required"):
            return {**event, "stage": "truncated"} if shrank else None
        if result.get("blocked") or result.get("argument_errors") or result.get("effect_not_dispatched"):
            return {**event, "stage": "dispatch"}
        if result.get("exit_code"):
            payload = _json(result.get("structured_content")) or _json(result.get("stderr"))
            if isinstance(payload, dict) and payload.get("code") and not payload.get("outcome_unknown"):
                return {**event, "stage": "application"}
        return {**event, "stage": "truncated"} if shrank else None


@contextmanager
def observe_text_calls(recorder):
    if recorder is None:
        yield
        return
    token = _TEXT_ROUND.set(recorder)
    try:
        yield
    finally:
        _TEXT_ROUND.reset(token)


def text_observer():
    return _TEXT_ROUND.get()
