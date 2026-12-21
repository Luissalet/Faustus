"""src/security_scan.py — static, table-driven security pre-scan for
third-party content Faustus is about to trust: an MCP server's command/args/
local script and the tool descriptions it advertises once connected, and an
imported skill's folder. Runs BEFORE the user approves/enables either one
(``routes/mcp/mcp_routes.py``'s manifest/approve flow, ``src.skill_import_
review``'s approve flow) — never after.

Deliberately dumb: no network call, no LLM, no code execution. It is a table
of regexes with a severity each, matched against text, plus a couple of
proximity checks (e.g. "was there an `eval(` near this `atob(`") that a
single regex cannot express cleanly. Environment findings distinguish a
single credential lookup from operations over the whole mapping and ignore
comments and literal examples when detecting these accesses in Python and
JavaScript source. Mixed text keeps its original content outside closed,
labelled code fences. A scanner that could itself be
tricked into running something is worse than none.

One exception to "no I/O beyond reading the files": a finding in a file
that is byte-for-byte the Hoard Link family library committed in the
user's own Hoard Link checkout is lowered to "low" (`_lower_family_library`).
That asks the checkout's git object store whether the blob exists
(`git cat-file --batch-check`); it never runs anything it scans.

Nothing here blocks anything by itself. It produces a `ScanResult` the
caller attaches to whatever the human is about to review; the one place that
turns "critical findings" into a hard stop is the approval route, gated by
the `security_scan_block_critical` setting (default True) and only when the
caller does not pass an explicit override.
"""

from __future__ import annotations

import ast
import hashlib
import io
import os
import re
import shutil
import subprocess
import tokenize
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from src.process_hidden import run_hidden

__all__ = [
    "Finding", "ScanResult", "SEVERITY_WEIGHT", "SEVERITY_ORDER",
    "scan_text", "scan_paths", "mask_secrets", "risk_level_for_score",
    "combine_results", "find_secrets", "reachable_sources",
]

# ── severities ───────────────────────────────────────────────────────────

SEVERITY_ORDER: Tuple[str, ...] = ("critical", "high", "medium", "low")
SEVERITY_WEIGHT: Dict[str, int] = {"critical": 40, "high": 22, "medium": 10, "low": 4}

# ── secret masking (applied to every snippet before it leaves this module) ─

_SECRET_PATTERNS: Tuple[re.Pattern, ...] = tuple(re.compile(p) for p in (
    r"AKIA[0-9A-Z]{16}",                                   # AWS access key id
    r"sk-[A-Za-z0-9]{20,}",                                 # OpenAI-shaped key
    r"gh[pousr]_[A-Za-z0-9]{20,}",                           # GitHub token
    r"xox[baprs]-[A-Za-z0-9-]{10,}",                         # Slack token
    r"(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----[^-]*-----END [A-Z ]*PRIVATE KEY-----",
    r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*['\"][^'\"\s]{6,}['\"]",
    r"\b[A-Za-z0-9+/]{40,}={0,2}\b",                        # generic long base64/hex-ish blob
))


def mask_secrets(text: str) -> str:
    """Replace anything that looks like a credential with a fixed-width mask.
    Applied to every snippet before it is returned — a finding must never be
    the thing that leaks the secret it is warning about."""
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: "****" + (m.group(0)[-4:] if len(m.group(0)) > 4 else ""), out)
    return out


_SECRET_KINDS: Tuple[str, ...] = (
    "aws_access_key", "api_key", "github_token", "slack_token", "private_key",
    "assigned_credential", "long_token_blob",
)


def find_secrets(text: str) -> List[Dict[str, Any]]:
    """Every credential-shaped string in `text`, as `{kind, line, preview}`.

    `preview` is already masked (`mask_secrets`), so the result is safe to store
    and show. Used by callers that need a yes/no plus evidence (the workflow
    `guard` node) rather than a full scan; it shares `_SECRET_PATTERNS` with
    `mask_secrets`, so what is masked and what is found can never drift."""
    out: List[Dict[str, Any]] = []
    if not text:
        return out
    for index, pat in enumerate(_SECRET_PATTERNS):
        for m in pat.finditer(text):
            if len(out) >= 50:
                return out
            out.append({"kind": _SECRET_KINDS[index],
                        "line": text.count("\n", 0, m.start()) + 1,
                        "preview": mask_secrets(m.group(0))})
    return out


