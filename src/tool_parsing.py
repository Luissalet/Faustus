"""
tool_parsing.py

Regex-based parsing of tool invocations from LLM response text.
Supports fenced code blocks, [TOOL_CALL] blocks, and XML-style <invoke> blocks.
"""

import ast
import bisect
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from typing import List, Optional, Tuple

from src.agent_tools import ToolBlock, TOOL_TAGS
from src.panel_edit_shape import text_observer
from src.tool_security import BUILTIN_EMAIL_TOOLS

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Regex patterns
# ---------------------------------------------------------------------------

# Pattern 1: ```bash ... ``` fenced code blocks. The tag may be followed by a
# newline (classic form) or by inline JSON args on the same line
# (```list_email_accounts {}). The same-line part is captured separately
# (group 2) and judged by _fenced_tool_call below — the regex alone only
# requires it to start with { or [; anything else after the tag is a Markdown
# info string (```python title="example.py") and the fence never matches.
# (?![\w-]) keeps the alternation from prefix-matching longer fence tags:
# without it, ```python3 would match as tool "python" with content "3\n..."
# and execute as code.
_TOOL_BLOCK_RE = re.compile(
    r"```(" + "|".join(TOOL_TAGS) + r")(?![\w-])"
    r"[ \t]*([{\[][^\n]*?)?[ \t]*(?=\r?\n|```)\r?\n?([\s\S]*?)```",
    re.IGNORECASE,
)

# Tags whose fenced content is raw code, not JSON args. Same-line text after
# these tags is Markdown fence metadata on a real language (```bash {title=
# "setup"}), never inline tool args — only the classic tag-then-newline form
# executes for them.
_CODE_FENCE_TAGS = frozenset({"bash", "python", "powershell"})


def _fenced_tool_call(m) -> Optional[Tuple[str, str]]:
    """Classify a Pattern-1 fence match: (tag, content) when it is an
    executable tool call, None when the fence must stay display text.

    Shared by parse_tool_blocks and strip_tool_blocks so the execute and
    display decisions can never disagree: a fence that doesn't execute is
    never stripped, and vice versa.

    Same-line text after the tag only counts as inline tool args when the
    tag's tool takes JSON args (not a code tag) AND the text is valid
    standalone JSON. ```bash {title="setup"} and ```python {"x": 1} are
    fence attributes on real languages, and {title="x"} on any tag is
    metadata, not arguments — all of those stay visible and inert.
    """
    tag = m.group(1).lower()
    inline = (m.group(2) or "").strip()
    body = (m.group(3) or "").strip()
    if not inline:
        return tag, body
    if tag in _CODE_FENCE_TAGS:
        return None
    # Inline args may continue onto following lines (a JSON object opened on
    # the tag line); the combined text must parse as JSON or nothing runs.
    content = f"{inline}\n{body}" if body else inline
    try:
        json.loads(content)
    except (ValueError, TypeError):
        return None
    return tag, content


def _strip_executed_fence(m) -> str:
    """re.sub callback: remove only fences that parse as tool calls."""
    return "" if _fenced_tool_call(m) is not None else m.group(0)

# Pattern 2: [TOOL_CALL] ... [/TOOL_CALL] blocks (some models use this format)
# Matches: {tool => "shell", args => {--command "ls -la"}} etc.
_TOOL_CALL_RE = re.compile(
    r"\[TOOL_CALL\]\s*\{([\s\S]*?)\}\s*\[/TOOL_CALL\]",
    re.IGNORECASE,
)
# Same delimiters as _TOOL_CALL_RE, split so they can be driven by
# _iter_delimited (a forward-only scan). The closer is `}\s*[/TOOL_CALL]`, so a
# present-but-unmatched `[/TOOL_CALL]` with no inner `}` ahead simply ends the
# scan instead of triggering re.finditer's O(n^2) rescan. See _iter_delimited.
_TOOL_CALL_OPEN_RE = re.compile(r"\[TOOL_CALL\]\s*\{", re.IGNORECASE)
_TOOL_CALL_CLOSE_RE = re.compile(r"\}\s*\[/TOOL_CALL\]", re.IGNORECASE)

# Pattern 3: XML-style tool calls (minimax, some other models)
# <minimax:tool_call><invoke name="bash"><parameter name="command">...</parameter></invoke></minimax:tool_call>
# Also handles: <tool_call><invoke ...>, <function_call><invoke ...>, plain <invoke ...>
_XML_TOOL_CALL_RE = re.compile(
    r"<(?:[\w]+:)?(?:tool_call|function_call)>\s*([\s\S]*?)</(?:[\w]+:)?(?:tool_call|function_call)>",
    re.IGNORECASE,
)
_XML_OPEN_TOOL_CALL_RE = re.compile(
    r"<(?:[\w]+:)?(?:tool_call|function_call)>\s*([\s\S]*)\Z",
    re.IGNORECASE,
)
# _XML_TOOL_CALL_RE's delimiters, split for _iter_delimited's forward-only scan.
_XML_TOOL_CALL_OPEN_RE = re.compile(
    r"<(?:[\w]+:)?(?:tool_call|function_call)>\s*",
    re.IGNORECASE,
)
_XML_TOOL_CALL_CLOSE_RE = re.compile(
    r"</(?:[\w]+:)?(?:tool_call|function_call)>",
    re.IGNORECASE,
)
_XML_INVOKE_RE = re.compile(
    r'<invoke\s+name=["\'](\w+)["\']>\s*([\s\S]*?)</invoke>',
    re.IGNORECASE,
)
_XML_PARAM_RE = re.compile(
    r'<parameter\s+name=["\'](\w+)["\']>([\s\S]*?)</parameter>',
    re.IGNORECASE,
)
_XML_DIRECT_TOOL_RE = re.compile(
    r"<\s*([A-Za-z_][\w-]*)\s*>([\s\S]*?)</\s*\1\s*>",
    re.IGNORECASE,
)
# Forward-only delimiters for the lazy XML patterns above, so untrusted "many
# openers, no closer" model output can't drive finditer's O(n^2) lazy rescan
# (CodeQL py/polynomial-redos). Consumed by _iter_xml_invoke / _iter_xml_direct.
_XML_INVOKE_OPEN_RE = re.compile(r'<invoke\s+name=["\'](\w+)["\']>\s*', re.IGNORECASE)
_XML_INVOKE_CLOSE_RE = re.compile(r'</invoke>', re.IGNORECASE)
_XML_DIRECT_OPEN_RE = re.compile(r"<\s*([A-Za-z_][\w-]*)\s*>", re.IGNORECASE)
# Split <parameter ...>...</parameter> delimiters: the parameter scan inside an
# invoke body is forward-only too, so a closed invoke stuffed with unclosed
# parameter openers can't drive finditer's O(n^2) rescan. See _iter_named_blocks.
_XML_PARAM_OPEN_RE = re.compile(r'<parameter\s+name=["\'](\w+)["\']>', re.IGNORECASE)
_XML_PARAM_CLOSE_RE = re.compile(r'</parameter>', re.IGNORECASE)
# Closer tokens (any tag name) for the backref scanners, pre-indexed by name so a
# flood of distinct unclosed tag names stays near-linear. See _iter_backref_blocks.
_XML_DIRECT_CLOSE_ANY_RE = re.compile(r"</\s*([A-Za-z_][\w-]*)\s*>", re.IGNORECASE)
# `args => { ... }` opener (its closer is the last `}`, found with rfind) and the
# `<tag>` opener for tool_code XML params — both split out of greedy/backref
# patterns that finditer would otherwise rescan from every opener. See
# _parse_tool_call_block / _parse_tool_code_block.
_ARGS_BRACE_OPEN_RE = re.compile(r'args\s*(?:=>|:|=)\s*\{')
_TOOL_CODE_PARAM_OPEN_RE = re.compile(r"<(\w+)>")
_TOOL_CODE_PARAM_CLOSE_ANY_RE = re.compile(r"</(\w+)>")

# Pattern 3b: StepFun Step-3.x native tool-call tokens. The tokenizer defines:
#   <｜tool▁calls▁begin｜> ... <｜tool▁calls▁end｜>
#   <｜tool▁call▁begin｜>tool_name<｜tool▁sep｜>{...}<｜tool▁call▁end｜>
# These can leak as text through llama.cpp/Ollama-style endpoints when the
# engine does not return structured OpenAI tool_calls.
_STEPFUN_CALL_BEGIN = "<｜tool▁call▁begin｜>"
_STEPFUN_CALL_SEP = "<｜tool▁sep｜>"
_STEPFUN_CALL_END = "<｜tool▁call▁end｜>"
_STEPFUN_CALLS_BEGIN = "<｜tool▁calls▁begin｜>"
_STEPFUN_CALLS_END = "<｜tool▁calls▁end｜>"

# Pattern 4: <tool_code> blocks (MiniMax-M2.5 style)
# {tool => 'tool_name', args => '<param>value</param>'}
_TOOL_CODE_RE = re.compile(
    r"<tool_code>\s*\{([\s\S]*?)\}\s*</tool_code>",
    re.IGNORECASE,
)
# _TOOL_CODE_RE's delimiters, split for _iter_delimited's forward-only scan.
_TOOL_CODE_OPEN_RE = re.compile(r"<tool_code>\s*\{", re.IGNORECASE)
_TOOL_CODE_CLOSE_RE = re.compile(r"\}\s*</tool_code>", re.IGNORECASE)

# Pattern 4b: Gemma-style <|tool_call|> call:tool_name{args} <tool_call|>
_GEMMA_TOOL_CALL_RE = re.compile(
    r"<\|?tool_call\|?>\s*call:([\w\d_-]+)\s*(\{[\s\S]*?\})\s*<\|?tool_call\|?>",
    re.IGNORECASE,
)

