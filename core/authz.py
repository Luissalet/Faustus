"""Which routes an API token may reach, declared in one place (AUTH-1 / B-011).

The middleware validated an `ody_` bearer token, stamped its scopes on the
request and let it through. Whether the scope was *checked* was then up to each
endpoint, and four of them did it. So a token minted for chat could reach the
skills routes, create resources under the technical owner `api`, start test
runs and audits, and spend the model budget — not an admin bypass, but an
authorization matrix with holes in the shape of whoever remembered.

This module is the matrix, and it is **deny by default**: a bearer token
reaches a route only if a rule here says which scope opens it. A route added
tomorrow is closed to tokens until someone writes it down, which is the right
direction for the mistake to point.

Cookie sessions and the in-process internal token are NOT governed here — they
have their own gates (`require_admin`, `require_human`, per-route owner
checks). This is about the identity that lives outside the app.

Stdlib only, no imports from `src`: the auth middleware runs before everything.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, Optional, Tuple

#: Every scope a token can carry (routes/api_token_routes.py owns the catalogue;
#: this list exists so a typo in a rule below is caught by a test, not by a 403
#: in production).
KNOWN_SCOPES: FrozenSet[str] = frozenset({
    "chat",
    # sessions: drive chat sessions end to end — create sessions, stream
    # turns, answer questions and in-turn approvals, stop, resume, read
    # artifacts. See docs/api/sdk_surface.md for the exact table this scope
    # opens and the "sdk" token profile (["chat", "sessions"]) that mints it.
    "sessions",
    "todos:read", "todos:write",
    "documents:read", "documents:write",
    "email:read", "email:draft", "email:send",
    "calendar:read", "calendar:write",
    "memory:read", "memory:write",
    "cookbook:read", "cookbook:launch",
    "agents:dispatch",
    # attention:read: GET /api/attention only, so a local watcher (the
    # observability app) can ask "what is waiting for the owner?" without a
    # token that could also drive a chat.
    "attention:read",
    # farm:read: GET /api/farm/state only, so a local watcher can ask "what is
    # running right now?" (runs, their sub-agents, jobs, the period budget)
    # without a token that could also drive a chat.
    "farm:read",
})

READ_METHODS: FrozenSet[str] = frozenset({"GET", "HEAD", "OPTIONS"})
WRITE_METHODS: FrozenSet[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ANY_METHOD: FrozenSet[str] = READ_METHODS | WRITE_METHODS


@dataclass(frozen=True)
class Rule:
    """One line of the matrix.

    `path` is either an exact application path or, with `prefix=True`, the
    start of one. `scopes` is any-of: a token holding one of them passes.
    `effect` is what the audit calls the effect class, and it is written down
    even where nothing reads it yet — the point of the matrix is that the
    answer exists before someone needs it.
    """

    methods: FrozenSet[str]
    path: str
    scopes: Tuple[str, ...]
    prefix: bool = False
    effect: str = "read"          # read | reversible | external | admin
    owner_rule: str = "own"       # own | any | none
    note: str = ""
    requires: Tuple[str, ...] = ()  # all-of, in addition to the any-of scopes

    def matches(self, method: str, path: str) -> bool:
        if method.upper() not in self.methods:
            return False
        if self.prefix:
            # Segment-aware on purpose: `/api/dispatcher-x` must not inherit
            # the rule written for `/api/dispatch`.
            base = self.path.rstrip("/")
            return path == base or path.startswith(base + "/")
        if "{" in self.path:
            expected, actual = self.path.split("/"), path.split("/")
            return len(expected) == len(actual) and all(
                bool(value) if part.startswith("{") and part.endswith("}") else part == value
                for part, value in zip(expected, actual))
        return path == self.path


def _read(path: str, *scopes: str, prefix: bool = False, note: str = "") -> Rule:
    return Rule(READ_METHODS, path, scopes, prefix=prefix, effect="read", note=note)


def _write(path: str, *scopes: str, prefix: bool = False, effect: str = "reversible",
           note: str = "") -> Rule:
    return Rule(WRITE_METHODS, path, scopes, prefix=prefix, effect=effect, note=note)


def _any(path: str, *scopes: str, prefix: bool = False, effect: str = "reversible",
         note: str = "") -> Rule:
    return Rule(ANY_METHOD, path, scopes, prefix=prefix, effect=effect, note=note)


#: The matrix. Order matters only for readability: a path matches at most one
#: family here, and `api_rule_for` returns the first rule that matches.
#:
#: What is deliberately NOT here is the point of the file. Skills, projects,
#: settings, models management, research, workspaces, backups, the agent's own
#: tool routes — a bearer token has no business in any of them, and until this
#: change it could reach every one.
API_TOKEN_RULES: Tuple[Rule, ...] = (
    # The chat surface an integration is minted for.
    Rule(WRITE_METHODS, "/api/v1/chat", ("chat",), effect="external",
         note="one prompt, one answer; the token's owner pays for it"),
    _read("/api/models", "chat",
          note="which models the token's owner may name in a chat call"),
    _any("/api/dojo", "agents:dispatch", prefix=True, note="exams, attempts and teaching for the token owner"),
    _read("/api/global-model", "chat", note="the exact global model descriptor, without provider credentials"),
    Rule(frozenset({"POST"}), "/api/global-model/v1/chat/completions", ("chat",), effect="external",
         note="stateless inference on the exact configured global model, scoped to the token owner"),

    # Codex/Claude integrations: explicit methods/paths, matching the route's
    # owner checks. A new endpoint does not inherit blanket token admission.
    _read("/api/codex/capabilities", *sorted(KNOWN_SCOPES), note="the token's available capabilities"),
    _read("/api/codex/plugin.zip", *sorted(KNOWN_SCOPES), note="download the integration bundle"),
    _read("/api/codex/todos", "todos:read", "todos:write", note="owned notes and todos"),
    Rule(frozenset({"POST"}), "/api/codex/todos", ("todos:read", "todos:write"),
         effect="reversible", note="action route additionally requires write scope for mutations"),
    *(_read(path, "email:read", "email:draft", "email:send", note="owned email reads")
      for path in ("/api/codex/emails", "/api/codex/emails/{uid}")),
    Rule(frozenset({"POST"}), "/api/codex/emails/draft-document", ("email:draft", "email:send"),
         effect="reversible", requires=("documents:write",), note="draft email as an owned document"),
    Rule(frozenset({"POST"}), "/api/codex/emails/draft", ("email:draft", "email:send"),
         effect="reversible", note="stage an owned email draft"),
    Rule(frozenset({"POST"}), "/api/codex/emails/send", ("email:send",),
         effect="external", note="send email through the owned account"),
    _read("/api/codex/memory", "memory:read", "memory:write", note="owned memories"),
    Rule(frozenset({"POST"}), "/api/codex/memory", ("memory:write",), effect="reversible", note="save owned memory"),
    Rule(frozenset({"DELETE"}), "/api/codex/memory/{memory_id}", ("memory:write",), effect="reversible", note="delete owned memory"),
    _read("/api/codex/calendar/events", "calendar:read", "calendar:write", note="owned calendar events"),
    Rule(frozenset({"POST"}), "/api/codex/calendar/events", ("calendar:write",), effect="reversible", note="save owned event"),
    Rule(frozenset({"DELETE"}), "/api/codex/calendar/events/{uid}", ("calendar:write",), effect="reversible", note="delete owned event"),
    *(_read(path, "documents:read", "documents:write", note="owned documents")
      for path in ("/api/codex/documents", "/api/codex/documents/{doc_id}")),
    Rule(frozenset({"POST"}), "/api/codex/documents", ("documents:write",), effect="reversible", note="create owned document"),
    Rule(frozenset({"DELETE"}), "/api/codex/documents/{doc_id}", ("documents:write",), effect="reversible", note="delete owned document"),
    *(_read("/api/codex/cookbook/" + path, "cookbook:read", "cookbook:launch", note="inspect Cookbook; route also checks admin")
      for path in ("tasks", "servers", "output/{session_id}", "cached", "presets")),
    *(Rule(frozenset({"POST"}), "/api/codex/cookbook/" + path, ("cookbook:launch",),
           effect="external", note="control Cookbook processes; route also checks admin")
      for path in ("serve", "stop/{session_id}", "preset/{name}", "adopt")),

    # Hand an owned todo to an agent: it starts a real run, so it needs the
    # dispatch scope as well as todo write access.
    Rule(frozenset({"POST"}), "/api/todos/{todo_id}/assign-agent", ("agents:dispatch",),
         effect="external", requires=("todos:write",), note="start an agent run on an owned todo"),
    _read("/api/todos/{todo_id}/agent", "todos:read", "todos:write", note="status of the agent run on an owned todo"),

    # Dispatching local workers from outside the app (Fable, Claude Desktop, a
    # script). `routes/dispatch_routes.py` additionally requires the token's
    # owner to be an admin, because this starts processes on the machine.
    Rule(ANY_METHOD, "/api/dispatch", ("agents:dispatch",), prefix=True,
         effect="external", note="starts real work on this machine"),
    Rule(ANY_METHOD, "/api/shell/command", ("agents:dispatch",), prefix=True,
         effect="external", note="an admin owner's literal shell command through the ordinary bash executor"),
    # Saved workflows the owner has enabled, offered as tools to an outside
    # coordinator (`mcp_servers/workflows_server.py`): list them, start a run
    # with the declared inputs, read a run back. Saving, enabling and editing
    # the library stay with a person (no token rule for `/api/workflows/library`).
    Rule(ANY_METHOD, "/api/workflows/published", ("agents:dispatch",), prefix=True,
         effect="external", note="start a run of an owner-enabled saved workflow, or read one back"),
    _read("/api/changesets/from-dispatch/", "agents:dispatch", prefix=True,
          note="the diff a dispatched job produced, for the coordinator that asked for it"),

    # S1.1: the `sessions` surface an external SDK client drives a chat
    # session through end to end — create, stream a turn (including in-turn
    # tool-approval answers), stop, resume, read history/artifacts. Exact
    # methods, no prefix matching: a route this list does not name stays
    # closed to tokens even if it lives under the same path family. See
    # docs/api/sdk_surface.md for the human-readable table and ownership
    # rule (all of this is scoped to the token's own owner, never "api").
    Rule(frozenset({"POST"}), "/api/session", ("sessions",), effect="reversible",
         note="create a session owned by the token's owner"),
    _read("/api/sessions", "sessions", note="list the token owner's own sessions"),
    _read("/api/attention", "attention:read", "sessions",
          note="what needs the token owner now: approvals, questions, stale runs (read-only)"),
    _read("/api/farm/state", "farm:read", "sessions",
          note="what is running now for the token owner: runs, sub-agents, jobs, budget (read-only)"),
    Rule(frozenset({"PATCH"}), "/api/session/{sid}", ("sessions",), effect="reversible",
         note="rename/re-home/switch-model an owned session"),
    Rule(frozenset({"DELETE"}), "/api/session/{sid}", ("sessions",), effect="reversible",
         note="delete an owned session"),
    _read("/api/session/{sid}/connectors", "sessions", note="an owned session's connector allowlist"),
    Rule(frozenset({"PATCH"}), "/api/session/{sid}/connectors", ("sessions",), effect="reversible",
         note="change an owned session's connector allowlist"),
    _read("/api/session/{sid}/tool-support", "sessions",
          note="whether an owned session's model/endpoint can use tools"),
    _read("/api/session/{session_id}/context_info", "sessions",
          note="an owned session's real model context length"),
    # Read-only reviews of an owned session: what it used (tokens, cache,
    # steps, cost) and what its recent turns did. A coordinator holding a
    # dispatch token reads them for the jobs it started.
    _read("/api/session/{session_id}/usage", "sessions", "agents:dispatch",
          note="an owned session's usage: tokens, prompt cache, steps, tool calls, time, cost"),
    _read("/api/session/{session_id}/turn_review", "sessions", "agents:dispatch",
          note="what an owned session's recent turns did, with findings"),
    # Read-only records of what a run did (H03/H08/H19/H23): actions that left
    # the machine, the causal ledger of a run, where a turn's cost went and
    # orphaned workers. Reconciling, resolving and killing stay on the session.
    _read("/api/effects", "sessions", "agents:dispatch",
          note="the token owner's own effects that left the machine, with their state and certainty"),
    _read("/api/effects/{effect_id}", "sessions", "agents:dispatch", note="one owned effect with its history"),
    _read("/api/runs/{session_id}/ledger", "sessions", "agents:dispatch",
          note="an owned session's execution ledger, or one run replayed"),
    _read("/api/runs/{session_id}/turn-cost", "sessions", "agents:dispatch",
          note="where one of an owned session's turns spent its time and tokens, by cause"),
    # Mailbox between agents (#235): an outside coordinator leaves a message for an owned
    # chat (sender shown as external, never as a chat; an urgent one wakes an idle chat),
    # reads an inbox/outbox and marks messages read. Nothing here answers an approval.
    Rule(frozenset({"POST"}), "/api/agent-mailbox/send", ("sessions", "agents:dispatch"), effect="external",
         note="leave a message for an owned chat; an urgent one starts a turn on an idle chat"),
    _read("/api/agent-mailbox/{session_id}/inbox", "sessions", "agents:dispatch",
          note="what other agents sent an owned chat"),
    _read("/api/agent-mailbox/{session_id}/outbox", "sessions", "agents:dispatch",
          note="what an owned chat sent through the mailbox, with each message's state"),
    Rule(frozenset({"POST"}), "/api/agent-mailbox/{session_id}/read", ("sessions", "agents:dispatch"),
         effect="reversible", note="mark an owned chat's mailbox messages as read"),
    _read("/api/agent/orphans", "sessions", "agents:dispatch",
          note="the token owner's own workers whose parent run is gone"),
    _read("/api/session/{session_id}/alternatives", "sessions",
          note="earlier answers to the questions still in an owned session (regenerate/edit versions)"),
    _read("/api/usage/recap", "sessions", note="the token owner's own usage over a period, across chats"),
    _read("/api/budget/period", "sessions", "agents:dispatch",
          note="period budget state: spend and GPU seconds against their targets, breaker, provider cooldowns"),
    _read("/api/sessions/origins", "sessions", note="how many chats are the person's and how many each app opened"),
    _read("/api/stalled", "sessions", "agents:dispatch",
          note="requests of apps, tasks and jobs that stopped after failing the same way"),
    Rule(frozenset({"POST"}), "/api/stalled/{entry_id}/try", ("sessions", "agents:dispatch"), effect="reversible",
         note="check whether a stopped request works now and let it run again"),
    _read("/api/history/{session_id}", "sessions",
          note="an owned session's message history (the route the Studio itself loads a chat from)"),
    Rule(frozenset({"POST"}), "/api/chat_stream", ("sessions",), effect="external",
         note="run a turn (including in-turn tool-approval answers) — executes tools"),
    _any("/api/voice", "sessions", prefix=True, effect="external",
         note="streaming voice sessions over an owned chat: audio in, transcripts, the ordinary turn, speech out"),
    _any("/api/dictation/vocabulary", "sessions", prefix=True, effect="reversible",
         note="owned dictation vocabulary; no desktop input"),
    _any("/api/dictation/history", "sessions", prefix=True, effect="reversible",
         note="owned recoverable dictation text; no desktop input"),
    Rule(frozenset({"POST"}), "/api/stt/polish", ("sessions",), effect="reversible",
         note="polish supplied speech text and keep its owned history entry; no desktop input"),
    _read("/api/chat/resume/{session_id}", "sessions",
          note="reattach to an owned session's in-flight turn"),
    _read("/api/chat/stream_status/{session_id}", "sessions",
          note="whether an owned session has an active stream"),
    _read("/api/chat/activity", "sessions", note="the token owner's own running/queued turns"),
    Rule(frozenset({"POST"}), "/api/chat/stop/{session_id}", ("sessions",), effect="reversible",
         note="cancel an owned session's turn"),
    Rule(frozenset({"POST"}), "/api/chat/pause/{session_id}", ("sessions",), effect="reversible",
         note="pause an owned session's generation"),
    Rule(frozenset({"POST"}), "/api/chat/steer/{session_id}", ("sessions",), effect="reversible",
         note="steer/queue a message into an owned session's live turn"),
    _read("/api/questions", "sessions", note="the token owner's own open ask_user questions"),
    _read("/api/approvals/pending", "sessions",
          note="the token owner's own pending approval cards (never another owner's)"),
    _read("/api/approval-inbox", "sessions", note="the token owner's pending codes and remembered answers"),
    _read("/api/approvals/active", "sessions",
          note="the token owner's own active approval cards (never another owner's); "
               "granting/denying/revoking a card stays require_human — not opened here"),
    _read("/api/artifacts", "sessions", note="the token owner's own artifacts"),
    _read("/api/artifacts/{artifact_id}", "sessions", note="one owned artifact's metadata"),
    _read("/api/artifacts/{artifact_id}/download", "sessions", note="download one owned artifact"),
    _read("/api/artifacts/{artifact_id}/manifest", "sessions", note="one owned artifact's version chain"),
    _read("/api/artifacts/{artifact_id}/provenance", "sessions", note="one owned artifact's provenance"),
    # S3.1: an owned session's own conversation export (md/txt/json/html/
    # pdf/docx — `src/chat_export.py`'s SUPPORTED_FORMATS). Honest note: the
    # route (`routes/session_routes.py::export_session`) already resolves
    # ownership and artifact attribution through `effective_user`, exactly
    # the seam the rest of this surface relies on — this rule only opens the
    # route to a bearer token at all, it changes nothing about the route
    # itself.
    _read("/api/session/{sid}/export", "sessions",
          note="download one owned session's export (also recorded as an artifact)"),
    _read("/openapi.json", "sessions", note="generate client types against the real app"),

    # Mobile lot M-A: the paired phone's own bootstrap/notifications/
    # sessions-read/send surface. The companion pairing token is minted
    # with scope="chat" (companion/pairing.py:COMPANION_SCOPE) on purpose —
    # a paired phone gets exactly this surface, not the broader "sessions"
    # scope that would also open /api/session, /api/chat_stream, etc.
    # directly. Without this rule the deny-by-default matrix above would
    # 403 every companion-token request before it ever reached
    # routes/mobile_routes.py's own require_admin-equivalent gate.
    Rule(ANY_METHOD, "/api/mobile", ("chat",), prefix=True, effect="external",
         note="the paired phone's own bootstrap/notifications/sessions/send surface"),
)


def api_rule_for(method: str, path: str) -> Optional[Rule]:
    """The rule that opens `path` to an API token, or None when none does."""
    for rule in API_TOKEN_RULES:
        if rule.matches(method, path):
            return rule
    return None


def api_token_allowed(method: str, path: str, scopes: Iterable[str]) -> Tuple[bool, str]:
    """(allowed, reason). The reason is what the 403 says, so it has to be true.

    Deny by default: no rule means the route was never opened to tokens, and
    saying so is more useful than "forbidden".
    """
    rule = api_rule_for(method, path)
    if rule is None:
        return False, ("this route is not part of the API-token surface: tokens reach only "
                       "the chat, session, codex-skill and dispatch routes")
    held = {str(s).strip() for s in (scopes or ()) if str(s).strip()}
    missing = set(rule.requires) - held
    if missing:
        return False, "API token missing required scope: " + " and ".join(sorted(missing))
    if held.intersection(rule.scopes):
        return True, ""
    required = " or ".join(sorted(rule.scopes)) if len(rule.scopes) <= 3 else "one of its scopes"
    return False, f"API token missing required scope: {required}"


def api_surface() -> Dict[str, Tuple[str, ...]]:
    """Legacy any-of surface view; inspect Rule.requires for additional all-of gates."""
    out: Dict[str, Tuple[str, ...]] = {}
    for rule in API_TOKEN_RULES:
        key = f"{'|'.join(sorted(rule.methods))} {rule.path}{'*' if rule.prefix else ''}"
        out[key] = rule.scopes
    return out