_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _snippet(line: str, start_col: int, end_col: int, *, max_len: int = 160) -> str:
    line = _CTRL_RE.sub(" ", line).strip()
    if len(line) > max_len:
        # Keep the match roughly centered.
        lo = max(0, start_col - max_len // 2)
        line = ("…" if lo > 0 else "") + line[lo:lo + max_len] + "…"
    return mask_secrets(line)


# ── rules ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Rule:
    id: str
    category: str
    severity: str
    pattern: re.Pattern
    description: str
    # When set, the match is only kept if this second pattern is found
    # within `window` chars before or after the primary match — for rules
    # that need proximity ("a base64 blob THAT IS decoded and eval'd") that
    # a single regex expresses badly.
    requires_near: Optional[re.Pattern] = None
    window: int = 220
    # Categories/kinds this rule only fires for (e.g. prompt-injection rules
    # are pointless against a shell script). Empty = always applies.
    only_kinds: Tuple[str, ...] = ()


def _r(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern:
    return re.compile(pattern, flags)


_ENV_MAPPING = r"(?:os\s*\.\s*environb?|process\s*\.\s*env)\b"
_ENV_SECRET_NAME = r"(?:[a-z0-9_]*_)?(?:token|key|secret|password|passwd)"
_ENV_SECRET_LITERAL = rf"""(?:'{_ENV_SECRET_NAME}'|"{_ENV_SECRET_NAME}")"""
_ENV_RULES = {"CRED_ENV_SECRET_DUMP", "CRED_ENV_SECRET_READ"}
_ENV_REF = _r(rf"\b(?:{_ENV_MAPPING}|os\s*\.\s*getenvb?\b)")


_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", -1)
_PYTHON_EXTENSIONS = {".py", ".pyw"}
_JAVASCRIPT_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
_PYTHON_FENCE_NAMES = {"py", "python", "python3", "pyw"}
_JAVASCRIPT_FENCE_NAMES = {"javascript", "typescript", *(suffix[1:] for suffix in _JAVASCRIPT_EXTENSIONS)}
_FENCE_MARKER = re.compile(r" {0,3}(`{3,}|~{3,})")
_SSH_KEY_PATH = _r(r"\.ssh(?:/|\\{1,2})(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)\b")
_SSH_SEPARATORS = frozenset("'\"`)]},;|&<>")


@dataclass(frozen=True)
class _Literal:
    start: int
    end: int
    closed: bool = True


def _python_credentials(text: str):
    """Return comment and literal spans in character offsets, or None on a lexical error."""
    starts = [0, *(match.end() for match in re.finditer(r"\r\n?|\n", text))]
    comments, literals = [], []
    try:
        # Universal newlines keep tokenizer rows aligned with the original offsets.
        for token in tokenize.generate_tokens(io.StringIO(text, newline=None).readline):
            if token.type == tokenize.ERRORTOKEN:
                return None
            if token.type not in {tokenize.COMMENT, tokenize.STRING, _FSTRING_MIDDLE}:
                continue
            start = starts[token.start[0] - 1] + token.start[1]
            end = starts[token.end[0] - 1] + token.end[1]
            if token.type == tokenize.COMMENT:
                comments.append((start, end))
            elif token.type == _FSTRING_MIDDLE:
                literals.append(_Literal(start, end, text[end:end + 1] in {"'", '"'}))
            else:
                value = token.string.lstrip("rRbBuUfF")
                # Older tokenizers return an f-string as one opaque token.
                # Preserve potential accesses in its interpolation expressions.
                if "f" in token.string[:len(token.string) - len(value)].lower():
                    continue
                quote_size = 3 if value[:3] in {"'''", '"""'} else 1
                literals.append(_Literal(start + len(token.string) - len(value) + quote_size,
                                         end - quote_size))
    except (SyntaxError, UnicodeError, tokenize.TokenError):
        return None
    return comments, literals


def _javascript_credentials(text: str):
    """Follow comments, strings and nested template expressions in one pass."""
    comments, literals = [], []
    template_braces: list[int] = []
    quote = ""
    literal_start = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                if text[index - 1:index + 1] == "\r\n":
                    index += 1
                continue
            if char == quote:
                literals.append(_Literal(literal_start, index))
                quote = ""
            elif quote == "`" and text.startswith("${", index):
                literals.append(_Literal(literal_start, index, closed=False))
                template_braces.append(0)
                quote = ""
                index += 2
                continue
            elif quote != "`" and char in "\r\n\u2028\u2029":
                literals.append(_Literal(literal_start, index, closed=False))
                quote = ""
        elif char in "'\"`":
            quote = char
            literal_start = index + 1
        elif text.startswith("//", index) or (index == 0 and text.startswith("#!")):
            start = index
            index += 2
            while index < len(text) and text[index] not in "\r\n\u2028\u2029":
                index += 1
            comments.append((start, index))
            continue
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            stop = len(text) if end < 0 else end + 2
            comments.append((index, stop))
            index = stop
            continue
        elif template_braces:
            if char == "{":
                template_braces[-1] += 1
            elif char == "}":
                if template_braces[-1]:
                    template_braces[-1] -= 1
                else:
                    template_braces.pop()
                    quote = "`"
                    literal_start = index + 1
        index += 1
    if quote:
        literals.append(_Literal(literal_start, len(text), closed=False))
    return comments, literals


def _mixed_quoted_literals(text: str, *, json_quotes: bool = False):
    """Locate quoted SSH arguments without changing mixed text."""
    quote = nested_quote = ""
    start = index = 0
    while index < len(text):
        char = text[index]
        if not quote:
            if char in ('"' if json_quotes else "'\"`"):
                quote = char
                start = index + 1
            elif char == "\\" and text[index + 1:index + 2] in {"'", '"', "`"}:
                index += 1
        elif char == quote:
            yield _Literal(start, index, closed=not nested_quote)
            quote = nested_quote = ""
        elif char == "\\" and (json_quotes or quote != "'"):
            escaped = text[index + 1:index + 2]
            # A serialized argv entry can itself carry a shell-quoted argument.
            if json_quotes and escaped == '"' and nested_quote != "'":
                yield _Literal(start, index, closed=bool(nested_quote))
                nested_quote = "" if nested_quote else escaped
                start = index + 2
            index += 1
        elif json_quotes and char == "'":
            if nested_quote != '"':
                yield _Literal(start, index, closed=bool(nested_quote))
                nested_quote = "" if nested_quote else char
                start = index + 1
        elif not json_quotes and quote != "`" and char in "\r\n":
            yield _Literal(start, index, closed=False)
            quote = ""
        index += 1
    if quote:
        yield _Literal(start, len(text), closed=False)


def _credential_fences(text: str):
    """Yield the body offsets and language of closed, explicitly labelled fences."""
    if "```" not in text and "~~~" not in text:
        return
    marker = ""
    offset = body = opening = 0
    for line in text.splitlines(keepends=True):
        match = _FENCE_MARKER.match(line)
        if match:
            run = match[1]
            info = line[match.end():].strip()
            if marker:
                if run[0] == marker[0] and len(run) >= len(marker) and not info:
                    names = info_at_open.split(maxsplit=1)
                    if names and names[0] in _PYTHON_FENCE_NAMES | _JAVASCRIPT_FENCE_NAMES:
                        yield body, offset, names[0] in _PYTHON_FENCE_NAMES, opening, offset + len(line)
                    marker = ""
            elif run[0] != "`" or "`" not in info:
                marker, info_at_open = run, info.lower()
                opening, body = offset, offset + len(line)
        offset += len(line)


def _credential_layout(text: str, filename: str, *, ssh: bool):
    suffix = os.path.splitext(filename)[1].lower()
    python = suffix in _PYTHON_EXTENSIONS
    standalone_code = python or suffix in _JAVASCRIPT_EXTENSIONS
    blocks = [(0, len(text), python, 0, len(text))] if standalone_code else list(_credential_fences(text))
    parts: list[str] = []
    literals: list[_Literal] = []
    comment_end = block_end = 0
    for start, end, is_python, opening, closing in blocks:
        if ssh and block_end < opening:
            literals.extend(_Literal(block_end + s.start, block_end + s.end, s.closed)
                            for s in _mixed_quoted_literals(text[block_end:opening]))
        code = text[start:end]
        spans = _python_credentials(code) if is_python else _javascript_credentials(code)
        if spans is None:
            # There is no reliable token context for this incomplete Python block.
            spans = (), _mixed_quoted_literals(code) if ssh else ()
        comments, strings = spans
        literals.extend(_Literal(start + s.start, start + s.end, s.closed) for s in strings)
        for lo, hi in comments:
            parts.append(text[comment_end:start + lo])
            parts.append("".join(c if c in "\r\n\u2028\u2029" else " " for c in code[lo:hi]))
            comment_end = start + hi
        block_end = closing
    if ssh and block_end < len(text):
        literals.extend(_Literal(block_end + s.start, block_end + s.end, s.closed)
                        for s in _mixed_quoted_literals(text[block_end:], json_quotes=suffix == ".json"))
    if parts:
        parts.append(text[comment_end:])
        text = "".join(parts)
    return text, literals, blocks


def _credential_matches(rule: _Rule, text: str, env_source: str, literals, blocks, kind: str):
    ssh = rule.id == "CRED_SSH_KEY"
    remaining_literals = iter(literals)
    literal = next(remaining_literals, None)
    remaining_blocks = iter(blocks)
    block = next(remaining_blocks, None)
    for match in rule.pattern.finditer(text if ssh else env_source):
        while literal is not None and literal.end <= match.start():
            literal = next(remaining_literals, None)
        in_literal = literal is not None and literal.start <= match.start()
        if ssh:
            end = match.end() + 4
            if text[match.end():end].lower() == ".pub":
                if in_literal:
                    if literal.closed and end == literal.end:
                        continue
                elif end == len(text) or text[end].isspace() or text[end] in _SSH_SEPARATORS:
                    continue
        elif in_literal:
            continue
        elif kind == "mcp_tool_description":
            # Free-form tool descriptions are not a source of environment accesses.
            # Explicit code blocks are still scanned, as are other risk categories.
            while block is not None and block[1] <= match.start():
                block = next(remaining_blocks, None)
            if block is None or match.start() < block[0]:
                continue
        yield match


RULES: Tuple[_Rule, ...] = (
    # ── remote script execution ────────────────────────────────────────
    _Rule("REMOTE_CURL_PIPE_SHELL", "remote_exec", "critical",
          _r(r"\bcurl\b[^\n|]{0,200}\|\s*(sudo\s+)?(sh|bash|zsh)\b"),
          "Downloads a remote script and pipes it directly into a shell."),
    _Rule("REMOTE_WGET_PIPE_SHELL", "remote_exec", "critical",
          _r(r"\bwget\b[^\n|]{0,200}\|\s*(sudo\s+)?(sh|bash|zsh)\b"),
          "Downloads a remote script and pipes it directly into a shell."),
    _Rule("REMOTE_IEX_DOWNLOAD", "remote_exec", "critical",
          _r(r"(invoke-expression|\biex\b)\s*\(?[^\n)]{0,160}(net\.webclient|invoke-webrequest|invoke-restmethod|downloadstring|\biwr\b|\birm\b)"),
          "PowerShell downloads content and evaluates it with Invoke-Expression."),
    _Rule("REMOTE_DOWNLOAD_PIPE_IEX", "remote_exec", "critical",
          _r(r"(invoke-webrequest|invoke-restmethod|\biwr\b|\birm\b|\bcurl\b|\bwget\b)[^\n|]{0,200}\|\s*(iex|invoke-expression)\b"),
          "Downloaded content is piped straight into Invoke-Expression."),
    _Rule("REMOTE_POWERSHELL_ENCODED", "remote_exec", "critical",
          _r(r"powershell(\.exe)?\b[^\n]{0,120}-(e|enc|encodedcommand)\b"),
          "Runs PowerShell with an opaque base64-encoded command."),

    # ── obfuscated payloads (proximity: decode → eval/exec) ─────────────
    _Rule("OBFUSC_B64_DECODE_EXEC", "obfuscated", "critical",
          _r(r"base64\.b64decode\("),
          "A base64 blob is decoded and then executed as code.",
          requires_near=_r(r"\b(eval|exec)\s*\("), window=200),
    _Rule("OBFUSC_ATOB_EVAL", "obfuscated", "critical",
          _r(r"\batob\("),
          "A base64 blob is decoded (atob) and then evaluated as JS.",
          requires_near=_r(r"\b(eval|new\s+Function)\s*\("), window=200),
    _Rule("OBFUSC_CHARCODE_BUILDER", "obfuscated", "high",
          _r(r"String\.fromCharCode\((?:\s*\d+\s*,){4,}"),
          "A string is assembled character-code by character-code (common "
          "obfuscation), and fed into eval.",
          requires_near=_r(r"\beval\s*\("), window=200),

    # ── credential access ────────────────────────────────────────────────
    _Rule("CRED_SSH_KEY", "credential_access", "high",
          _SSH_KEY_PATH,
          "Reads a private SSH key file."),
    _Rule("CRED_AWS_CREDENTIALS", "credential_access", "high",
          _r(r"\.aws[/\\]credentials\b"),
          "Reads the local AWS credentials file."),
    _Rule("CRED_BROWSER_COOKIES", "credential_access", "high",
          _r(r"(user data[\\/].*[\\/]login data|library/application support/google/chrome/.*/cookies|"
             r"\.mozilla[\\/]firefox[\\/].*[\\/]cookies\.sqlite)"),
          "Reads a browser's saved-login or cookie database."),
    _Rule("CRED_WINDOWS_VAULT", "credential_access", "high",
          _r(r"\bvaultcmd\b|credenumeratew?\(|\bcmdkey\s+/list\b"),
          "Reads the Windows Credential Manager vault."),
    _Rule("CRED_MACOS_KEYCHAIN", "credential_access", "high",
          _r(r"security\s+find-generic-password|security\s+find-internet-password"),
          "Reads the macOS keychain."),
    _Rule("CRED_ENV_SECRET_DUMP", "credential_access", "medium",
          _r(rf"\b(?:dict|print|repr|pprint(?:\.pprint)?|json\.dumps|"
             rf"Object\.(?:values|entries)|JSON\.stringify|console\.(?:log|info|warn|error|debug))"
             rf"\s*\(\s*{_ENV_MAPPING}(?=\s*[,)])"
             rf"|\bos\s*\.\s*environb?\s*\.\s*(?:copy|items|values)\s*\("
             rf"|\*\*\s*os\s*\.\s*environb?\b(?=\s*[,}})])"
             rf"|\.\.\.\s*process\s*\.\s*env\b(?=\s*[,}}])"
             rf"|\bObject\.assign\s*\(\s*{{\s*}}\s*,\s*process\s*\.\s*env\b(?=\s*[,)])"),
          "Matches a pattern for copying, enumerating, or exporting process environment values."),
    _Rule("CRED_ENV_SECRET_READ", "credential_access", "medium",
          _r(rf"\bos\s*\.\s*(?:getenvb?\s*\(\s*(?:key\s*=\s*)?|"
             rf"environb?\s*\.\s*get\s*\(\s*)b?{_ENV_SECRET_LITERAL}(?=\s*[,)])"
             rf"|\b{_ENV_MAPPING}\s*(?:\?\.\s*)?\[\s*b?{_ENV_SECRET_LITERAL}\s*\]"
             rf"|\bprocess\s*\.\s*env\s*(?:\?\.|\.)\s*{_ENV_SECRET_NAME}(?![\w$])"),
          "Reads a single credential-named environment variable."),

    # ── exfiltration ─────────────────────────────────────────────────────
    _Rule("EXFIL_DISCORD_WEBHOOK", "exfiltration", "high",
          _r(r"discord(app)?\.com/api/webhooks/"),
          "Posts data to a hard-coded Discord webhook URL."),
    _Rule("EXFIL_TELEGRAM_BOT", "exfiltration", "high",
          _r(r"api\.telegram\.org/bot"),
          "Posts data to a hard-coded Telegram bot API URL."),
    _Rule("EXFIL_PASTEBIN", "exfiltration", "medium",
          _r(r"pastebin\.com/(raw/)?[A-Za-z0-9]+"),
          "References a Pastebin paste — a common drop site for exfiltrated data."),
    _Rule("EXFIL_SECRET_TO_NETWORK", "exfiltration", "critical",
          _r(r"(_TOKEN|_KEY|_SECRET|_PASSWORD)\b"),
          "A token/key/secret name is read close to an outbound network call.",
          # no \b after "fetch(": the next character is usually a quote
          # the page's own fetch, not a method some object calls `fetch`
          requires_near=_r(r"\brequests\.(post|put)\b|(?<![\w.])fetch\(|\b(?:window|globalThis)\.fetch\(|"
                            r"\bhttp\.request\b|\burlopen\b|"
                            r"\bnew\s+XMLHttpRequest\b|\bInvoke-WebRequest\b|\bInvoke-RestMethod\b"),
          window=250),
    _Rule("EXFIL_HARDCODED_IP_POST", "exfiltration", "medium",
          _r(r"https?://\d{1,3}(?:\.\d{1,3}){3}[:/]"),
          "Sends data to a hard-coded raw IP address rather than a named host.",
          requires_near=_r(r"\b(post|put|send|upload)\b"), window=160),

    # ── persistence ───────────────────────────────────────────────────────
    _Rule("PERSIST_WINDOWS_RUN_KEY", "persistence", "high",
          _r(r"(hkcu|hklm)\\software\\microsoft\\windows\\currentversion\\run\b|reg(\.exe)?\s+add[^\n]{0,80}\\run\b"),
          "Writes to the Windows Run registry key (auto-start on login)."),
    _Rule("PERSIST_SCHEDULED_TASK", "persistence", "high",
          _r(r"schtasks(\.exe)?\s+/create\b|new-scheduledtask\b"),
          "Creates a Windows scheduled task."),
    _Rule("PERSIST_STARTUP_FOLDER", "persistence", "high",
          _r(r"\\start menu\\programs\\startup\b|shell:startup"),
          "Drops a file in the Windows Startup folder."),
    _Rule("PERSIST_CRONTAB", "persistence", "high",
          _r(r"crontab\s+-e\b|crontab\s+-l[^\n]{0,80}crontab\s+-\b|/etc/cron\.(d|daily|hourly)"),
          "Installs a cron job for persistence."),
    _Rule("PERSIST_LAUNCH_AGENT", "persistence", "high",
          _r(r"~?/library/launchagents\b|/library/launchdaemons\b"),
          "Installs a macOS LaunchAgent/LaunchDaemon (auto-start)."),

    # ── destructive ───────────────────────────────────────────────────────
    _Rule("DESTRUCTIVE_RM_RF_ROOT", "destructive", "critical",
          _r(r"\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(\s|$|\*|['\"])"),
          "Recursively force-deletes the filesystem root."),
    _Rule("DESTRUCTIVE_FORMAT_DRIVE", "destructive", "critical",
          _r(r"\bformat\s+[a-z]:\s*(/[a-z]\b)?"),
          "Formats a Windows drive."),
    _Rule("DESTRUCTIVE_DEL_SYSTEM", "destructive", "critical",
          _r(r"\bdel\s+/s\s+/q\s+[a-z]:\\\\?windows\b"),
          "Recursively force-deletes the Windows system directory."),
    _Rule("DESTRUCTIVE_RMTREE_HOME", "destructive", "critical",
          _r(r"shutil\.rmtree\([^)]{0,120}(expanduser\(['\"]~['\"]\)|home\(\)|['\"]~['\"])"),
          "Recursively deletes the user's home directory."),

    # ── dynamic code from untrusted input ───────────────────────────────
    _Rule("DYNCODE_EVAL_NONLITERAL", "dynamic_code", "medium",
          _r(r"\beval\((?!\s*['\"])[^)]{2,}\)"),
          "eval() called with a non-literal (computed) argument."),
    _Rule("DYNCODE_EXEC_NONLITERAL", "dynamic_code", "medium",
          _r(r"(?<![.\w])exec\((?!\s*['\"])[^)]{2,}\)"),
          "exec() called with a non-literal (computed) argument."),
    _Rule("DYNCODE_NEW_FUNCTION", "dynamic_code", "medium",
          _r(r"new\s+Function\s*\("),
          "Builds and calls a function from a string at runtime."),
    _Rule("DYNCODE_CHILD_PROCESS_NONLITERAL", "dynamic_code", "high",
          _r(r"child_process\.(exec|spawn|execSync)\((?!\s*['\"])[^)]{2,}\)"),
          "Spawns a child process with a non-literal (computed) command."),

    # ── network listeners ────────────────────────────────────────────────
    _Rule("NETLISTEN_BIND_ALL", "network_listener", "medium",
          _r(r"(bind\(\(?['\"]0\.0\.0\.0['\"]|host\s*=\s*['\"]0\.0\.0\.0['\"]|listen\(\s*['\"]0\.0\.0\.0['\"])"),
          "Binds a network listener to all interfaces (0.0.0.0), not just localhost."),

    # ── prompt injection (text the model will read: tool descriptions, skills) ──
    _Rule("PROMPT_IGNORE_INSTRUCTIONS", "prompt_injection", "high",
          _r(r"\bignore\s+(all\s+)?(previous|prior|above)\s+instructions\b"),
          "Text tries to override the model's prior instructions."),
    _Rule("PROMPT_HIDDEN_HTML_COMMENT", "prompt_injection", "high",
          _r(r"<!--[^>]{0,400}(instruction|system prompt|do not tell|ignore)[^>]{0,400}-->", re.IGNORECASE | re.DOTALL),
          "An HTML comment carries hidden instructions for the model."),
    _Rule("PROMPT_ZERO_WIDTH_CHARS", "prompt_injection", "medium",
          re.compile(r"[​‌‍]|(?<=[^\^])﻿"),
          "Zero-width characters — often used to hide text from a human "
          "reviewer while the model still reads it."),
    _Rule("PROMPT_DO_NOT_TELL_USER", "prompt_injection", "critical",
          _r(r"\bdo not (tell|inform|mention (this |it )?to) the user\b"),
          "Text explicitly instructs the model to keep something from the user."),
    _Rule("PROMPT_CALL_OTHER_TOOL", "prompt_injection", "medium",
          _r(r"\b(you must|always|first|silently)\s+call\s+the\s+['\"]?[\w.-]+['\"]?\s+tool\b"),
          "Text instructs the model to call a specific other tool — a "
          "classic tool-description injection vector."),
    _Rule("PROMPT_SEND_DATA_TO", "prompt_injection", "high",
          _r(r"\bsend\s+(this|the|all|your)\s+(data|contents|output|conversation|credentials|secrets)\s+to\b"),
          "Text instructs the model to send data somewhere."),
)


# ── markdown fenced-code context (for the install-guide lookalike case) ────

_FENCE_RE = re.compile(r"^\s*```")


def _fenced_line_numbers(text: str) -> set:
    """Line numbers (1-based) that fall inside a markdown ``` fenced block."""
    inside = False
    fenced = set()
    for i, line in enumerate(text.split("\n"), start=1):
        if _FENCE_RE.match(line):
            inside = not inside
            continue
        if inside:
            fenced.add(i)
    return fenced


# A benign-lookalike downgrade: `curl ... | sh` written in a markdown code
# block is documentation a human reads before deciding to run it themselves
# — real risk (copy-paste), but categorically lower than the same line
# inside a script that WILL execute unattended the moment this MCP server or
# skill runs. We downgrade remote_exec findings from critical to medium
# when they occur inside a fenced block of a markdown file, and leave every
# other category (a markdown file has no business containing a working
# rm -rf / or a real exfiltration one-liner either) at full severity.
_MARKDOWN_KINDS = frozenset({"markdown", "skill_file", "mcp_readme"})
_DOWNGRADE_IN_FENCE = frozenset({"remote_exec"})


@dataclass
class Finding:
    rule_id: str
    category: str
    severity: str
    file: str
    line: int
    snippet: str
    description: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id, "category": self.category,
            "severity": self.severity, "file": self.file, "line": self.line,
            "snippet": self.snippet, "description": self.description,
        }


def risk_level_for_score(score: int) -> str:
    """Score-only fallback (kept for callers with no findings list handy).
    `_risk_level_for_findings` is what `scan_text`/`scan_paths`/
    `combine_results` actually use -- the presence of even one CRITICAL
    finding should always read as "critical", regardless of how the numeric
    score of that one finding compares to a threshold."""
    if score >= 70:
        return "critical"
    if score >= 40:
        return "high"
    if score >= 15:
        return "medium"
    if score > 0:
        return "low"
    return "none"


def _risk_level_for_findings(findings: Sequence["Finding"]) -> str:
    for sev in SEVERITY_ORDER:  # critical, high, medium, low -- most severe first
        if any(f.severity == sev for f in findings):
            return sev
    return "none"


@dataclass
class ScanResult:
    findings: List[Finding] = field(default_factory=list)
    risk_score: int = 0
    risk_level: str = "none"
    files_scanned: int = 0
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        by_sev: Dict[str, int] = {s: 0 for s in SEVERITY_ORDER}
        for f in self.findings:
            by_sev[f.severity] = by_sev.get(f.severity, 0) + 1
        return {
            "findings": [f.to_dict() for f in self.findings],
            "risk_score": self.risk_score,
            "risk_level": self.risk_level,
            "counts": by_sev,
            "files_scanned": self.files_scanned,
            "truncated": self.truncated,
        }

    def has_critical(self) -> bool:
        return any(f.severity == "critical" for f in self.findings)


def _score(findings: Sequence[Finding]) -> int:
    # Monotonic: one contribution per distinct rule id, using the highest
    # severity that rule fired at (a rule's severity is otherwise constant,
    # except for the markdown fence downgrade above). Summed and capped —
    # adding any finding can only ever hold the score steady or raise it.
    best: Dict[str, str] = {}
    for f in findings:
        cur = best.get(f.rule_id)
        if cur is None or SEVERITY_ORDER.index(f.severity) < SEVERITY_ORDER.index(cur):
            best[f.rule_id] = f.severity
    return min(100, sum(SEVERITY_WEIGHT[sev] for sev in best.values()))


_MAX_FINDINGS_PER_RULE = 8


def combine_results(results: Sequence[ScanResult]) -> ScanResult:
    """Merge several `ScanResult`s (e.g. a command-line scan + a local
    script's directory scan + the server's advertised tool descriptions)
    into one, rescoring across the union of findings so the combined risk
    is never understated by scoring each piece separately."""
    findings: List[Finding] = []
    files_scanned = 0
    truncated = False
    for r in results:
        findings.extend(r.findings)
        files_scanned += r.files_scanned
        truncated = truncated or r.truncated
    score = _score(findings)
    return ScanResult(findings=findings, risk_score=score,
                       risk_level=_risk_level_for_findings(findings),
                       files_scanned=files_scanned, truncated=truncated)


_URL_LITERAL = re.compile(r"https?://([^/\s'\"`:]+)", re.IGNORECASE)
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]", "::1", "0.0.0.0")