# Pattern 4c: Open-function wrapper emitted by some local MLX/Exo models.
# Example:
#   <function_model>
#   <function_call>web_search</function_call>
#   <parameters>{"query":"Sweden news today"}</parameters>
#   </function_model>
_FUNCTION_MODEL_OPEN_RE = re.compile(r"<function_model>\s*", re.IGNORECASE)
_FUNCTION_MODEL_CLOSE_RE = re.compile(r"</function_model>", re.IGNORECASE)
_FUNCTION_MODEL_NAME_RE = re.compile(
    r"<function_call>\s*([A-Za-z_][\w-]*)\s*</function_call>",
    re.IGNORECASE,
)
_FUNCTION_MODEL_PARAMS_OPEN_RE = re.compile(r"<parameters>\s*", re.IGNORECASE)
_FUNCTION_MODEL_PARAMS_CLOSE_RE = re.compile(r"</parameters>", re.IGNORECASE)
_QWEN_ROLE_MARKER_RE = re.compile(r"</?\|(?:assistant|assistan|user|system|tool)\|>?|</\|end\|>?", re.IGNORECASE)
# At least one pipe is required around `end`. Both pipes used to be optional
# (`\|?end\|?`), which also matched a bare `end` on its own line and deleted it
# from ordinary prose and from Ruby/Lua/shell snippets that close blocks with
# one; see #5547. `|end`, `end|`, `|end|` and `/|end|` still strip as before.
_QWEN_BARE_MARKER_RE = re.compile(
    r"(?:^|[\t\r\n ])(?:/?\|end\||\|end|end\|)(?=[\t\r\n ]|$)|"
    r"(?:^|[\r\n])[ \t]*assistan(?:t)?[ \t]*(?=[\r\n]|$)",
    re.IGNORECASE,
)


# Pattern 5: DSML tool calls can arrive in visible text instead of the
# structured channel. Keep their delimiters distinct from literal XML/HTML.
_DSML_TAG = r"<\s*(?P<close>/\s*)?[｜|]+\s*DSML\s*[｜|]+\s*"
_DSML_FRAME_RE = re.compile(
    _DSML_TAG + r"(?P<tag>tool_calls|invoke)(?=\s|>)(?P<attrs>[^<>]*)>", re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    _DSML_TAG + r"parameter(?=\s|>)(?P<attrs>[^<>]*)>", re.IGNORECASE,
)
_DSML_ATTR_RE = re.compile(r'''\s+(\w+)\s*=\s*(["'])(.*?)\2''', re.DOTALL)


def _dsml_attributes(tag):
    return {name.lower(): value for name, _, value in _DSML_ATTR_RE.findall(tag["attrs"])}


def _dsml_frames(text):
    """Pair frames in one forward pass, reporting an incomplete tail."""
    tags = iter(_DSML_FRAME_RE.finditer(text))
    for opener in tags:
        if opener["close"]:
            continue
        kind = opener["tag"].lower()
        closer = next((tag for tag in tags if tag["close"] and tag["tag"].lower() == kind
                       and not tag["attrs"].strip()), None)
        yield opener, closer
        if closer is None:
            return


_MARKER_COUNT_MISMATCH = "reserved tool-call marker counts differ between old and new"
_HTML_EDIT_MARKER = "reserved tool-call marker in panel HTML edit"


@dataclass(frozen=True)
class TextToolCallRejection:
    tool: str
    parameter: str
    characters: int
    parameter_closed: Optional[bool]
    invocation_closed: Optional[bool]
    reason: str

    def message(self, locale: str = "en") -> str:
        if locale.lower().startswith("es"):
            reason = {
                "missing invocation name": "falta el nombre de la herramienta",
                "missing or malformed invoke tag": "falta la etiqueta de invocación o no es válida",
                "missing parameter name": "falta el nombre del parámetro",
                "missing closing parameter tag": "falta el cierre del parámetro",
                "missing closing invoke tag": "falta el cierre de la invocación",
                "missing closing tool_calls tag": "falta el cierre del bloque de llamadas",
                "invalid JSON in a non-string parameter": "JSON no válido en un parámetro que no es de texto",
                "unexpected text outside a parameter": "hay texto fuera de un parámetro",
                _MARKER_COUNT_MISMATCH: "old y new tienen recuentos distintos de marcas reservadas",
                _HTML_EDIT_MARKER: "hay una marca reservada en la edición HTML del panel",
            }[self.reason]
            closed = {True: "sí", False: "no", None: "desconocido"}
            param_closed = closed[self.parameter_closed]
            invoke_closed = closed[self.invocation_closed]
            if self.reason == _HTML_EDIT_MARKER:
                instruction = "Vuelve a leer la fuente y reenvía la edición HTML sin marcas reservadas."
            elif self.reason == _MARKER_COUNT_MISMATCH:
                instruction = "El parche exige conservar el recuento de cada marca reservada entre old y new."
            elif self.parameter.startswith("replacements["):
                instruction = "Lee el fragmento original y reenvía el reemplazo completo."
            else:
                instruction = "Reenvía la llamada completa. El valor debe terminar con su etiqueta de cierre."
            return (
                f"Llamada rechazada ({reason}). Herramienta: {self.tool or 'desconocida'}. "
                f"Parámetro: {self.parameter or 'desconocido'}. Caracteres recibidos: {self.characters}. "
                f"Cierre del parámetro: {param_closed}. Cierre de la invocación: {invoke_closed}. "
                f"{instruction}"
            )
        closed = {True: "yes", False: "no", None: "unknown"}
        param_closed = closed[self.parameter_closed]
        invoke_closed = closed[self.invocation_closed]
        if self.reason == _HTML_EDIT_MARKER:
            instruction = "Read the source again and resend the HTML edit without reserved tool-call markers."
        elif self.reason == _MARKER_COUNT_MISMATCH:
            instruction = "The patch requires preserving the count of each reserved marker from old to new."
        elif self.parameter.startswith("replacements["):
            instruction = "Read the original fragment and resend the complete replacement."
        else:
            instruction = "Resend the complete call. The value must end with its closing tag."
        return (
            f"Text tool call rejected ({self.reason}). Tool: {self.tool or 'unknown'}. "
            f"Parameter: {self.parameter or 'unknown'}. Characters received: {self.characters}. "
            f"Parameter closing tag: {param_closed}. Invocation closing tag: {invoke_closed}. "
            f"{instruction}"
        )


def _dsml_identifier(value):
    # Only syntax-level identifiers can appear in feedback, never raw attributes.
    return value if value and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else ""


def _report_dsml_rejection(rejection, rejections):
    logger.warning("Rejected text tool call: %s", rejection.reason)
    if rejections is not None:
        rejections.append(rejection)


_PATCH_TOOL_NAME = "app_project_patch"
_SOURCE_EDIT_TOOL_NAME = "app_project_edit_source"
_UPDATE_TOOL_NAME = "app_project_update"
_PROJECT_EDIT_TOOLS = {_PATCH_TOOL_NAME, _SOURCE_EDIT_TOOL_NAME, _UPDATE_TOOL_NAME}
_TEXT_CALL_DELIMITER = re.compile(
    _DSML_TAG + r"(?P<tag>tool_calls|invoke|parameter)(?=\s|>|\Z)", re.IGNORECASE,
)


def _project_tool_name(name: str) -> str:
    if name.startswith("mcp__"):
        return name.rsplit("__", 1)[1]
    return name


def _is_patch_tool(name: str) -> bool:
    return _project_tool_name(name) == _PATCH_TOOL_NAME


def _reserved_marker_counts(value):
    if not isinstance(value, str):
        return Counter()
    return Counter((bool(close), tag.lower()) for close, tag in _TEXT_CALL_DELIMITER.findall(value))


def _patch_replacements(arguments):
    items = arguments.get("replacements")
    if items is None:
        if all(isinstance(arguments.get(key), str) for key in ("old", "new")):
            yield "", arguments
        return
    if isinstance(items, list):
        for index, replacement in enumerate(items):
            if isinstance(replacement, dict):
                yield f"replacements[{index}].", replacement


def _is_html_path(path):
    return isinstance(path, str) and path.lower().endswith((".html", ".htm"))


def _html_edit_literals(name, arguments):
    if name == _PATCH_TOOL_NAME:
        for prefix, row in _patch_replacements(arguments):
            if _is_html_path(row.get("file")):
                for key in ("old", "new"):
                    yield f"{prefix}{key}", row.get(key)
    elif name == _SOURCE_EDIT_TOOL_NAME:
        vsrc, change = arguments.get("vsrc"), arguments.get("change")
        if isinstance(vsrc, str) and isinstance(change, dict):
            position = vsrc.rsplit(":", 2)
            if len(position) == 3 and _is_html_path(position[0]):
                yield "change.value", change.get("value")
    elif name == _UPDATE_TOOL_NAME:
        files = arguments.get("files")
        if isinstance(files, dict):
            for index, (path, value) in enumerate(files.items()):
                if _is_html_path(path):
                    yield f"files[{index}]", value


def reject_incomplete_patch(tool, arguments, rejections=None, *, text_delimited=False, panel_html=False) -> bool:
    """Reject corrupted edit literals, preserving balanced citations outside panel HTML."""
    name = _project_tool_name(tool)
    if name != _PATCH_TOOL_NAME and not (panel_html and name in _PROJECT_EDIT_TOOLS):
        return False
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (ValueError, RecursionError):
            return False  # The converter or tool schema handles invalid JSON.
    if not isinstance(arguments, dict):
        return False

    def reject(field, value, reason):
        close = True if text_delimited else None
        _report_dsml_rejection(TextToolCallRejection(
            _dsml_identifier(tool) or name, field, len(value), close, close, reason,
        ), rejections)
        return True

    if panel_html:
        for field, value in _html_edit_literals(name, arguments):
            if isinstance(value, str) and _TEXT_CALL_DELIMITER.search(value):
                return reject(field, value, _HTML_EDIT_MARKER)

    if name == _PATCH_TOOL_NAME:
        for prefix, replacement in _patch_replacements(arguments):
            old, new = replacement.get("old"), replacement.get("new")
            old_markers, new_markers = _reserved_marker_counts(old), _reserved_marker_counts(new)
            if old_markers != new_markers:
                key, value = ("old", old) if old_markers - new_markers else ("new", new)
                return reject(f"{prefix}{key}", value, _MARKER_COUNT_MISMATCH)
    return False