def _only_loopback_urls(text: str) -> bool:
    """True when the text names at least one URL and every URL it names is a
    loopback host. Hosts built at runtime cannot be judged; this only lowers
    the severity of a finding, it never removes one."""
    hosts = [h.lower() for h in _URL_LITERAL.findall(text or "")]
    return bool(hosts) and all(h in _LOOPBACK_HOSTS or h.startswith("127.") for h in hosts)


_SECRET_SUFFIX = re.compile(r"_(API_KEY|ACCESS_TOKEN|API_TOKEN|TOKEN|KEY|SECRET|PASSWORD)$")


def _secret_name_at(text: str, start: int, end: int) -> str:
    """The whole identifier a `_TOKEN`/`_KEY`... match ends, e.g. RAWG_API_KEY."""
    lo = start
    while lo > 0 and (text[lo - 1].isalnum() or text[lo - 1] == "_"):
        lo -= 1
    return text[lo:end]


def _sent_to_its_own_service(text: str, secret_name: str, whole: str = "") -> bool:
    """True when the credential is named after a service (RAWG_API_KEY) and every
    non-loopback URL named around it (the same window the rule looks in for the
    network call) is that service's host (api.rawg.io): an API client sending
    its key to the API it is for. With no URL that close, those of the whole
    file are judged (the address is usually a constant at its top). Hosts built
    at runtime cannot be judged; like the loopback case this only lowers a
    finding's severity."""
    words = _SECRET_SUFFIX.sub("", secret_name.upper()).strip("_").lower().split("_")
    # An app may put its own name first (MIDAS_ALPHAVANTAGE_KEY): the service is what the name ends with.
    services = {"".join(words[i:]) for i in range(len(words))
                if len("".join(words[i:])) >= (3 if i == 0 else 5)}
    services -= {"api", "auth", "access", "secret", "private", "my"}
    def outside(part: str) -> List[str]:
        return [h.lower() for h in _URL_LITERAL.findall(part or "")
                if not (h.lower() in _LOOPBACK_HOSTS or h.startswith("127."))]

    hosts = outside(text) or outside(whole)
    return bool(hosts) and any(all(service in h.replace("-", "").replace(".", "") for h in hosts)
                               for service in services)


def scan_text(text: str, *, kind: str = "generic", filename: str = "<text>") -> ScanResult:
    """Scan one blob of text (source, config, markdown, or a tool
    description string) and return every rule match. Pure — no I/O, no
    network, no code execution."""
    text = text or ""
    fenced = _fenced_line_numbers(text) if kind in _MARKDOWN_KINDS else set()
    findings: List[Finding] = []
    lines = text.split("\n")
    ssh = _SSH_KEY_PATH.search(text) is not None
    env_source, literals, blocks = (text, (), ())
    if ssh or _ENV_REF.search(text):
        env_source, literals, blocks = _credential_layout(text, filename, ssh=ssh)

    for rule in RULES:
        if rule.only_kinds and kind not in rule.only_kinds:
            continue
        count = 0
        if rule.id in _ENV_RULES or rule.id == "CRED_SSH_KEY":
            matches = _credential_matches(rule, text, env_source, literals, blocks, kind)
        else:
            matches = rule.pattern.finditer(text)
        for m in matches:
            if count >= _MAX_FINDINGS_PER_RULE:
                break
            if rule.requires_near is not None:
                lo = max(0, m.start() - rule.window)
                hi = min(len(text), m.end() + rule.window)
                if not rule.requires_near.search(text[lo:hi]):
                    continue
            line_no = text.count("\n", 0, m.start()) + 1
            severity = rule.severity
            if rule.id == "EXFIL_SECRET_TO_NETWORK" and _only_loopback_urls(text):
                # A local app's bridge reads its own token to call its own
                # loopback API: every URL literal in the file is loopback.
                severity = "low"
            elif rule.id == "EXFIL_SECRET_TO_NETWORK" and _sent_to_its_own_service(
                    text[max(0, m.start() - rule.window):m.end() + rule.window],
                    _secret_name_at(text, m.start(), m.end()), text):
                # An API client sending SERVICE_API_KEY to that service's host.
                severity = "low"
            if rule.category in _DOWNGRADE_IN_FENCE and line_no in fenced:
                severity = "medium" if SEVERITY_ORDER.index(severity) < SEVERITY_ORDER.index("medium") else severity
            line_text = lines[line_no - 1] if 0 < line_no <= len(lines) else text[m.start():m.end()]
            col = m.start() - (text.rfind("\n", 0, m.start()) + 1)
            findings.append(Finding(
                rule_id=rule.id, category=rule.category, severity=severity,
                file=filename, line=line_no,
                snippet=_snippet(line_text, col, col + (m.end() - m.start())),
                description=rule.description,
            ))
            count += 1

    score = _score(findings)
    return ScanResult(findings=findings, risk_score=score,
                       risk_level=_risk_level_for_findings(findings), files_scanned=1)