def _parse_dsml_invoke(opener, body, *, invocation_closed, wrapper_closed, rejections, panel_html):
    name = _dsml_identifier(_dsml_attributes(opener).get("name"))
    key, characters, parameter_closed = "", 0, False
    value = ""
    params = {}
    recorder = text_observer()

    def reject(reason, cut="none", *, json_span=None):
        _report_dsml_rejection(TextToolCallRejection(
            name, key, characters, parameter_closed, invocation_closed, reason,
        ), rejections)
        if recorder is not None and recorder.tracks(name):
            # Preserve the nesting of parameter bodies captured without their name.
            raw_nested = key in {"replacements", "change"} and key not in params
            raw = value if raw_nested else params
            if key in {"old", "new", "value", "original", "text"} and key not in params:
                raw = {**params, key: value}
            if json_span is not None:
                # The delimiter scan may have stopped inside valid JSON. Measure
                # the provider value without repairing or dispatching the call.
                value_start, value_end = json_span
                while body[value_start:value_start + 1] in (" ", "\t", "\r", "\n"):
                    value_start += 1
                try:
                    wire_value, wire_end = json.JSONDecoder().raw_decode(body, value_start)
                except (ValueError, RecursionError):
                    pass
                else:
                    if wire_end > value_end:
                        raw = {**params, key: wire_value}
                        raw_nested = False
                        cut = "reserved_marker"
            recorder.capture("text", name, raw, None, rejected=True, cut=cut,
                             raw_context="parameter_body" if raw_nested else "arguments")
        return None

    if not name:
        return reject("missing invocation name")
    tags = iter(_DSML_PARAM_RE.finditer(body))
    pos = 0
    for start in tags:
        if start["close"] or body[pos:start.start()].strip():
            return reject("unexpected text outside a parameter")
        attrs = _dsml_attributes(start)
        key = _dsml_identifier(attrs.get("name"))
        end = next(tags, None)
        value_end = end.start() if end is not None else len(body)
        characters = value_end - start.end()
        value = body[start.end():value_end]
        parameter_closed = bool(end is not None and end["close"] and not end["attrs"].strip())
        if not key:
            return reject("missing parameter name")
        if not parameter_closed:
            return reject("missing closing parameter tag", "reserved_marker" if end is not None else "none")
        string_flag = attrs.get("string")
        is_patch_array = (string_flag is None and key == "replacements" and _is_patch_tool(name.lower())
                          and value.lstrip().startswith("["))
        if is_patch_array or (string_flag or "").lower() == "false":
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                return reject("invalid JSON in a non-string parameter", json_span=(start.end(), value_end))
        params[key] = value
        pos = end.end()

    if not invocation_closed:
        return reject("missing closing invoke tag")
    if not wrapper_closed:
        return reject("missing closing tool_calls tag")
    if body[pos:].strip():
        return reject("unexpected text outside a parameter")

    from src.tool_schemas import function_call_to_tool_block

    tool = name.lower()
    if reject_incomplete_patch(tool, params, rejections, text_delimited=True, panel_html=panel_html):
        if recorder is not None:
            recorder.capture("text", tool, params, None, rejected=True, cut="reserved_marker", parsed=params)
        return None
    block = function_call_to_tool_block(tool, json.dumps(params))
    if recorder is not None:
        recorder.capture("text", tool, params, block, rejected=block is None)
    return block


def _dsml_calls(text, frames, *, wrapper_closed, rejections, panel_html):
    for opener, closer in frames:
        end = closer.start() if closer is not None else len(text)
        block = _parse_dsml_invoke(
            opener, text[opener.end():end], invocation_closed=closer is not None,
            wrapper_closed=wrapper_closed, rejections=rejections, panel_html=panel_html,
        )
        if block:
            yield block


def _dsml_scopes(text):
    """An executable-looking fence that contains text calls is a call scope."""
    pos = 0
    for fence in _TOOL_BLOCK_RE.finditer(text):
        body = fence.group(3)
        if not any(not m["close"] for m in _DSML_FRAME_RE.finditer(body)):
            continue
        yield text[pos:fence.start()], False
        yield body, True
        pos = fence.end()
    yield text[pos:], False


def _separate_dsml(text, *, parse_calls=False, rejections=None, panel_html=False):
    """Return independent prose spans and parsed calls, without a placeholder."""
    if not isinstance(text, str):
        return [""], []
    if "dsml" not in text.lower():
        return [text], []

    prose, blocks = [], []
    for scope, fenced in _dsml_scopes(text):
        pos = 0
        for opener, closer in _dsml_frames(scope):
            if not fenced:
                prose.append(scope[pos:opener.start()])
            pos = closer.end() if closer is not None else len(scope)
            if not parse_calls:
                continue

            if opener["tag"].lower() == "invoke":
                blocks.extend(_dsml_calls(
                    scope, [(opener, closer)], wrapper_closed=True, rejections=rejections, panel_html=panel_html,
                ))
                continue
            end = closer.start() if closer is not None else len(scope)
            body = scope[opener.end():end]
            invokes = [(start, finish) for start, finish in _dsml_frames(body)
                       if start["tag"].lower() == "invoke"]
            if not invokes and (closer is None or body.strip()):
                reason = "missing closing tool_calls tag" if closer is None else "missing or malformed invoke tag"
                _report_dsml_rejection(TextToolCallRejection("", "", 0, False, False, reason), rejections)
            blocks.extend(_dsml_calls(
                body, invokes, wrapper_closed=closer is not None, rejections=rejections, panel_html=panel_html,
            ))
        if not fenced:
            prose.append(scope[pos:])

    return prose, blocks


# Map model tool names to our tool types
_TOOL_NAME_MAP = {
    "shell": "bash",
    "bash": "bash",
    "terminal": "bash",
    "command": "bash",
    "execute": "bash",
    "run": "bash",
    "python": "python",
    "code": "python",
    "powershell": "powershell",
    "pwsh": "powershell",
    "ps1": "powershell",
    "search": "web_search",
    "web_search": "web_search",
    "websearch": "web_search",
    "google_search": "web_search",
    "google_search_retrieval": "web_search",
    "google_search_grounding": "web_search",
    "web_fetch": "web_fetch",
    "webfetch": "web_fetch",
    "fetch_url": "web_fetch",
    "fetch": "web_fetch",
    "read": "read_file",
    "read_file": "read_file",
    "cat": "read_file",
    "write": "write_file",
    "write_file": "write_file",
    "save": "write_file",
    "apply_patch": "apply_patch",
    "patch": "apply_patch",
    "todowrite": "todowrite",
    "todo_write": "todowrite",
    "todo_update": "todowrite",
    "document": "update_document",
    "update_document": "update_document",
    "create_document": "create_document",
    "edit": "edit_document",
    "edit_document": "edit_document",
    "search_chats": "search_chats",
    "search_conversations": "search_chats",
    "find_chat": "search_chats",
    "search_project_chats": "search_project_chats",
    "project_chats": "search_project_chats",
    "project_context": "project_context",
    "manage_project_context": "manage_project_context",
    "project_workspace": "project_workspace",
    "project_context_manage": "manage_project_context",
    "attach_to_project": "manage_project_context",
    "manage_teach_mode": "manage_teach_mode",
    "teach_mode": "manage_teach_mode",
    "capability_health": "capability_health",
    "immune_health": "capability_health",
    "branch_futures": "branch_futures",
    "branching_futures": "branch_futures",
    "chat_with_model": "chat_with_model",
    "ask_model": "chat_with_model",
    "chat_model": "chat_with_model",
    "create_session": "create_session",
    "new_session": "create_session",
    "list_sessions": "list_sessions",
    "send_to_session": "send_to_session",
    "message_session": "send_to_session",
    "pipeline": "pipeline",
    "chain": "pipeline",
    "manage_session": "manage_session",
    "session_control": "manage_session",
    "manage_memory": "manage_memory",
    "memory": "manage_memory",
    "manage_tasks": "manage_tasks",
    "tasks": "manage_tasks",
    "schedule": "manage_tasks",
    "list_models": "list_models",
    "models": "list_models",
    "available_models": "list_models",
    "ui_control": "ui_control",
    "ui": "ui_control",
    "control": "ui_control",
    "api_call": "api_call",
    "api": "api_call",
    "integration": "api_call",
    "ask_teacher": "ask_teacher",
    "teacher": "ask_teacher",
    "lookup_tools": "lookup_tools",
    "lookup_tool": "lookup_tools",
    "discover_tools": "lookup_tools",
    "find_tools": "lookup_tools",
    "manage_skills": "manage_skills",
    "skills": "manage_skills",
    "skill": "manage_skills",
    "suggest_document": "suggest_document",
    "suggest": "suggest_document",
    "review_document": "suggest_document",
    "manage_endpoints": "manage_endpoints",
    "endpoints": "manage_endpoints",
    "manage_mcp": "manage_mcp",
    "mcp_servers": "manage_mcp",
    "manage_webhooks": "manage_webhooks",
    "webhooks": "manage_webhooks",
    "manage_tokens": "manage_tokens",
    "tokens": "manage_tokens",
    "manage_documents": "manage_documents",
    "documents": "manage_documents",
    "manage_research": "manage_research",
    "list_research": "manage_research",
    "read_research": "manage_research",
    "open_research": "manage_research",
    "delete_research": "manage_research",
    "manage_settings": "manage_settings",
    "settings": "manage_settings",
    "preferences": "manage_settings",
    "manage_notes": "manage_notes",
    "notes": "manage_notes",
    "todo": "manage_notes",
    "todos": "manage_notes",
    "manage_bg_jobs": "manage_bg_jobs",
    "bg_jobs": "manage_bg_jobs",
    "background_jobs": "manage_bg_jobs",
}

_MISFENCED_WEB_TOOL_NAMES = {
    "web_search": "web_search",
    "websearch": "web_search",
    "google_search": "web_search",
    "google_search_retrieval": "web_search",
    "google_search_grounding": "web_search",
    "web_fetch": "web_fetch",
    "webfetch": "web_fetch",
    "fetch_url": "web_fetch",
}

_RAW_WEB_JSON_TOOL_RE = re.compile(
    r"\b(?:web_search|websearch|google_search|google_search_retrieval|google_search_grounding)\b",
    re.IGNORECASE,
)
_RAW_WEB_JSON_ALLOWED_KEYS = {"query", "queries", "time_filter", "freshness", "max_pages"}

# Narrow rescue for models that ignore native tool calling and print the UI
# command as plain text. Keep this intentionally tiny: open-panel is a harmless
# frontend event, while broad plain-text parsing of shell/doc/email tools would
# be unsafe.
_PLAIN_UI_OPEN_PANEL_RE = re.compile(
    r"(?im)^\s*(?:`{1,3})?\s*ui_control\s+open_panel\s+"
    r"(documents?|library|gallery|images?|email|inbox|mail|sessions?|chats?|history|"
    r"notes?|brain|memor(?:y|ies)|skills?|settings|preferences|cookbook|models?)"
    r"\s*(?:`{1,3})?\s*$"
)


# ---------------------------------------------------------------------------
# Parsing functions
# ---------------------------------------------------------------------------

def _literal_string(value) -> Optional[str]:
    """Return a string from a small literal AST node, or None."""
    try:
        parsed = ast.literal_eval(value)
    except (ValueError, SyntaxError, TypeError):
        return None
    if isinstance(parsed, str):
        return parsed.strip()
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _parse_misfenced_web_lookup(content: str) -> Optional[ToolBlock]:
    """Recover simple web_search/web_fetch calls wrapped in python/bash fences.

    Some local fenced-tool models write:

        ```python
        web_search("latest python release")
        ```

    That is an intended tool call, not Python code. Keep this intentionally
    narrow: only a single bare function call to a known web tool alias converts.
    """
    try:
        module = ast.parse(content.strip(), mode="exec")
    except SyntaxError:
        return None
    if len(module.body) != 1 or not isinstance(module.body[0], ast.Expr):
        return None
    call = module.body[0].value
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
        return None

    mapped = _MISFENCED_WEB_TOOL_NAMES.get(call.func.id.lower())
    if mapped not in ("web_search", "web_fetch"):
        return None
    if len(call.args) > 1:
        return None

    args = {}
    if call.args:
        key = "url" if mapped == "web_fetch" else "query"
        value = _literal_string(call.args[0])
        if not value:
            return None
        args[key] = value

    allowed = {"query", "queries", "url", "time_filter", "freshness", "max_pages"}
    for keyword in call.keywords:
        if keyword.arg not in allowed:
            return None
        key = "query" if keyword.arg == "queries" else keyword.arg
        value = _literal_string(keyword.value)
        if value is not None:
            args[key] = value
            continue
        try:
            parsed = ast.literal_eval(keyword.value)
        except (ValueError, SyntaxError, TypeError):
            return None
        if key == "max_pages" and isinstance(parsed, int):
            args[key] = parsed
            continue
        return None

    if mapped == "web_search":
        query = args.get("query")
        if not query:
            return None
        payload = {"query": query}
        for key in ("time_filter", "freshness", "max_pages"):
            if key in args:
                payload[key] = args[key]
        if len(payload) == 1:
            return ToolBlock("web_search", query)
        return ToolBlock("web_search", json.dumps(payload))

    url = args.get("url")
    if not url:
        return None
    return ToolBlock("web_fetch", url)



def _parse_misfenced_read_file_lookup(content: str, *, allow_shell_style: bool = False) -> Optional[ToolBlock]:
    """Recover simple read_file calls wrapped in python/bash fences."""
    stripped = content.strip()
    if not stripped:
        return None

    try:
        module = ast.parse(stripped, mode="exec")
    except SyntaxError:
        module = None
    if module and len(module.body) == 1 and isinstance(module.body[0], ast.Expr):
        call = module.body[0].value
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
            if call.func.id.lower() != "read_file" or len(call.args) > 1:
                return None
            args = {}
            if call.args:
                path = _literal_string(call.args[0])
                if not path:
                    return None
                args["path"] = path
            allowed = {"path", "file", "file_path", "offset", "limit"}
            for keyword in call.keywords:
                if keyword.arg not in allowed:
                    return None
                key = "path" if keyword.arg in ("file", "file_path") else keyword.arg
                if key == "path":
                    path = _literal_string(keyword.value)
                    if not path:
                        return None
                    args["path"] = path
                    continue
                try:
                    value = ast.literal_eval(keyword.value)
                except (ValueError, SyntaxError, TypeError):
                    return None
                if not isinstance(value, int) or value < 0:
                    return None
                args[key] = value
            if not args.get("path"):
                return None
            from src.tool_schemas import function_call_to_tool_block
            return function_call_to_tool_block("read_file", json.dumps(args))

    if not allow_shell_style:
        return None
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    match = re.fullmatch(r"read_file\s+(.+)", lines[0], re.IGNORECASE)
    if not match:
        return None
    path = match.group(1).strip()
    if not path:
        return None
    if path.startswith("{"):
        try:
            args = json.loads(path)
        except json.JSONDecodeError:
            return None
        if not isinstance(args, dict):
            return None
        normalized = {}
        raw_path = args.get("path") or args.get("file") or args.get("file_path")
        if isinstance(raw_path, str) and raw_path.strip():
            normalized["path"] = raw_path.strip()
        for key in ("offset", "limit"):
            value = args.get(key)
            if isinstance(value, int) and value >= 0:
                normalized[key] = value
        if not normalized.get("path"):
            return None
        from src.tool_schemas import function_call_to_tool_block
        return function_call_to_tool_block("read_file", json.dumps(normalized))
    if len(path) >= 2 and path[0] == path[-1] and path[0] in "'\"":
        path = path[1:-1].strip()
    if not path:
        return None
    return ToolBlock("read_file", path)


def _coerce_raw_web_query(value) -> Optional[str]:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return None