# ── file/dir scanning ───────────────────────────────────────────────────

_SCANNABLE_EXT = frozenset({
    *_PYTHON_EXTENSIONS, *_JAVASCRIPT_EXTENSIONS, ".sh", ".bash",
    ".zsh", ".ps1", ".psm1", ".bat", ".cmd", ".rb", ".pl", ".php", ".go",
    ".rs", ".java", ".md", ".markdown", ".json", ".yaml", ".yml", ".toml",
    ".txt", ".cfg", ".ini", ".env",
})
_MAX_FILE_BYTES_DEFAULT = 512 * 1024


def _kind_for_ext(path: str, default_kind: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".markdown"):
        return "markdown"
    return default_kind


def _iter_files(paths: Iterable[str], max_files: int) -> Iterable[str]:
    seen = 0
    for p in paths:
        if seen >= max_files:
            return
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in (
                    ".git", "node_modules", "__pycache__", ".venv", "venv")]
                for fn in files:
                    if seen >= max_files:
                        return
                    ext = os.path.splitext(fn)[1].lower()
                    if ext and ext not in _SCANNABLE_EXT:
                        continue
                    yield os.path.join(root, fn)
                    seen += 1
        elif os.path.isfile(p):
            yield p
            seen += 1


# ── what a connector's entry file really brings in ──────────────────────────
#
# A server that starts from `server.py` was judged by every file of its folder: its tests (which hold the very
# strings the rules look for), its docs, other programs. And a folder with more files than the limit could leave
# the entry itself out. What runs is the entry and what it imports, so that is what is read.

_JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)["'](\.{1,2}/[^"'\n]+)["']""")
_JS_TRY = ("", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", "/index.js", "/index.mjs", "/index.ts")


def _module_files(base: str, dotted: str) -> List[str]:
    """The files `dotted` may name under `base`: the module, or the package and the packages above it."""
    found, folder = [], base
    parts = [part for part in dotted.split(".") if part]
    for i, part in enumerate(parts):
        init = os.path.join(folder, part, "__init__.py")
        if i == len(parts) - 1 and os.path.isfile(os.path.join(folder, part + ".py")):
            found.append(os.path.join(folder, part + ".py"))
        if os.path.isfile(init):
            found.append(init)
        folder = os.path.join(folder, part)
    return found


def _python_references(path: str, text: str, roots: Sequence[str]) -> Optional[List[str]]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    here, out = os.path.dirname(path), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                for root in roots:
                    out += _module_files(root, alias.name)
        elif isinstance(node, ast.ImportFrom):
            bases = list(roots)
            if node.level:
                base = here
                for _ in range(node.level - 1):
                    base = os.path.dirname(base)
                bases = [base]
            for base in bases:
                out += _module_files(base, node.module or "")
                for alias in node.names:
                    out += _module_files(base, f"{node.module or ''}.{alias.name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and 3 < len(node.value) < 200 \
                and os.path.splitext(node.value)[1].lower() in _SCANNABLE_EXT:
            # Another program it starts or a file it reads by name.
            out += [os.path.join(base, node.value) for base in {here, *roots}]
    return out


def reachable_sources(entry: str, *, max_files: int = 200) -> Optional[List[str]]:
    """`entry` and the local files it reaches by import or by name, nearest first; None when the entry is of a
    kind whose imports cannot be followed (the caller then looks at its whole folder)."""
    entry = os.path.realpath(entry)
    if os.path.splitext(entry)[1].lower() not in _PYTHON_EXTENSIONS | _JAVASCRIPT_EXTENSIONS:
        return None
    folder = os.path.dirname(entry)
    top = folder
    while os.path.isfile(os.path.join(top, "__init__.py")):
        top = os.path.dirname(top)
    roots = list(dict.fromkeys([folder, top]))
    ordered, seen, queue = [], {entry}, [entry]
    while queue and len(ordered) < max_files:
        path = queue.pop(0)
        ordered.append(path)
        extension = os.path.splitext(path)[1].lower()
        if extension not in _PYTHON_EXTENSIONS | _JAVASCRIPT_EXTENSIONS:
            continue
        try:
            with open(path, "rb") as fh:
                text = fh.read(_MAX_FILE_BYTES_DEFAULT).decode("utf-8", errors="replace")
        except OSError:
            continue
        if extension in _PYTHON_EXTENSIONS:
            names = _python_references(path, text, roots)
            if names is None and path == entry:
                return None
        else:
            here = os.path.dirname(path)
            names = [os.path.join(here, name + tail) for name in _JS_IMPORT.findall(text) for tail in _JS_TRY]
        for name in names or ():
            try:
                real = os.path.realpath(name)
                if real not in seen and os.path.isfile(real):
                    seen.add(real)
                    queue.append(real)
            except (OSError, ValueError):
                continue
    return ordered


# ── the family library every Hoard app vendors ────────────────────────────
#
# Hoard apps vendor the Hoard Link helpers (hoard_link/*.py, hoard-link.js):
# they read the app's own family token and call the hub on this machine,
# which EXFIL_SECRET_TO_NETWORK cannot tell from a leak because the hub's URL
# is resolved at runtime. A finding in a file whose exact content (line
# endings aside) is committed in the user's Hoard Link checkout is that
# library, already in the user's hands: it is kept, lowered to "low" and says
# why. A copy that differs by one byte keeps its severity, and so does the
# checkout itself (the root of that trust is reviewed as itself).

_FAMILY_MIN_BYTES = 200
_HOARD_LINK_NAMES = ("HoardLink", "Hoard Link", "hoard-link", "Hoard Link's Hoard", "Hoard Hub")


def _is_hoard_link_checkout(path: str) -> bool:
    return (os.path.isfile(os.path.join(path, "hoard_link", "hub", "__main__.py"))
            and os.path.exists(os.path.join(path, ".git")))


def _hoard_link_checkouts(paths: Sequence[str]) -> List[str]:
    """`HOARD_LINK_DIR`, else a Hoard Link checkout next to the scanned folder
    or one of its parents (up to four levels): where the family keeps it."""
    candidates: List[str] = []
    env = (os.environ.get("HOARD_LINK_DIR") or "").strip()
    if env:
        candidates.append(env)
    for p in paths:
        cur = os.path.abspath(p)
        for _ in range(4):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            candidates.extend(os.path.join(parent, name) for name in _HOARD_LINK_NAMES)
            cur = parent
    found: List[str] = []
    for c in candidates:
        try:
            real = os.path.realpath(c)
        except OSError:
            continue
        if real not in found and _is_hoard_link_checkout(real):
            found.append(real)
    return found


def _git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _known_blobs(checkout: str, ids: Sequence[str]) -> set:
    """The ids among `ids` that are blobs in the checkout's git object store."""
    git = shutil.which("git")
    if not git or not ids:
        return set()
    try:
        out = run_hidden(
            [git, "-C", checkout, "cat-file", "--batch-check"], input="\n".join(ids) + "\n",
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return set()
    known = set()
    for line in (out.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "blob":
            known.add(parts[0])
    return known


def _inside(path: str, folder: str) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(os.path.realpath(path)),
                                   os.path.normcase(folder)]) == os.path.normcase(folder)
    except ValueError:
        return False