def _raw_web_json_to_tool_block(payload) -> Optional[ToolBlock]:
    if not isinstance(payload, dict):
        return None
    if set(payload) - _RAW_WEB_JSON_ALLOWED_KEYS:
        return None

    query = _coerce_raw_web_query(payload.get("query"))
    if not query:
        query = _coerce_raw_web_query(payload.get("queries"))
    if not query:
        return None

    content = {"query": query}
    for key in ("time_filter", "freshness"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip().lower() in ("day", "week", "month", "year"):
            content[key] = value.strip().lower()

    max_pages = payload.get("max_pages")
    if isinstance(max_pages, int) and 1 <= max_pages <= 10:
        content["max_pages"] = max_pages

    if len(content) == 1:
        return ToolBlock("web_search", query)
    return ToolBlock("web_search", json.dumps(content))


def _parse_raw_web_json_lookup(text: str) -> Optional[tuple[ToolBlock, tuple[int, int]]]:
    """Recover local text-model web_search calls emitted as prose + bare JSON.

    Some non-native tool models leak the intended call as:

        Need to do web_search for ...
        {"query": "...", "time_filter": "week"}

    Keep this narrower than fenced/tool markup: it only runs when a known web
    tool name appears shortly before a JSON object shaped like web_search args.
    """
    if not isinstance(text, str):
        return None

    decoder = json.JSONDecoder()
    for mention in _RAW_WEB_JSON_TOOL_RE.finditer(text):
        search_start = mention.end()
        search_end = min(len(text), search_start + 1200)
        for brace in re.finditer(r"\{", text[search_start:search_end]):
            start = search_start + brace.start()
            try:
                parsed, end = decoder.raw_decode(text[start:])
            except json.JSONDecodeError:
                continue
            block = _raw_web_json_to_tool_block(parsed)
            if block:
                return block, (start, start + end)
    return None


def _looks_like_openai_tool_call_blob(value) -> bool:
    """Return True for raw OpenAI-style tool-call JSON leaked as text."""
    if isinstance(value, list):
        return bool(value) and all(_looks_like_openai_tool_call_blob(item) for item in value)
    if not isinstance(value, dict):
        return False
    fn = value.get("function")
    if isinstance(fn, dict) and isinstance(fn.get("name"), str):
        return True
    return False


def _raw_openai_tool_call_to_block(value) -> Optional[ToolBlock]:
    if isinstance(value, list):
        for item in value:
            block = _raw_openai_tool_call_to_block(item)
            if block:
                return block
        return None
    if not isinstance(value, dict):
        return None
    fn = value.get("function")
    if not isinstance(fn, dict):
        return None
    name = str(fn.get("name") or "").strip()
    if not name:
        return None
    tool_type = _TOOL_NAME_MAP.get(name, name)
    raw_args = fn.get("arguments") or {}
    if isinstance(raw_args, str) and not raw_args.strip():
        raw_args = {}
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except (json.JSONDecodeError, TypeError):
        # Broken arguments (e.g. a cut `{"slot":`) are not a call with empty
        # arguments: running it would act on values the model never chose.
        return None
    if not isinstance(args, dict):
        return None
    # Common local-model typo seen in raw OpenAI JSON leaks.
    if "text" not in args and "tex" in args:
        args["text"] = args.get("tex")

    if tool_type.startswith("mcp__"):
        from src.mcp_family import canonical
        tool_type = canonical(tool_type)
        block = ToolBlock(tool_type, json.dumps(args) if args else "{}")
        recorder = text_observer()
        if recorder is not None:
            recorder.capture("text", tool_type, raw_args, block)
        return block
    if name in BUILTIN_EMAIL_TOOLS:
        return ToolBlock(f"mcp__email__{name}", json.dumps(args) if args else "{}")
    if tool_type not in TOOL_TAGS:
        return None

    if tool_type == "bash":
        content = args.get("command", "")
    elif tool_type == "python":
        content = args.get("code", "")
    elif tool_type == "web_search":
        content = args.get("query", "")
        queries = args.get("queries")
        if not content and isinstance(queries, list) and queries:
            content = str(queries[0])
        elif not content and queries:
            content = str(queries)
        tf = args.get("time_filter")
        if content and isinstance(tf, str) and tf in ("day", "week", "month", "year"):
            content = json.dumps({"query": content, "time_filter": tf})
    elif tool_type == "web_fetch":
        content = args.get("url") or args.get("domain") or ""
    elif tool_type == "read_file":
        content = json.dumps(args) if (args.get("offset") or args.get("limit")) else args.get("path", "")
    elif tool_type in ("grep", "glob", "ls", "edit_file"):
        content = json.dumps(args) if args else "{}"
    elif tool_type == "write_file":
        content = args.get("path", "") + "\n" + args.get("content", "")
    elif tool_type == "create_document":
        parts = [args.get("title", "Untitled")]
        if args.get("language"):
            parts.append(args["language"])
        parts.append(args.get("content", ""))
        content = "\n".join(parts)
    elif tool_type == "update_document":
        content = args.get("content", "")
    elif tool_type in ("edit_document", "suggest_document"):
        marker = "SUGGEST" if tool_type == "suggest_document" else "REPLACE"
        blocks = []
        for edit in args.get("suggestions" if tool_type == "suggest_document" else "edits", []) or []:
            if not isinstance(edit, dict):
                continue
            block = f'<<<FIND>>>\n{edit.get("find", "")}\n<<<{marker}>>>\n{edit.get("replace", "")}'
            if tool_type == "suggest_document":
                block += f'\n<<<REASON>>>\n{edit.get("reason", "")}'
            blocks.append(block + "\n<<<END>>>")
        content = "\n".join(blocks)
    elif tool_type in ("search_chats", "search_project_chats"):
        content = args.get("query", "")
        for bound in ("after", "before"):
            if args.get(bound):
                content += f"\n{bound}: {args[bound]}"
    elif tool_type in ("project_context", "manage_project_context", "project_workspace", "manage_teach_mode",
                       "capability_health", "branch_futures"):
        content = json.dumps(args)
    elif tool_type == "chat_with_model":
        content = args.get("model", "") + "\n" + args.get("message", "")
    elif tool_type == "create_session":
        content = args.get("name", "Untitled") + "\n" + args.get("model", "")
    elif tool_type == "list_sessions":
        content = args.get("filter", "")
    elif tool_type == "send_to_session":
        content = args.get("session_id", "") + "\n" + args.get("message", "")
    elif tool_type == "pipeline":
        content = json.dumps({"steps": args.get("steps", [])})
    elif tool_type == "manage_session":
        action = args.get("action", "")
        if action == "list":
            keyword = args.get("keyword", "") or args.get("value", "")
            content = "list" + (("\n" + keyword) if keyword and keyword.lower() != "current" else "")
        else:
            content = action + "\n" + args.get("session_id", "current")
            if args.get("value"):
                content += "\n" + args["value"]
    elif tool_type == "manage_memory":
        action = args.get("action", "")
        if action == "add":
            content = "add\n" + str(args.get("text", ""))
            if args.get("category"):
                content += "\n" + str(args["category"])
        elif action == "edit":
            content = "edit\n" + str(args.get("memory_id", "")) + "\n" + str(args.get("text", ""))
        elif action == "delete":
            content = "delete\n" + str(args.get("memory_id", ""))
        elif action == "search":
            content = "search\n" + str(args.get("text", ""))
        elif action == "list":
            content = "list" + (("\n" + str(args["category"])) if args.get("category") else "")
        else:
            content = action
    elif tool_type == "ui_control":
        action = args.get("action", "")
        name_arg = args.get("name", "")
        value = args.get("value", "")
        if action == "open_panel":
            content = f"open_panel {name_arg or value}"
        elif action == "toggle":
            content = f"toggle {name_arg} {value}"
        else:
            content = action
    elif tool_type in ("manage_tasks", "manage_skills", "api_call", "manage_endpoints",
                       "manage_mcp", "manage_webhooks", "manage_tokens",
                       "manage_documents", "manage_settings", "manage_notes",
                       "manage_research", "manage_bg_jobs"):
        content = json.dumps(args)
    elif tool_type in ("get_workspace", "list_models"):
        content = args.get("filter", "") if tool_type == "list_models" else ""
    else:
        content = json.dumps(args) if args else ""
    return ToolBlock(tool_type, str(content or ""))


def _raw_openai_tool_call_to_blocks(value) -> List[ToolBlock]:
    """Every convertible call in a leaked blob, in order (a list may hold several)."""
    if isinstance(value, list):
        out: List[ToolBlock] = []
        for item in value:
            out.extend(_raw_openai_tool_call_to_blocks(item))
        return out
    block = _raw_openai_tool_call_to_block(value)
    return [block] if block else []


def _markdown_fence_spans(text: str) -> List[Tuple[int, int]]:
    """(start, end) of every closed ``` fence, paired forward in one pass."""
    spans: List[Tuple[int, int]] = []
    opener = None
    for m in re.finditer(r"```", text):
        if opener is None:
            opener = m.start()
        else:
            spans.append((opener, m.end()))
            opener = None
    return spans


def _parse_raw_openai_tool_calls_json(text: str, skip_fenced: bool = False) -> List[ToolBlock]:
    """All raw OpenAI-style tool calls leaked as text.

    Mirrors the forward scan of `_strip_raw_openai_tool_call_json`: every call
    in an array and every separate call object is returned, so nothing the
    cleaner removes from the prose is silently dropped from execution.

    With `skip_fenced`, a call written inside a Markdown fence is an
    illustrative example and is not returned next to calls written outside
    fences. When every call found is fenced they are all returned, as before.
    """
    if not isinstance(text, str) or '"function"' not in text:
        return []
    decoder = json.JSONDecoder()
    fences = _markdown_fence_spans(text) if skip_fenced else []
    blocks: List[ToolBlock] = []
    fenced_blocks: List[ToolBlock] = []
    pos = 0
    for match in re.finditer(r"[\[{]", text):
        start = match.start()
        if start < pos:
            continue
        try:
            parsed, rel_end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        found = _raw_openai_tool_call_to_blocks(parsed)
        if found:
            if any(a <= start < b for a, b in fences):
                fenced_blocks.extend(found)
            else:
                blocks.extend(found)
            pos = start + rel_end
    return blocks or fenced_blocks


def _parse_raw_openai_tool_call_json(text: str) -> Optional[ToolBlock]:
    blocks = _parse_raw_openai_tool_calls_json(text)
    return blocks[0] if blocks else None


def _strip_raw_openai_tool_call_json(text: str) -> str:
    """Strip raw JSON tool calls such as {"function": {...}, "type": "function"}.

    Some local models emit native tool-call JSON into assistant text. The agent
    can still parse/execute it through the native path, but the raw payload must
    not render or persist as prose.
    """
    if not isinstance(text, str) or '"function"' not in text:
        return text
    decoder = json.JSONDecoder()
    pieces = []
    pos = 0
    changed = False
    for match in re.finditer(r"[\[{]", text):
        start = match.start()
        if start < pos:
            continue
        try:
            parsed, rel_end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        end = start + rel_end
        if not _looks_like_openai_tool_call_blob(parsed):
            continue
        pieces.append(text[pos:start])
        pos = end
        changed = True
        # Common broken local-model suffix: a standalone ] before a role marker.
        while pos < len(text) and text[pos] in " \t\r\n":
            pos += 1
        if pos < len(text) and text[pos] == "]":
            pos += 1
    if not changed:
        return text
    pieces.append(text[pos:])
    return "".join(pieces)

def _parse_tool_call_block(raw: str) -> Optional[ToolBlock]:
    """Parse a [TOOL_CALL] block into a ToolBlock.

    Handles formats like:
      {tool => "shell", args => {--command "ls -la"}}
      {tool: "shell", command: "ls -la"}
    """
    # Try to extract tool name
    tool_match = re.search(r'tool\s*(?:=>|:|=)\s*["\']?(\w+)["\']?', raw, re.IGNORECASE)
    if not tool_match:
        return None

    tool_name = tool_match.group(1).lower()
    # Fall back to the raw name when it's a real tool but not in the alias
    # map, so known tools (e.g. manage_calendar) aren't silently dropped.
    mapped = _TOOL_NAME_MAP.get(tool_name) or (tool_name if tool_name in TOOL_TAGS else None)
    if not mapped:
        return None

    # Extract the command/content — try several patterns
    content = None

    # Pattern: --command "value" or --command 'value'
    cmd_match = re.search(r'--command\s+["\'](.+?)["\']', raw, re.DOTALL)
    if cmd_match:
        content = cmd_match.group(1)

    # Pattern: command => "value" or command: "value"
    if not content:
        cmd_match = re.search(r'command\s*(?:=>|:|=)\s*["\'](.+?)["\']', raw, re.DOTALL)
        if cmd_match:
            content = cmd_match.group(1)

    # Pattern: args => {content} — extract everything inside the nested braces.
    # Find the opener, then take through the LAST `}` (rfind). Equivalent to the
    # greedy `\{([\s\S]*)\}` capture, but the bounded opener + rfind avoids
    # finditer rescanning from every `args:{` opener (CodeQL py/polynomial-redos).
    if not content:
        am = _ARGS_BRACE_OPEN_RE.search(raw)
        close = raw.rfind('}')
        if am and close >= am.end():
            inner = raw[am.end():close].strip()
            # Strip quotes and key prefixes
            inner = re.sub(r'^--?\w+\s+', '', inner)
            inner = inner.strip('\'"')
            if inner:
                content = inner

    # Pattern: query/path/code => "value"
    if not content:
        for key in ("query", "path", "code", "content", "text", "file"):
            m = re.search(rf'{key}\s*(?:=>|:|=)\s*["\'](.+?)["\']', raw, re.DOTALL)
            if m:
                content = m.group(1)
                break

    # Last resort: take everything after the tool declaration
    if not content:
        rest = raw[tool_match.end():].strip()
        rest = re.sub(r'^[,;]\s*', '', rest)
        rest = rest.strip('{} \t\n\'"')
        if rest:
            content = rest

    if content:
        return ToolBlock(mapped, content.strip())
    return None


def _parse_xml_invoke(name, body) -> Optional[ToolBlock]:
    """Parse an <invoke name="tool"><parameter ...>...</parameter></invoke> call.

    Delegates content-shaping to function_call_to_tool_block — the SAME
    converter used for native function calls — so the full tool set (every
    name in TOOL_TAGS, plus email + MCP tools) and the correct per-tool
    content format are handled in ONE place. The previous version duplicated
    a partial, hand-maintained tool-name map plus a `key: value` serializer:
    any tool missing from that map (e.g. `manage_calendar`) was silently
    dropped, and JSON-arg tools got an unparseable `k: v` blob. Both bugs
    made deepseek's DSML `create_event` calls vanish with no execution.
    """
    # Lowercase the tool name: models often emit capitalized invoke names
    # (e.g. <invoke name="Bash">) and function_call_to_tool_block matches
    # case-sensitively against the lowercase _TOOL_NAME_MAP / TOOL_TAGS, so a
    # raw capitalized name would be silently dropped.
    tool_name = name.lower()
    recorder = text_observer()
    measured = recorder is not None and recorder.tracks(tool_name)
    raw = {}
    params = {}
    for pname, pval in _iter_named_blocks(body, _XML_PARAM_OPEN_RE, _XML_PARAM_CLOSE_RE):
        params[pname] = pval.strip()
        if measured:
            raw[pname] = pval
    # Local import to avoid a circular import at module load.
    from src.tool_schemas import function_call_to_tool_block
    block = function_call_to_tool_block(tool_name, json.dumps(params))
    if measured:
        recorder.capture("text", tool_name, raw, block, rejected=block is None)
    return block


# Qwen3-Coder (and Qwen3-Coder-Next) native text format, as produced by the
# model's own chat template:
#   <tool_call>
#   <function=read_file>
#   <parameter=path>
#   static/js/projects.js
#   </parameter>
#   </function>
#   </tool_call>
# Ollama parses it into structured tool_calls ONLY when the wrapper is intact;
# a dropped/garbled <tool_call> opener leaves the whole call in `content` as
# text — the turn then "ends" with the model having done nothing (observed on
# qwen3-coder:30b via /v1). Parse it here so the call still executes.
_QWEN_FUNCTION_RE = re.compile(
    r"<function\s*=\s*[\"']?([A-Za-z0-9_.:\-]+)[\"']?\s*>(.*?)(?:</function>|(?=<function\s*=)|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_QWEN_PARAM_RE = re.compile(
    r"<parameter\s*=\s*[\"']?([A-Za-z0-9_.\-]+)[\"']?\s*>(.*?)(?:</parameter>|(?=<parameter\s*=)|(?=</function>)|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def _coerce_qwen_param(value: str):
    """Qwen writes every parameter as text; recover JSON scalars/objects so
    integer/bool/array schemas (offset, limit, replace_all, todos) validate."""
    v = value.strip()
    if v == "":
        return v
    low = v.lower()
    if low in ("true", "false"):
        return low == "true"
    if re.fullmatch(r"-?\d+", v):
        try:
            return int(v)
        except ValueError:
            return v
    if v[:1] in ("{", "["):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            return v
    return v


def _iter_qwen_function_calls(text: str):
    """Yield the name, parsed and received parameters of each text call."""
    for m in _QWEN_FUNCTION_RE.finditer(text or ""):
        name = (m.group(1) or "").strip()
        body = m.group(2) or ""
        if not name:
            continue
        params = {}
        raw = {}
        recorder = text_observer()
        measured = recorder is not None and recorder.tracks(name.lower())
        for pm in _QWEN_PARAM_RE.finditer(body):
            pname = (pm.group(1) or "").strip()
            if pname:
                value = pm.group(2) or ""
                params[pname] = _coerce_qwen_param(value)
                if measured:
                    raw[pname] = value
        yield name, params, raw


def _parse_qwen_function_call(name: str, params: dict, raw: dict) -> Optional[ToolBlock]:
    tool_name = name.lower()
    from src.tool_schemas import function_call_to_tool_block
    block = function_call_to_tool_block(tool_name, json.dumps(params, ensure_ascii=False))
    recorder = text_observer()
    if recorder is not None:
        recorder.capture("text", tool_name, raw, block, rejected=block is None)
    return block


def _strip_qwen_function_markup(text: str) -> str:
    """Remove leaked <function=…> call markup (and dangling wrappers) from
    display text."""
    if "<function" not in (text or "").lower():
        return text
    out = _QWEN_FUNCTION_RE.sub("", text)
    out = re.sub(r"</?tool_call>", "", out, flags=re.IGNORECASE)
    return out


def _parse_xml_direct_tool(name, body) -> Optional[ToolBlock]:
    """Parse direct XML tool tags inside <tool_call>.

    Some local models emit:
      <tool_call><web_search>query</web_search></tool_call>
    instead of the invoke/parameter shape:
      <tool_call><invoke name="web_search"><parameter name="query">query</parameter></invoke></tool_call>
    Keep this as an adapter to the canonical function-call converter so aliases
    and per-tool argument formatting stay in one place.
    """
    tool_name = name.lower().replace("-", "_")
    if tool_name in {"invoke", "parameter", "tool_call", "function_call"}:
        return None
    mapped = _TOOL_NAME_MAP.get(tool_name) or (tool_name if tool_name in TOOL_TAGS else None)
    if not mapped:
        return None
    body = body.strip()
    if not body:
        return None
    try:
        params = json.loads(body)
        if not isinstance(params, dict):
            params = {}
    except json.JSONDecodeError:
        if mapped == "web_search":
            params = {"query": body}
        elif mapped == "web_fetch":
            params = {"url": body}
        elif mapped == "bash":
            params = {"command": body}
        elif mapped == "python":
            params = {"code": body}
        elif mapped in ("read_file", "write_file"):
            params = {"path": body}
        else:
            params = {"content": body}
    from src.tool_schemas import function_call_to_tool_block
    return function_call_to_tool_block(mapped, json.dumps(params))


def _looks_like_json_body(body: str) -> bool:
    """True when a <tool_call> wrapper body is JSON, not XML markup."""
    return body.lstrip()[:1] in ("{", "[")


def _parse_json_tool_call_body(body: str, *, report_invalid: bool = True) -> Optional[ToolBlock]:
    """Parse a Qwen/Hermes text-mode wrapper body: bare JSON inside <tool_call>.

      <tool_call>
      {"name": "bash", "arguments": {"command": "mkdir -p agent-test"}}
      </tool_call>

    Strict by design (issue #5187 / tracker #5333): the body must decode to an
    object with a string "name", and "arguments" — when present — must itself
    be an object. Anything else returns None rather than being coerced, so a
    malformed call is dropped instead of dispatching with mangled arguments.
    raw_decode tolerates trailing chatter after the JSON object; the trailing
    text is never scanned for tool markup. Conversion goes through
    function_call_to_tool_block so aliases and per-tool argument formatting
    stay identical to the XML invoke path.
    """
    stripped = body.strip()
    if not stripped.startswith("{"):
        return None
    recorder = text_observer()
    try:
        parsed, _end = json.JSONDecoder().raw_decode(stripped)
    except json.JSONDecodeError:
        if recorder is not None and report_invalid:
            # Standard wrappers put the name in the first member. Avoid
            # guessing a tool from argument text if the name is not readable.
            name = re.match(r'\{\s*"name"\s*:\s*"([\w-]+)"', stripped)
            if name:
                recorder.capture("text", name[1].lower(), stripped, None, rejected=True,
                                 raw_context="wrapped_call")
        return None
    if not isinstance(parsed, dict):
        return None
    name = parsed.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    if "arguments" in parsed and not isinstance(parsed["arguments"], dict):
        if recorder is not None and report_invalid:
            recorder.capture("text", name.strip().lower(), parsed["arguments"], None, rejected=True)
        return None
    args = parsed.get("arguments", {})
    from src.tool_schemas import function_call_to_tool_block
    tool = name.strip().lower()
    block = function_call_to_tool_block(tool, json.dumps(args))
    if recorder is not None:
        recorder.capture("text", tool, args, block, rejected=block is None)
    return block


def _iter_stepfun_tool_calls(text: str):
    """Yield StepFun native tool-call token bodies without regex backtracking."""
    pos = 0
    while True:
        start = text.find(_STEPFUN_CALL_BEGIN, pos)
        if start < 0:
            return
        name_start = start + len(_STEPFUN_CALL_BEGIN)
        sep = text.find(_STEPFUN_CALL_SEP, name_start)
        if sep < 0:
            return
        end = text.find(_STEPFUN_CALL_END, sep + len(_STEPFUN_CALL_SEP))
        if end < 0:
            return
        raw_name = text[name_start:sep].strip()
        body = text[sep + len(_STEPFUN_CALL_SEP):end].strip()
        if raw_name and len(raw_name) <= 128:
            yield raw_name, body
        pos = end + len(_STEPFUN_CALL_END)


def _strip_stepfun_tool_markup(text: str) -> str:
    """Remove StepFun tool-call token blocks and wrappers using literal scans."""
    out = []
    pos = 0
    while True:
        start = text.find(_STEPFUN_CALL_BEGIN, pos)
        if start < 0:
            out.append(text[pos:])
            break
        end = text.find(_STEPFUN_CALL_END, start + len(_STEPFUN_CALL_BEGIN))
        if end < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        pos = end + len(_STEPFUN_CALL_END)
    cleaned = "".join(out)
    return cleaned.replace(_STEPFUN_CALLS_BEGIN, "").replace(_STEPFUN_CALLS_END, "")


def _strip_bare_invoke_markup(text: str) -> str:
    """Remove bare <invoke ...>...</invoke> blocks without regex backtracking."""
    out = []
    pos = 0
    while True:
        start = text.lower().find("<invoke", pos)
        if start < 0:
            out.append(text[pos:])
            break
        tag_end = text.find(">", start)
        if tag_end < 0:
            out.append(text[pos:])
            break
        close = text.lower().find("</invoke>", tag_end + 1)
        if close < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        pos = close + len("</invoke>")
    return "".join(out)


def _parse_stepfun_tool_call(tool_name: str, body: str) -> Optional[ToolBlock]:
    """Parse StepFun native tool-call tokens into an Faustus ToolBlock."""
    tool_name = tool_name.lower().replace("-", "_").replace(".", "_")
    mapped = _TOOL_NAME_MAP.get(tool_name) or (tool_name if tool_name in TOOL_TAGS else None)
    if not mapped:
        return None
    body = (body or "").strip()
    if not body:
        return None
    try:
        params = json.loads(body)
        if not isinstance(params, dict):
            params = {}
    except json.JSONDecodeError:
        if mapped == "web_search":
            params = {"query": body}
        elif mapped == "web_fetch":
            params = {"url": body}
        elif mapped == "bash":
            params = {"command": body}
        elif mapped == "python":
            params = {"code": body}
        elif mapped in ("read_file", "write_file"):
            params = {"path": body}
        else:
            params = {"content": body}
    from src.tool_schemas import function_call_to_tool_block
    return function_call_to_tool_block(mapped, json.dumps(params))


def _parse_tool_code_block(raw: str) -> Optional[ToolBlock]:
    """Parse a <tool_code>{tool => 'name', args => '...'}</tool_code> block (MiniMax style)."""
    # Extract tool name
    tool_match = re.search(r"tool\s*=>\s*['\"](\S+?)['\"]", raw)
    if not tool_match:
        return None
    tool_name = tool_match.group(1).lower().replace('-', '_')
    # Strip MCP prefixes like "mcp__server__" or "cli-mcp-server-"
    for prefix in ("mcp__", "cli_mcp_server_", "desktop_commander_", "mcp_code_executor_"):
        if tool_name.startswith(prefix):
            tool_name = tool_name[len(prefix):]
            break

    mapped = _TOOL_NAME_MAP.get(tool_name)

    # Extract args content
    args_match = re.search(r"args\s*=>\s*['\"]?\s*([\s\S]*?)\s*['\"]?\s*$", raw, re.DOTALL)
    args_body = args_match.group(1).strip().strip("'\"") if args_match else ""

    # Parse XML params inside args (e.g. <command>ls</command>). Forward-only
    # backref scan so a `<x><x>...` opener flood can't drive the O(n^2) lazy
    # rescan (CodeQL py/polynomial-redos); see _iter_backref_blocks.
    xml_params = {}
    for pname, pval in _iter_backref_blocks(args_body, _TOOL_CODE_PARAM_OPEN_RE, _TOOL_CODE_PARAM_CLOSE_ANY_RE):
        xml_params[pname] = pval.strip()

    # When the model gave structured params, hand them to the canonical
    # converter (same as native calls + <invoke>) so the full tool set and
    # correct per-tool content format apply — not a partial map + k:v blob.
    if xml_params:
        from src.tool_schemas import function_call_to_tool_block
        block = function_call_to_tool_block(mapped or tool_name, json.dumps(xml_params))
        if block:
            return block

    # No structured params: args_body is a raw single value (e.g. a bash
    # command). Keep the freeform special-casing for the simple tools.
    if mapped:
        if mapped == "bash":
            content = xml_params.get("command", args_body)
        elif mapped == "python":
            content = xml_params.get("code", args_body)
        elif mapped == "web_search":
            content = xml_params.get("query", args_body)
        elif mapped == "web_fetch":
            content = xml_params.get("url", args_body)
        elif mapped in ("read_file", "write_file"):
            content = xml_params.get("path", xml_params.get("file_path", args_body))
        else:
            content = "\n".join(f"{k}: {v}" for k, v in xml_params.items()) if xml_params else args_body
        if content:
            return ToolBlock(mapped, content.strip())
    elif tool_name and args_body:
        # Unknown tool — try as MCP tool call
        content = "\n".join(f"{k}: {v}" for k, v in xml_params.items()) if xml_params else args_body
        return ToolBlock(tool_name, content.strip())
    return None

def _parse_gemma_tool_call(tool_name: str, body: str) -> Optional[ToolBlock]:
    """Parse a Gemma-style call:tool_name{...} block into a ToolBlock."""
    tool_name = tool_name.strip().lower().replace("-", "_")
    body = body.strip()
    if not body:
        return None

    raw = body
    # Replace custom Gemma string delimiters with standard quotes
    body = body.replace('<|"|>', '"').replace('<|"', '"').replace('"|>', '"')

    # Try standard JSON parsing
    params = {}
    try:
        params = json.loads(body)
        if not isinstance(params, dict):
            params = {}
    except json.JSONDecodeError:
        # Try unquoted keys repair: e.g. {query: "..."} -> {"query": "..."}
        try:
            repaired = re.sub(r'([{,]\s*)(\w+)\s*:', r'\1"\2":', body)
            params = json.loads(repaired)
            if not isinstance(params, dict):
                params = {}
        except Exception:
            # Simple regex key-value extraction fallback
            params = {}
            for m in re.finditer(r'(\w+)\s*:\s*["\']?(.*?)["\']?(?=\s*,\s*\w+\s*:|\s*\})', body):
                k = m.group(1)
                v = m.group(2).strip()
                params[k] = v

    from src.tool_schemas import function_call_to_tool_block
    block = function_call_to_tool_block(tool_name, json.dumps(params))
    recorder = text_observer()
    if recorder is not None:
        recorder.capture("text", tool_name, raw, block, rejected=block is None)
    return block


def _parse_function_model_call(body: str) -> Optional[ToolBlock]:
    """Parse <function_model><function_call>tool</...><parameters>...</...>."""
    name_match = _FUNCTION_MODEL_NAME_RE.search(body or "")
    if not name_match:
        return None
    tool_name = name_match.group(1).strip().lower().replace("-", "_")
    params = "{}"
    for _ms, inner_start, inner_end, _me in _iter_delimited(
        body,
        _FUNCTION_MODEL_PARAMS_OPEN_RE,
        _FUNCTION_MODEL_PARAMS_CLOSE_RE,
    ):
        params = body[inner_start:inner_end].strip() or "{}"
        break
    from src.tool_schemas import function_call_to_tool_block
    block = function_call_to_tool_block(tool_name, params)
    recorder = text_observer()
    if recorder is not None:
        recorder.capture("text", tool_name, params, block, rejected=block is None)
    return block


def _iter_delimited(text, open_re, close_re):
    """Yield ``(match_start, inner_start, inner_end, match_end)`` for each
    non-overlapping ``open_re ... close_re`` pair, scanning strictly forward.

    For the lazy, non-nesting delimiters here this is equivalent to
    ``re.finditer`` of ``open_re([\\s\\S]*?)close_re`` (each opener pairs with
    the first closer after it; the next scan resumes past that closer), but it
    runs in O(n): the moment an opener has no reachable closer, no later opener
    can have one either, so we stop. ``re.finditer`` instead retries from every
    opener and rescans to end-of-string each time -> O(n^2) on attacker-
    controlled "many openers, no closer" model output (CodeQL py/polynomial-redos).

    A whole-string "is the closer present?" guard is not enough: a stale closer
    placed before an opener flood, or a closer with no matching inner delimiter
    (e.g. `[/TOOL_CALL]` but no `}`), keeps the guard true while every opener
    still rescans. Pairing each opener only with a closer *after* it closes both
    holes.
    """
    pos = 0
    while True:
        om = open_re.search(text, pos)
        if om is None:
            return
        cm = close_re.search(text, om.end())
        if cm is None:
            return
        yield om.start(), om.end(), cm.start(), cm.end()
        pos = cm.end()


def _strip_delimited(text: str, open_re, close_re) -> str:
    """Remove every ``open_re ... close_re`` span (forward-only; see
    _iter_delimited). Equivalent to ``open_re([\\s\\S]*?)close_re`` ``re.sub('')``
    for these delimiters, without the O(n^2) rescan on unclosed openers."""
    spans = list(_iter_delimited(text, open_re, close_re))
    if not spans:
        return text
    out = []
    last = 0
    for match_start, _inner_start, _inner_end, match_end in spans:
        out.append(text[last:match_start])
        last = match_end
    out.append(text[last:])
    return "".join(out)


def _iter_named_blocks(text, open_re, close_re):
    """Forward-only equivalent of ``open_re([\\s\\S]*?)close_re`` finditer where
    open_re captures a name in group 1: yield ``(name, body)``, pairing each
    opener with the first ``close_re`` after it. O(n) once no closer is reachable
    from an opener, no later opener has one either (see _iter_delimited), so
    untrusted opener floods can't drive the lazy O(n^2) rescan."""
    pos = 0
    while True:
        om = open_re.search(text, pos)
        if om is None:
            return
        cm = close_re.search(text, om.end())
        if cm is None:
            return
        yield om.group(1), text[om.end():cm.start()]
        pos = cm.end()


def _iter_xml_invoke(text):
    """Forward-only ``<invoke name="..">...</invoke>`` scan (see _iter_named_blocks)."""
    return _iter_named_blocks(text, _XML_INVOKE_OPEN_RE, _XML_INVOKE_CLOSE_RE)


def _iter_backref_blocks(text, open_re, close_any_re, ci=False):
    """Forward-only equivalent of an ``<tag>([\\s\\S]*?)</tag>`` backreference
    finditer (same-name open/close): yield ``(name, body)``, pairing each opener
    with the nearest following matching closer and skipping an opener whose
    closer is unreachable.

    Every closer is indexed by tag name in one linear pass, then each opener
    binary-searches its own name's closer positions. A flood of distinct unclosed
    tag names therefore stays O(n log n) rather than the lazy backref's O(n^2)
    suffix rescan (CodeQL py/polynomial-redos); per-name memoization alone left
    that distinct-name case quadratic. ``close_any_re`` matches ANY closer and
    captures its tag name in group 1; ``ci`` lowercases names for matching, since
    the original backref closer is case-insensitive under re.IGNORECASE."""
    norm = (lambda s: s.lower()) if ci else (lambda s: s)
    closer_starts = {}
    closer_ends = {}
    for cm in close_any_re.finditer(text):
        k = norm(cm.group(1))
        closer_starts.setdefault(k, []).append(cm.start())
        closer_ends.setdefault(k, []).append(cm.end())
    om = open_re.search(text)
    while om is not None:
        name = om.group(1)
        k = norm(name)
        resume = om.end()
        starts = closer_starts.get(k)
        if starts:
            i = bisect.bisect_left(starts, om.end())
            if i < len(starts):
                yield name, text[om.end():starts[i]]
                resume = closer_ends[k][i]
        om = open_re.search(text, resume)


def _iter_xml_direct(text):
    """Forward-only equivalent of ``_XML_DIRECT_TOOL_RE.finditer`` (see
    _iter_backref_blocks)."""
    return _iter_backref_blocks(text, _XML_DIRECT_OPEN_RE, _XML_DIRECT_CLOSE_ANY_RE, ci=True)


def parse_tool_blocks(
    text: str, skip_fenced: bool = False, *,
    rejections: Optional[List[TextToolCallRejection]] = None,
    panel_html: bool = False,
) -> List[ToolBlock]:
    """Extract executable tool blocks from LLM response text.

    When supplied, rejections collects shape-only diagnostics for malformed
    DSML calls. A rejected invocation never produces a ToolBlock.

    Supports multiple formats:
    1. ```bash ... ``` fenced code blocks (standard)
    2. [TOOL_CALL] ... [/TOOL_CALL] blocks (some models)
    3. XML-style <tool_call>/<invoke> blocks
    4. <tool_code> blocks (MiniMax-M2.5 style)
    5. StepFun Step-3 native <｜tool▁call▁begin｜> tokens
    6. DSML markup with literal delimiter-bounded parameters
    7. Non-native local model fallback: prose mentioning web_search followed by
       bare JSON args, e.g. {"query":"...", "time_filter":"week"}

    `skip_fenced`: when True, Pattern 1 (fenced ```bash/```python/```json code
    blocks) is not matched at all. Native function-calling models (GPT/Claude/
    Grok/Qwen3/DeepSeek-V, etc.) commonly write illustrative fenced examples in
    prose; for those models we trust the structured tool_calls channel for real
    invocations and treat a bare fence as display text rather than an action
    (issue #3222). Patterns 2-5 — explicit [TOOL_CALL]/<invoke>/<tool_code>/DSML
    markup that leaked into content as text — stay fully active regardless,
    since that markup is never an illustrative example and dropping it would
    silently lose real calls (e.g. DeepSeek-V falling back to DSML when it
    can't emit structured tool_calls).
    """
    prose, blocks = _separate_dsml(text, parse_calls=True, rejections=rejections, panel_html=panel_html)
    recorder = text_observer()
    for span in prose:
        for block in _parse_other_tool_blocks(span, skip_fenced):
            if reject_incomplete_patch(block.tool_type, block.content, rejections, panel_html=panel_html):
                if recorder is not None and recorder.tracks(block.tool_type):
                    recorder.rejected_block(block)
            else:
                blocks.append(block)
    return blocks


def _parse_other_tool_blocks(text, skip_fenced):
    blocks = []

    # Pattern 1: fenced code blocks (skipped when `skip_fenced` — see docstring).
    if not skip_fenced:
        for m in _TOOL_BLOCK_RE.finditer(text):
            call = _fenced_tool_call(m)
            if call is None:
                continue
            tag, content = call
            if not content:
                # An empty fence is still an unambiguous call for the email
                # tools — ```list_email_accounts``` with no body is a shape
                # local models really emit for no-arg tools. Dispatch with
                # empty args and let the tool's own validation answer;
                # silently dropping the call left models concluding email was
                # broken. Other tags (bash, python, ...) keep skipping: empty
                # content is nothing to run.
                if tag in BUILTIN_EMAIL_TOOLS:
                    blocks.append(ToolBlock(tag, ""))
                continue
            # If a code block's content is an <invoke> XML call (some models wrap
            # tool calls in ```python or ```xml fences), parse the invoke instead.
            if '<invoke' in content:
                for inv_name, inv_body in _iter_xml_invoke(content):
                    block = _parse_xml_invoke(inv_name, inv_body)
                    if block:
                        blocks.append(block)
                # This fenced block is <invoke> markup, not literal code. Whether or
                # not any call converted, never fall through to append the raw XML as
                # a python/bash block — e.g. a hyphenated/namespaced tool name that
                # _XML_INVOKE_RE's \w+ can't match would otherwise be executed as code.
                continue
            if tag in ("python", "bash"):
                block = (_parse_misfenced_web_lookup(content)
                         or _parse_misfenced_read_file_lookup(content, allow_shell_style=(tag == "bash")))
                if block:
                    blocks.append(block)
                    continue
            blocks.append(ToolBlock(tag, content))

    # Pattern 2: [TOOL_CALL] blocks (only if no fenced blocks found)
    # _iter_delimited scans the delimiter-bounded formats forward-only so
    # untrusted "many openers, no closer" output can't drive the O(n^2)
    # finditer rescan (ReDoS); see its docstring.
    if not blocks:
        for _ms, inner_start, inner_end, _me in _iter_delimited(
            text, _TOOL_CALL_OPEN_RE, _TOOL_CALL_CLOSE_RE
        ):
            block = _parse_tool_call_block(text[inner_start:inner_end])
            if block:
                blocks.append(block)

    # Pattern 3: XML-style <tool_call>/<invoke> blocks
    if not blocks:
        for tool_name, body in _iter_stepfun_tool_calls(text):
            block = _parse_stepfun_tool_call(tool_name, body)
            if block:
                blocks.append(block)
        if blocks:
            return blocks
        # Try wrapped: <tool_call><invoke ...>...</invoke></tool_call>
        # A wrapper body that is JSON (Qwen/Hermes text mode, issue #5187) is
        # parsed as JSON or dropped — never scanned by the XML iterators, so
        # XML-like text inside JSON argument values stays data instead of
        # selecting a different tool.
        json_body_seen = False
        last_closed = 0
        for _ms, inner_start, inner_end, last_closed in _iter_delimited(
            text, _XML_TOOL_CALL_OPEN_RE, _XML_TOOL_CALL_CLOSE_RE
        ):
            body = text[inner_start:inner_end]
            if _looks_like_json_body(body):
                json_body_seen = True
                block = _parse_json_tool_call_body(body)
                if block:
                    blocks.append(block)
                continue
            for inv_name, inv_body in _iter_xml_invoke(body):
                block = _parse_xml_invoke(inv_name, inv_body)
                if block:
                    blocks.append(block)
            if not blocks:
                for d_name, d_body in _iter_xml_direct(body):
                    block = _parse_xml_direct_tool(d_name, d_body)
                    if block:
                        blocks.append(block)
        # Some local models stream an opening <tool_call> wrapper and a
        # complete inner tool tag, but forget the closing </tool_call>.
        if not blocks:
            for m in _XML_OPEN_TOOL_CALL_RE.finditer(text):
                body = m.group(1)
                if _looks_like_json_body(body):
                    # Same fail-closed rule as above for an unclosed wrapper.
                    json_body_seen = True
                    # An earlier closed wrapper has already reported any rejection.
                    block = _parse_json_tool_call_body(body, report_invalid=m.start() >= last_closed)
                    if block:
                        blocks.append(block)
                    break
                for inv_name, inv_body in _iter_xml_invoke(body):
                    block = _parse_xml_invoke(inv_name, inv_body)
                    if block:
                        blocks.append(block)
                if blocks:
                    break
                for d_name, d_body in _iter_xml_direct(body):
                    block = _parse_xml_direct_tool(d_name, d_body)
                    if block:
                        blocks.append(block)
        # Try bare <invoke> without wrapper. Skipped when a JSON wrapper body
        # was seen but produced no block: this rescan covers the full text,
        # wrapper bodies included, and <invoke> markup inside a (possibly
        # malformed) JSON payload must stay data rather than dispatch.
        if not blocks and not json_body_seen:
            for inv_name, inv_body in _iter_xml_invoke(text):
                block = _parse_xml_invoke(inv_name, inv_body)
                if block:
                    blocks.append(block)

    # Pattern 3b: Qwen3-Coder <function=name><parameter=key>…</parameter></function>
    # leaked as text (wrapper missing or mangled). Explicit markup, never an
    # illustrative example, so it stays active even with skip_fenced.
    if not blocks and "<function" in text.lower() and "<parameter" in text.lower():
        for q_name, q_params, raw in _iter_qwen_function_calls(text):
            block = _parse_qwen_function_call(q_name, q_params, raw)
            if block:
                blocks.append(block)

    # Pattern 4: <tool_code> blocks (MiniMax-M2.5 style)
    if not blocks:
        for _ms, inner_start, inner_end, _me in _iter_delimited(
            text, _TOOL_CODE_OPEN_RE, _TOOL_CODE_CLOSE_RE
        ):
            block = _parse_tool_code_block(text[inner_start:inner_end])
            if block:
                blocks.append(block)

    # Pattern 4b: Gemma-style <|tool_call|> blocks
    if not blocks:
        for m in _GEMMA_TOOL_CALL_RE.finditer(text):
            tool_name = m.group(1)
            body = m.group(2)
            block = _parse_gemma_tool_call(tool_name, body)
            if block:
                blocks.append(block)

    # Pattern 4c: <function_model> wrapper from local MLX/Exo models.
    if not blocks:
        for _ms, inner_start, inner_end, _me in _iter_delimited(
            text, _FUNCTION_MODEL_OPEN_RE, _FUNCTION_MODEL_CLOSE_RE
        ):
            block = _parse_function_model_call(text[inner_start:inner_end])
            if block:
                blocks.append(block)

    # Pattern 4d: raw OpenAI-style tool-call JSON leaked as assistant text.
    # Example: {"function":{"arguments":"{\"action\":\"add\"}","name":"manage_memory"},"type":"function"}
    if not blocks:
        blocks.extend(_parse_raw_openai_tool_calls_json(text, skip_fenced))

    # Pattern 6: local text-model web_search call leaked as prose + bare JSON.
    if not blocks and not skip_fenced:
        raw_web_json = _parse_raw_web_json_lookup(text)
        if raw_web_json:
            blocks.append(raw_web_json[0])

    # Pattern 7: plain `ui_control open_panel notes` line. This commonly comes
    # from weaker native-tool models after reading the tool docs but failing to
    # emit the actual structured call.
    if not blocks:
        m = _PLAIN_UI_OPEN_PANEL_RE.search(text)
        if m:
            blocks.append(ToolBlock("ui_control", f"open_panel {m.group(1).lower()}"))

    return blocks


def strip_tool_blocks(text: str, skip_fenced: bool = False) -> str:
    """Remove executable tool blocks from text for clean display.

    `skip_fenced`: when True, fenced ```bash/```python/```json code blocks
    (Pattern 1) are left intact instead of being stripped. This must mirror
    whatever `skip_fenced` value `parse_tool_blocks` was called with for the
    same response: if a fence wasn't executed as a tool call (because it's an
    illustrative example from a native function-calling model), it shouldn't
    vanish from the persisted/displayed text either — otherwise the example
    streams once and then disappears on reload (issue #3222 follow-up).
    Patterns 2-5 + DSML markup are always stripped, since that markup should
    never reach the user regardless of whether it converted to a tool call.
    """
    prose, _ = _separate_dsml(text)
    text = "".join(prose)
    # Keep the executed-vs-illustrative fence distinction (only strip fences
    # that actually dispatched; leave example fences from native models inert
    # but visible), then remove [TOOL_CALL]{...}[/TOOL_CALL] markup.
    cleaned = text if skip_fenced else _TOOL_BLOCK_RE.sub(_strip_executed_fence, text)
    # Forward-only removal mirrors parse_tool_blocks: _strip_delimited pairs each
    # opener with a later closer and stops when none is reachable, so untrusted
    # output can't drive the O(n^2) lazy-rescan (ReDoS); see _iter_delimited.
    cleaned = _strip_delimited(cleaned, _TOOL_CALL_OPEN_RE, _TOOL_CALL_CLOSE_RE)
    cleaned = _strip_stepfun_tool_markup(cleaned)
    cleaned = _strip_delimited(cleaned, _XML_TOOL_CALL_OPEN_RE, _XML_TOOL_CALL_CLOSE_RE)
    cleaned = _XML_OPEN_TOOL_CALL_RE.sub('', cleaned)
    cleaned = _strip_delimited(cleaned, _TOOL_CODE_OPEN_RE, _TOOL_CODE_CLOSE_RE)
    cleaned = _GEMMA_TOOL_CALL_RE.sub('', cleaned)
    cleaned = _strip_delimited(cleaned, _FUNCTION_MODEL_OPEN_RE, _FUNCTION_MODEL_CLOSE_RE)
    cleaned = _strip_raw_openai_tool_call_json(cleaned)
    cleaned = _QWEN_ROLE_MARKER_RE.sub('', cleaned)
    cleaned = _QWEN_BARE_MARKER_RE.sub(' ', cleaned)
    if not skip_fenced:
        raw_web_json = _parse_raw_web_json_lookup(cleaned)
        if raw_web_json:
            _, (start, end) = raw_web_json
            cleaned = cleaned[:start] + cleaned[end:]
    cleaned = _PLAIN_UI_OPEN_PANEL_RE.sub("", cleaned)
    # Strip bare <invoke> blocks not wrapped in <tool_call>
    cleaned = _strip_bare_invoke_markup(cleaned)
    # Qwen3-Coder <function=…> markup that leaked as text (Pattern 3b).
    cleaned = _strip_qwen_function_markup(cleaned)
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
    return cleaned.strip()


def clean_reply_for_save(text: str) -> str:
    """The reply as it should be saved and shown once a turn ends: tool-call
    markup a model wrote as text (Qwen `<function=…>`, `<tool_call>` blocks,
    raw call JSON, role markers) removed, and runs of blank lines left by
    rounds with no prose folded to one. Code fences are left alone, since
    whether a fence ran as a tool is only known inside the turn."""
    raw = text or ""
    if not raw.strip():
        return ""
    cleaned = strip_tool_blocks(raw, skip_fenced=True)
    # The same narration written again round after round ("Voy a mirar el
    # workspace." ten times, one per round) is kept once. Only consecutive,
    # identical paragraphs outside code fences are folded.
    if "```" in cleaned:
        return cleaned
    paras = cleaned.split("\n\n")
    kept = [p for i, p in enumerate(paras) if i == 0 or p.strip() != paras[i - 1].strip()]
    return "\n\n".join(kept)