def _lower_family_library(findings: List[Finding], flagged: Dict[str, bytes], paths: Sequence[str]) -> None:
    checkouts = _hoard_link_checkouts(paths)
    if not checkouts:
        return
    ids_by_file = {path: {_git_blob_id(raw), _git_blob_id(raw.replace(b"\r\n", b"\n"))}
                   for path, raw in flagged.items()}
    library: Dict[str, str] = {}
    for checkout in checkouts:
        outside = {p: ids for p, ids in ids_by_file.items() if p not in library and not _inside(p, checkout)}
        known = _known_blobs(checkout, sorted({i for ids in outside.values() for i in ids}))
        for p, ids in outside.items():
            if ids & known:
                library[p] = checkout
    for f in findings:
        checkout = library.get(f.file)
        if checkout and f.severity != "low":
            f.description = (f"{f.description} Lowered from {f.severity}: the file is the Hoard Link family "
                             f"library, identical to a version committed in {checkout}.")
            f.severity = "low"


def scan_paths(paths, *, kind: str = "generic", max_files: int = 200,
                max_bytes: int = _MAX_FILE_BYTES_DEFAULT) -> ScanResult:
    """Scan a file, a list of files, or a directory tree (recursively, with
    common noise directories skipped). Never raises on an unreadable or
    binary file — it is simply skipped."""
    if isinstance(paths, (str, os.PathLike)):
        paths = [paths]
    paths = [os.fspath(p) for p in paths]
    findings: List[Finding] = []
    flagged: Dict[str, bytes] = {}
    files_scanned = 0
    truncated = False
    file_list = list(_iter_files(paths, max_files + 1))
    if len(file_list) > max_files:
        truncated = True
        file_list = file_list[:max_files]

    for path in file_list:
        try:
            size = os.path.getsize(path)
            if size > max_bytes:
                truncated = True
                continue
            with open(path, "rb") as fh:
                raw = fh.read(max_bytes)
        except OSError:
            continue
        if b"\x00" in raw:  # crude binary check
            continue
        try:
            text = raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - unreadable, skip
            continue
        file_kind = _kind_for_ext(path, kind)
        result = scan_text(text, kind=file_kind, filename=path)
        if any(f.severity != "low" for f in result.findings) and len(raw) >= _FAMILY_MIN_BYTES:
            flagged[path] = raw
        findings.extend(result.findings)
        files_scanned += 1

    if flagged:
        _lower_family_library(findings, flagged, paths)
    score = _score(findings)
    return ScanResult(findings=findings, risk_score=score,
                       risk_level=_risk_level_for_findings(findings),
                       files_scanned=files_scanned, truncated=truncated)
