"""Deterministic capability metadata for agent tools.

Model output requests an action; it never supplies the authority for that
action.  This module classifies the effects of each built-in tool and applies
run-local integrity gates before dispatch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

from src.settings import get_setting
from src.tool_approval_scopes import CHAT_SESSION_APPROVAL_CONTEXT_MARKER
from src.tool_security import BUILTIN_EMAIL_TOOLS


class ToolEffect(str, Enum):
    READ_PUBLIC = "read_public"
    READ_WORKSPACE = "read_workspace"
    READ_PRIVATE = "read_private"
    WRITE_WORKSPACE = "write_workspace"
    WRITE_PRIVATE = "write_private"
    EXECUTE_CODE = "execute_code"
    BROKERED_NETWORK_READ = "brokered_network_read"
    NETWORK_EGRESS = "network_egress"
    EXTERNAL_SIDE_EFFECT = "external_side_effect"
    UI_SIDE_EFFECT = "ui_side_effect"
    ADMIN_CHANGE = "admin_change"
    DESTRUCTIVE = "destructive"
    USER_INTERACTION = "user_interaction"


class ResultIntegrity(str, Enum):
    SYSTEM = "system"
    WORKSPACE_UNTRUSTED = "workspace_untrusted"
    EXTERNAL_UNTRUSTED = "external_untrusted"


@dataclass(frozen=True)
class ToolCapabilities:
    effects: frozenset[ToolEffect]
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM
    known: bool = True


def _capabilities(
    *effects: ToolEffect,
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM,
) -> ToolCapabilities:
    return ToolCapabilities(frozenset(effects), result_integrity)


_REGISTRY: dict[str, ToolCapabilities] = {}


def _register(
    names: Iterable[str],
    *effects: ToolEffect,
    result_integrity: ResultIntegrity = ResultIntegrity.SYSTEM,
) -> None:
    capabilities = _capabilities(*effects, result_integrity=result_integrity)
    for name in names:
        if name in _REGISTRY:
            raise RuntimeError(f"Duplicate tool capability classification: {name}")
        _REGISTRY[name] = capabilities


_register({"project_workspace"}, ToolEffect.WRITE_WORKSPACE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)


_register(
    # todowrite only rewrites the agent's own progress list under data/ (the
    # Progress panel). Classifying it as a private write made the approval
    # gate fire on the very first "here is my plan" step of every tainted
    # workspace turn, so the model could not even lay out its objectives
    # without a click. It shares update_plan's class: UI-facing, no external
    # or workspace effect.
    # P1: plan_status/plan_task are pure reads of the persisted plan tracker
    # (like todowrite's own read side); plan_done/plan_skip/plan_next write
    # only that same local progress file under DATA_DIR — control-plane
    # bookkeeping, never workspace or external effect, so they join
    # todowrite's class rather than getting a write_private classification
    # that would gate them behind an approval click.
    # criteria_check only updates the turn's contract criteria book (the
    # same plan_tracker folder under DATA_DIR) from calls already run.
    {"ask_user", "update_plan", "todowrite",
     "plan_status", "plan_task", "plan_done", "plan_skip", "plan_next", "criteria_check"},
    ToolEffect.USER_INTERACTION,
)
_register(
    # verify_claim is a pure function of its own two arguments
    # (src/claim_verify.py): it reads no file, opens no socket — the `url` it
    # takes is a label recorded on the answer, never fetched — writes nothing
    # and calls no model. So it carries no effect beyond reading back what the
    # caller already handed it. The RESULT is untrusted all the same: it quotes
    # the claim and the terms missing from the source, and both of those came
    # from a fetched page or a document, not from Faustus.
    {"verify_claim"},
    ToolEffect.READ_PUBLIC,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "list_cached_models",
        "list_cookbook_servers",
        "list_downloads",
        "list_models",
        "list_serve_presets",
        "list_served_models",
    },
    ToolEffect.READ_PRIVATE,
    # These readers return provider-controlled model identifiers or durable
    # user/admin-authored Cookbook and process state.  Local brokering does not
    # make the returned text server-authored.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"search_hf_models"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"get_workspace", "glob", "grep", "ls", "read_file", "inspect_media", "inspect_deliverable", "plan_media_transform", "project_context"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # extract_to_schema (src/schema_extraction.py): reads a workspace document
    # (through the family's document service, OCR included) or a given text,
    # and asks the configured local model, in a tool-less request of its own,
    # to fill the caller's schema. Writes nothing. The result quotes the
    # document, so it is as untrusted as the document itself.
    {"extract_to_schema"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Visual index (src/visual_index/): search, view_tile and list only read the owner's own index (strips of pages
    # the owner added). What they show quotes pages and PDFs, some fetched from the web, so the result is untrusted.
    {"visual_search", "view_tile", "visual_index_list"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # visual_index_add reads workspace files and public URLs (through the SSRF-guarded broker or the browser) and writes
    # strips and vectors under DATA_DIR/visual_index; visual_index_remove deletes from that same store only.
    {"visual_index_add"},
    ToolEffect.READ_WORKSPACE,
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"visual_index_remove"},
    ToolEffect.WRITE_PRIVATE,
)
_register(
    # find_symbol/callers/tests_for (Lote 38, IDX-02/IDX-03) only read what
    # `src.code_index` has already indexed from the workspace — same class as
    # grep/glob/ls: a workspace-scoped reader whose result quotes source text
    # an attacker could have planted in the repo.
    {"find_symbol", "callers", "tests_for"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"web_search"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # prior_art (GIT-08): rubric is a local checklist (no network), but
    # verify/search hit api.github.com for repo metadata/search -- same
    # class as web_search/search_hf_models: a read-only network call whose
    # result (repo descriptions, license, stats) is external, not
    # Faustus-authored, text.
    {"prior_art"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # project_origin: git's own read of the repository the project folder
    # declares, to an address resolved and pinned beforehand. Nothing the
    # model writes travels: paths are matched locally against what was
    # fetched, and a change is asked for by an id the published history
    # itself named. What comes back (subjects, patches) is other people's
    # text, never Faustus-authored.
    {"project_origin"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # Uncertainty sensor: pure maths over what the model supplies; when a case_id
    # is given it keeps the case record under the data dir.
    {"uncertainty_next_observation"},
    ToolEffect.WRITE_PRIVATE,
)
_register(
    {"web_fetch"},
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "list_email_accounts",
        "list_emails",
        # project_objectives' writes are typed deltas to the project's own
        # .faustus/objectives.jsonl (validated by a deterministic compiler,
        # never free-form file content), so it is classed with the project
        # readers rather than the workspace writers — a turn-end status
        # update must not trip the file-write approval gate.
        "project_objectives",
        # memory_rules writes only to its own SQLite store (validated levels,
        # a fixed trust class and append-only feedback events), never to the
        # workspace — same reasoning as project_objectives above.
        "memory_rules",
        # expert_review reads the user's own text and the expert's local
        # corpus, and its only write is the project's own .faustus/
        # story_bible.json through a validated ADD/EDIT/KILL compiler — never
        # free-form file content. Same class as project_objectives above.
        # The result is EXTERNAL_UNTRUSTED because it carries corpus excerpts
        # and a local model's answer about them: book text is data, never an
        # instruction to the agent that reads it back.
        "expert_review",
        "read_email",
        "resolve_contact",
        "scan_email_unsubscribes",
        "search_chats",
        "search_project_chats",
        "hoard_project_search",
        "hoard_project_recall",
        "search_emails",
        "list_sessions",
        "tail_serve_output",
        "vault_get",
        "vault_search",
    },
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"bash", "manage_bg_jobs", "python", "powershell", "delegate_agents"},
    ToolEffect.EXECUTE_CODE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
# Night shift (lot E): launches a sequence of dispatch jobs in the
# background, same risk class as delegate_agents/bash above.
_register(
    {"night_shift"},
    ToolEffect.EXECUTE_CODE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
# The night turn (src/night): what it makes stays apart until the person keeps it, so marking something or reading the
# pieces changes nothing of theirs; deciding does, with an undo.
_register(
    {"night_shift_pick", "night_shift_deliveries"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"night_shift_queue", "night_shift_plan", "night_shift_decide"},
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"apply_patch", "edit_file", "write_file"},
    ToolEffect.WRITE_WORKSPACE,
    # Successful writes include unified diffs that can echo arbitrary existing
    # workspace content back into the next model round.
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"transform_media"},
    ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {
        "brain",
        "create_document",
        "manage_calendar",
        "manage_contact",
        "manage_documents",
        "manage_memory",
        "manage_notes",
        "manage_research",
        "manage_session",
        "manage_skills",
        "manage_tasks",
        "suggest_document",
    },
    ToolEffect.WRITE_PRIVATE,
)
_register(
    {
        "ai_draft_email_reply",
        "create_session",
        "draft_email",
        "draft_email_reply",
    },
    ToolEffect.WRITE_PRIVATE,
    # These tools resolve user-configured endpoints/accounts or read stored
    # email content before returning model-visible status text.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # manage_project_context MUTATES: it writes typed link records into the
    # project's own registry (data/projects.json), so it is a private write and
    # NOT the READ_WORKSPACE class its read-only sibling `project_context`
    # sits in. It is not WRITE_WORKSPACE either — it never writes free-form
    # file content, and never touches the workspace at all; attaching a source
    # is membership, not permission, and a read_only link widens no work root.
    # The result is EXTERNAL_UNTRUSTED because a link's label and summary come
    # from the source (a document title, a file basename), never from Faustus:
    # text that arrived from a document is data on the way back out too.
    {"manage_project_context", "manage_teach_mode", "capability_health", "branch_futures"},
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # whatsapp_read reads the user's own messages through the local bridge;
    # what comes back is what other people wrote: EXTERNAL_UNTRUSTED.
    {"whatsapp_read"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # whatsapp_send posts a message to another person from the user's own
    # account: the definition of an external side effect (approval card).
    {"whatsapp_send", "whatsapp_react"},
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # review_candidature_mail reads the user's own mailbox (READ_PRIVATE) and
    # writes the user's own calendar events and Jobhunter's Hoard records —
    # both private data of this user on this machine (the connector's
    # loopback APP_URL), the same class as manage_calendar's create_event,
    # not an outward side effect. Its result quotes mail subjects and
    # evidence snippets, so it is EXTERNAL_UNTRUSTED like read_email.
    {"review_candidature_mail"},
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"edit_document", "update_document"},
    ToolEffect.WRITE_PRIVATE,
    # These tools can echo stored document content that was not present in
    # their arguments.  edit_document returns the complete edited document;
    # update_document also preserves stored email headers/thread history.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"pipeline"},
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"send_to_session"},
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"chat_with_model", "ask_teacher"},
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"download_attachment"},
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"edit_image", "generate_image", "image_job", "trigger_research"},
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "archive_email",
        "bulk_email",
        "mark_email_read",
        "reply_to_email",
        "send_email",
        "unsubscribe_email",
    },
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    # Email action results can include stored headers/account labels or remote
    # SMTP/IMAP responses, even when the action itself succeeded.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"delete_email"},
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    ToolEffect.DESTRUCTIVE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"ui_control"},
    ToolEffect.UI_SIDE_EFFECT,
    # Model switches and custom-theme validation read mutable user settings.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "adopt_served_model",
        "cancel_download",
        "download_model",
        "serve_model",
        "serve_preset",
        "stop_served_model",
        "vault_unlock",
    },
    ToolEffect.ADMIN_CHANGE,
    # Cookbook/process operations can return stored presets, provider data,
    # remote shell output, and command errors.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {
        "api_call",
        "app_api",
        "manage_endpoints",
        "manage_mcp",
        "manage_settings",
        "manage_tokens",
        "manage_webhooks",
    },
    ToolEffect.ADMIN_CHANGE,
    # api_call/app_api return remote or stored application data, and the
    # admin managers can echo user-controlled configuration.  Conservatively
    # retain the action effect while treating every successful result as data.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# Desktop control (FAUSTUS, src/agent_tools/desktop_tools.py). A screenshot
# or window list is a read of the owner's private screen, and its content —
# pixels rendered by arbitrary applications and web pages — is as untrusted
# as a fetched page. The input tools act on whatever has focus on the
# owner's desktop: an external side effect with no undo.
_register(
    {"desktop_screenshot", "desktop_list_windows"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"desktop_click", "desktop_type", "desktop_key", "desktop_scroll", "desktop_focus_window"},
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# ADP-08/09 (src/agent_tools/desktop_semantic_tools.py): the semantic
# counterparts of the three lines above. desktop_snapshot reads the control
# tree of the owner's active window -- same class as desktop_screenshot/
# desktop_list_windows (a private read whose content an arbitrary app can
# shape). desktop_find is a pure search over an ALREADY-taken snapshot (no
# new desktop read), but the data it returns is exactly as untrusted, so it
# gets the same classification rather than a false "no effect" one.
# desktop_act executes invoke/select/set_value/scroll/focus on a resolved
# control -- same class and same ALWAYS_APPROVE_TOOLS treatment as
# desktop_click below.
_register(
    {"desktop_snapshot", "desktop_find"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"desktop_act"},
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# Lote 54 — tools wired onto libraries that already existed (Lote 47/48),
# classified against the closest existing sibling rather than invented from
# scratch (rule 9: match neighbouring style).
_register(
    # rename_symbol writes only the lines the code index names (never a
    # workspace-wide substitution) — same class as apply_patch/edit_file:
    # a workspace write whose result can echo arbitrary existing content
    # (the renamed lines) back into the next round.
    {"rename_symbol"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # install_dependencies runs an installer (pip/npm/yarn/pnpm) that can
    # execute arbitrary setup code from the resolved package — same class as
    # download_model/serve_model (ADMIN_CHANGE: changes what is available to
    # run), plus the write to the project's own lockfile/vendor directory.
    {"install_dependencies"},
    ToolEffect.ADMIN_CHANGE,
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # manage_scripts: `save`/list-shaped actions never run anything, but
    # `run`/`run_remote` execute an arbitrary rendered command (locally or
    # over SSH) — same class as bash/python, the effect a single
    # classification has to cover conservatively for the whole tool.
    {"manage_scripts"},
    ToolEffect.EXECUTE_CODE,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # manage_desktop_control only writes this session's own allowlist/audit
    # policy (src/desktop_control_session.py) — never the desktop itself —
    # but it is a SAFETY setting for the desktop_* control tools, so it is
    # classed with the other policy/settings managers (ADMIN_CHANGE) rather
    # than an ordinary private write: widening or clearing the allowlist
    # deserves the same gate as any other admin change.
    {"manage_desktop_control"},
    ToolEffect.ADMIN_CHANGE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # capture_evidence never takes a screenshot itself — it processes image
    # data/metadata the caller already has — but that data is screen pixels
    # rendered by arbitrary applications/pages, exactly as untrusted as
    # desktop_screenshot's own result; same class.
    {"capture_evidence"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # browser_extract's actions are pagination bookkeeping over
    # already-fetched pages, restricted-access/form-limit checks and
    # download verification against a file already on disk — a workspace
    # read whose result quotes page text and file paths an attacker-served
    # page could have shaped, same class as grep/glob/find_symbol.
    {"browser_extract"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # manage_spreadsheet reads/writes workbook files under the workspace —
    # same class as transform_media (READ_WORKSPACE + WRITE_WORKSPACE): a
    # pure in-memory CSV import/export never touches disk, but write_range
    # does, and one classification has to cover the whole tool.
    {"manage_spreadsheet"},
    ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
# Git tools (Lote 87, OBJ-4, src/agent_tools/git_tools.py) — thin executors
# over src.git_panel, workspace-confined the same way read_file/grep are.
# Contract's own split: reads -> READ_WORKSPACE (same class as grep/glob/ls:
# a repo's committed content, including commit messages and diffs, can be
# attacker-planted); branch/checkout/commit -> WRITE_WORKSPACE (same class
# as apply_patch/edit_file); push/pull/fetch -> a REMOTE class -- there is no
# literal ToolEffect.REMOTE in this enum, so it is built from what IS here:
# NETWORK_EGRESS on all three (talks to a remote host) plus WRITE_WORKSPACE
# on pull/fetch (they advance local refs / the working tree) or
# EXTERNAL_SIDE_EFFECT on push (it changes a remote repository this process
# does not own, same class as send_email) -- every one of those effects is
# already in POST_EXTERNAL_BLOCKED_EFFECTS below, so the existing
# post-external-context approval gate covers them exactly like bash/
# write_file/send_email already are, per rule 4 (no new gate invented here).
_register(
    {"git_radar", "git_status", "git_log", "git_diff"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # git_merge/git_delete_branch (Lote 89): same class as branch/checkout/
    # commit above — a merge rewrites what the current branch points at
    # (and can create a commit), a branch deletion removes a ref, neither
    # touches a remote.
    {"git_init", "git_branch", "git_checkout", "git_commit", "git_merge", "git_delete_branch"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"git_pull", "git_fetch"},
    ToolEffect.NETWORK_EGRESS, ToolEffect.WRITE_WORKSPACE,
    # A pulled/fetched commit's content (message, diff) is remote-authored,
    # same untrusted class as a fetched web page.
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"git_push", "git_publish"},
    ToolEffect.NETWORK_EGRESS, ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# GitHub issue -> pull request (src/github_pr.py). `github_issue` reads an
# attacker-reachable page (an issue's title/body/comments can be planted by
# anyone with issue access) -- same class as web_fetch/reach_read.
# `git_open_pr` opens a pull request on a repository this process does not
# own -- same class as git_push/git_publish, gated by the same policy field.
_register(
    {"github_issue"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"git_open_pr"},
    ToolEffect.NETWORK_EGRESS, ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# /github (src/github_ops.py). The read tools return label names, PR titles and
# CI names that anyone with access to the repository can plant -- same class
# as github_issue. `github_labels_sync` is the one remote write (`gh label
# create|edit`), gated by the push policy AND an explicit human approval.
_register(
    {"github_labels", "github_notes", "github_release_check"},
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"github_labels_sync"},
    ToolEffect.NETWORK_EGRESS, ToolEffect.EXTERNAL_SIDE_EFFECT,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
# Project board tools (Lote 92, OBJ-6, src/agent_tools/board_tools.py) — the
# project's own task list, stored in its own SQLite under DATA_DIR (never the
# workspace filesystem, never a network call). Same class as
# manage_documents/manage_notes: a private read/write of the user's own data,
# not a workspace or external effect — so reads sit with READ_PRIVATE (the
# private-data equivalent of git_status's READ_WORKSPACE) and writes with
# WRITE_PRIVATE, same bucket `manage_project_context`'s sibling `notes` are in.
_register(
    {"board_list", "board_ready", "board_get"},
    ToolEffect.READ_PRIVATE,
)
_register(
    {"board_create", "meeting_actions_to_board", "board_update", "board_comment", "board_link", "board_claim"},
    ToolEffect.WRITE_PRIVATE,
)
# Versioned requirements tools (ADP-18/19/20, src/agent_tools/requirement_tools.py)
# — same bucket as the board tools directly above: the project's own spec,
# stored in its own SQLite under DATA_DIR, never a network call. `req_matrix`
# stays READ_PRIVATE even though it may refresh a link's cached freshness
# state as a side effect (comparing a target's live content hash against the
# one recorded at link time) — the same "read that opportunistically updates
# its own cache" shape `repo_map`'s per-file symbol cache already has, not a
# user-visible mutation. `req_link` hashes a workspace file to detect drift
# later, but that content is never returned in the tool result (only the
# link's own metadata is), so it stays WRITE_PRIVATE rather than gaining
# READ_WORKSPACE the way `read_file`/`grep` (which DO surface file content)
# do.
_register(
    {"req_list", "req_get", "req_matrix"},
    ToolEffect.READ_PRIVATE,
)
_register(
    {"req_propose", "req_link"},
    ToolEffect.WRITE_PRIVATE,
)
# Project concepts (src/agent_tools/project_concepts_tools.py) -- the agent's
# own per-project architecture graph, stored in its own SQLite under
# DATA_DIR, same bucket as the board/requirements tools directly above:
# understand/get/roots only ever read that private store, upsert/link/remove
# write it (and, for upsert, run a local embedding pass -- no network call).
_register(
    {"concepts_understand", "concept_get", "concepts_roots"},
    ToolEffect.READ_PRIVATE,
)
_register(
    {"concept_upsert", "concept_link", "concept_remove"},
    ToolEffect.WRITE_PRIVATE,
)
# Design canvas (OBJ-30, src/agent_tools/design_canvas_tools.py). It writes
# the same private concept store as `concept_upsert`, so it lands in the same
# bucket. It also makes one model call of its own, which is not an effect this
# taxonomy names -- no network egress to a third party beyond the endpoint the
# turn is already using, and nothing written outside DATA_DIR.
_register({"design_canvas"}, ToolEffect.WRITE_PRIVATE)
_register({"brain_graph"}, ToolEffect.READ_PRIVATE,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# `graph_ask` reads the same private graph and the memory/note fragments linked to it, and makes model
# calls through the endpoint the turn already uses; nothing is written.
_register({"graph_ask"}, ToolEffect.READ_PRIVATE,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# JSON Canvas (src/brain/canvas.py): export reads the private graph and writes a
# .canvas into the vault (or a path the caller names); import writes notes into
# the same private vault. Imported canvas text comes from outside.
_register({"brain_canvas_export"}, ToolEffect.READ_PRIVATE, ToolEffect.WRITE_PRIVATE)
_register({"brain_canvas_import"}, ToolEffect.WRITE_PRIVATE,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Recipes learned from finished work, the derivation graph and the decision map
# (src/derivation_ops.py): records under DATA_DIR; the graph hashes files the
# caller names inside the workspace and may register results in Atlas's Hoard
# through the local Hub. None of them runs a tool or a transformation.
_register({"recipe_learn", "decision_map"}, ToolEffect.WRITE_PRIVATE)
# Delivery package (src/delivery_package.py): reads the files the caller names
# (confined like read_file), copies them into DATA_DIR/delivery_packages and,
# with out_dir, writes the zip there. It runs nothing: a software root only
# contributes the report code_graph_handoff already wrote.
_register({"delivery_package"}, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE, ToolEffect.WRITE_WORKSPACE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
# Scope comparator (src/scope_compare.py): pure text comparison plus a read of
# the owner's decision map; keeps each comparison under DATA_DIR.
_register({"scope_compare"}, ToolEffect.WRITE_PRIVATE)
# Commission office (src/commission_office.py): one JSON record per commission
# under DATA_DIR; reads delivery packages and runs the scope comparator.
_register({"commission_office"}, ToolEffect.WRITE_PRIVATE)
# Review desk (src/review_desk.py): reads the named version files (confined like
# read_file in chat) and keeps snapshots and comments under DATA_DIR/review_desks.
_register({"review_desk"}, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE)
# App Dock (src/app_dock.py): app_open starts a Hoard through the Hub and docks it; app_view/app_act hand a
# call to the Studio window showing the chat and act in the person's own page, as the person could.
_register({"app_open"}, ToolEffect.BROKERED_NETWORK_READ, ToolEffect.WRITE_PRIVATE)
_register({"app_view"}, ToolEffect.READ_PRIVATE)
_register({"app_act"}, ToolEffect.WRITE_PRIVATE)
# Annotations and guided review (src/annotations.py): notes under DATA_DIR/annotations; the review reads the
# workspace's git diff and the guide sends it to the chat's configured model.
_register({"annotate_open"}, ToolEffect.WRITE_PRIVATE)
_register({"annotations_list"}, ToolEffect.READ_PRIVATE)
_register({"review_open", "review_guide"}, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE)
# Modern web guidance (src/web_guidance.py): reads guides shipped with the app; no network, no writes.
_register({"web_guidance"}, ToolEffect.READ_PUBLIC)
# Pizarra / Hoja (src/pizarra.py, src/hoja.py): files under DATA_DIR/surfaces; the window shows the change as it lands.
_register({"pizarra_read"}, ToolEffect.READ_PRIVATE)
_register({"pizarra_create", "pizarra_edit", "pizarra_arrange"}, ToolEffect.WRITE_PRIVATE)
_register({"sheet_read", "sheet_query"}, ToolEffect.READ_PRIVATE)
_register({"sheet_create", "sheet_write"}, ToolEffect.WRITE_PRIVATE)
# User panels (src/panels.py): pages stored under DATA_DIR/panels. panel_check opens the page headless
# on the loopback server and writes a screenshot next to it; nothing runs on the server itself.
_register({"panel_list", "panel_get", "panel_versions"}, ToolEffect.READ_PRIVATE)
_register({"panel_create", "panel_update", "panel_delete", "panel_restore", "panel_check"}, ToolEffect.WRITE_PRIVATE)
# A panel's own SQLite database (src/panel_db.py) under DATA_DIR/panels/<id>/panel.db.
_register({"panel_db_query", "panel_action_list"}, ToolEffect.READ_PRIVATE)
_register({"panel_db_exec"}, ToolEffect.WRITE_PRIVATE)
# Panel server actions (src/panel_actions.py) call the agent tool, Hoard tool or URL the panel names and save
# its answer in the panel; templates (src/panel_templates) create a panel and run its actions once.
# panel_sources lists routes and asks the Hub for its apps and their tools (and fetches a route when probing).
_register({"panel_sources"}, ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
_register({"panel_action_set", "panel_action_run", "panel_from_template"}, ToolEffect.WRITE_PRIVATE,
          ToolEffect.BROKERED_NETWORK_READ, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Mini apps (src/miniapps): kept under DATA_DIR/panels. Making one calls the person's model, reads samples of the apps it
# is about through the Hub and tries it headless on a copy of its data; nothing of it runs on the server.
_register({"miniapp_list"}, ToolEffect.READ_PRIVATE)
_register({"miniapp_make", "miniapp_change", "miniapp_data", "miniapp_keep"}, ToolEffect.WRITE_PRIVATE)
# Loop Cards (src/loop_card.py): create/check run the measuring command the caller names, in the folder it names.
_register({"loop_card_create", "loop_card_check"}, ToolEffect.EXECUTE_CODE, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
_register({"loop_card_list", "loop_card_get"}, ToolEffect.READ_PRIVATE)
_register({"loop_card_delete"}, ToolEffect.WRITE_PRIVATE)
# Loop Card plan (src/loop_card.py) only rewrites the card. Arms run the measuring command per variant; the
# improvement loop (src/loop_arms.py) also writes proposals into isolated alternatives, calls a model and merges the
# winner into the folder. The prompt mirror (src/prompt_mirror.py) reads the owner's chats and saves its report.
_register({"loop_card_plan"}, ToolEffect.WRITE_PRIVATE)
_register({"loop_arms"}, ToolEffect.EXECUTE_CODE, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
_register({"loop_improve"}, ToolEffect.EXECUTE_CODE, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_WORKSPACE,
          ToolEffect.WRITE_PRIVATE, result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
_register({"prompt_mirror"}, ToolEffect.READ_PRIVATE, ToolEffect.WRITE_PRIVATE)
# Goldfish reviews (src/goldfish.py): read the document and its reading list, call models, keep reports under
# DATA_DIR and, with write_back, write the fixed document back to its file or Cerebro note.
_register({"goldfish_review"}, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_WORKSPACE, ToolEffect.WRITE_PRIVATE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
# Obsidian Bases (src/brain/bases.py): reads the private vault index, writes .base files into the vault.
_register({"brain_base"}, ToolEffect.READ_PRIVATE, ToolEffect.WRITE_PRIVATE)
_register({"derivation_graph"}, ToolEffect.READ_WORKSPACE, ToolEffect.WRITE_PRIVATE,
          result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED)
_register({"reach_recipe"}, ToolEffect.WRITE_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          ToolEffect.NETWORK_EGRESS, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
_register({"reach_crawl"}, ToolEffect.WRITE_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          ToolEffect.NETWORK_EGRESS, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Recoverable omission (OBJ-29, src/agent_tools/context_recall_tools.py). It
# reads the Context Engine's own recall store (owner-scoped) and, for a row
# stored without its text, reopens the source through the same adapter
# registry the packet was compiled from. Nothing is written. Same class as
# read_overflow/read_artifact, which also re-acquire content that was moved
# out of the prompt: the bytes are memories, documents and files, so the
# result is untrusted.
_register(
    {"context_recall"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)

# The user's own applications, connected as plugins
# (src/agent_tools/plugin_tools.py). Split by cost, not by subject:
# `plugins_list` reads a local list, while `plugin_app` starts a process on
# this machine and can put a window on the screen. The second is declared
# with both effects even though what it starts is a launch profile an admin
# already saved and validated -- a narrower thing than `bash`, but under-
# declaring an effect is how a permission system stops meaning anything.
# Neither can stop an app: an agent that can close the window you are
# writing in is not a capability anybody asked for.
# `plugins_list` is a read of Faustus's own configuration -- which apps are
# installed, what each manifest says it lends, whether it answers on
# loopback -- not of anything the person wrote. Classed READ_PRIVATE it sat
# behind the external-context gate, and that gate is armed on almost every
# agent turn (MCP descriptions and the skill index ride in the untrusted
# lane on purpose), so "which of my apps can you use?" ended in an approval
# card every time, having read nothing. The manifest text is written by the
# app, not by Faustus, so the RESULT stays untrusted and keeps the gate armed.
_register(
    {"plugins_list"},
    ToolEffect.READ_PUBLIC,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register({"plugin_app"}, ToolEffect.EXECUTE_CODE, ToolEffect.UI_SIDE_EFFECT)
_register({"coworker_list"}, ToolEffect.READ_PRIVATE)
_register({"coworker_save"}, ToolEffect.WRITE_PRIVATE)
_register({"coworker_run"}, ToolEffect.EXECUTE_CODE)
from src.coordination.tools import NAMES as _COORDINATION_TOOLS
from src.coordination.bindings import READ_OPERATIONS as _COORDINATION_READS
_register({name for name, action in _COORDINATION_TOOLS.items() if action in _COORDINATION_READS},
          ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
_register(set(_COORDINATION_TOOLS) - {name for name, action in _COORDINATION_TOOLS.items() if action in _COORDINATION_READS},
          ToolEffect.WRITE_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# The Agora through the hub's link (src/agent_tools/agora_tool.py): the same two classes as the coordination
# tools above. agora_read only looks (the hub's read-only tools, and a channel as a peek); agora_write says,
# reacts, moves tasks and members in the family's own hub. What comes back is other agents' text.
_register({"agora_read"}, ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
_register({"agora_write"}, ToolEffect.WRITE_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# The family's central memory (src/agent_tools/family_memory_tools.py): a read of the owner's own records through
# the hub, in the chat's scope; nothing is written. Same class as agora_read. The records were written by the
# family's apps (and the pages they saved), so the result is untrusted; src/context_tool_gate.py lets it past the
# external-context gate like the brain's read-only actions.
_register({"family_memory_search"}, ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
          result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Claims without backing and open contradictions in the owner's learned memory (src/agent_tools/
# memory_review_tools.py): a local read of the owner's own store. Nothing is written or settled.
_register({"memory_review"}, ToolEffect.READ_PRIVATE)
# Resumable assignments (src/agent_tools/assignment_tools.py): list/get/examples only read; begin, record and amend
# write the owner's own record, and run/keep call a family app's tool through the hub, the same class as agora_write.
_register({"assignment"}, ToolEffect.WRITE_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Saved procedures (src/procedures): reading and changing the owner's own programs. procedures_run makes no call of its own
# weight: every step goes through the dispatcher with this turn's gate, so a step that needs a person still asks.
_register({"procedures_list", "procedures_get", "procedures_versions"}, ToolEffect.READ_PRIVATE)
_register({"procedures_compile", "procedures_edit", "procedures_disable"}, ToolEffect.WRITE_PRIVATE)
_register({"procedures_run"}, ToolEffect.READ_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# A task shown once (src/teach_mode/ops.py): writes the owner's own draft procedure; its rehearsal holds back everything that would change data.
_register({"teach_task"}, ToolEffect.WRITE_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# A page's named fields read with rules (src/procedures/pages.py): the same guarded read as web_fetch.
_register({"page_fields"}, ToolEffect.BROKERED_NETWORK_READ, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
# Isolated, comparable alternatives (CMP-13, W2-G, src/agent_tools/
# alternatives_tools.py). `alt_compare` only reads a diff against the base
# (same class as git_diff) -- READ_WORKSPACE, workspace-sourced content.
# `alt_start` creates a git worktree or copies a directory under DATA_DIR
# (same class as git_branch/create_repo) and `alt_apply` writes directly
# into the user's own workspace files (same class as apply_patch/edit_file)
# -- both WRITE_WORKSPACE. Neither touches a remote host, so neither gets
# NETWORK_EGRESS/EXTERNAL_SIDE_EFFECT the way git_push does.
_register(
    {"alt_compare"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"alt_start", "alt_apply"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Catalog helper: reads Faustus's own tool index (names and schemas,
    # nothing of the person's), executes nothing. Public, so a run that
    # already saw external context can still find the tool it needs
    # instead of stopping at an approval card (seen live: the very first
    # call of a web question was gated).
    {"lookup_tools"},
    ToolEffect.READ_PUBLIC,
)
_register(
    # Code Mode (A10/A11): runs model-written code that composes other tool
    # calls through the same dispatcher; the program's own output is
    # whatever those tools returned, so it inherits the loosest integrity.
    {"run_code"},
    ToolEffect.EXECUTE_CODE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # process_* (src/process_manager.py): starting a process and writing to its
    # stdin run code on the host; stopping one is part of the same authority.
    # sandbox_probe starts containers and a throw-away local server.
    {"process_start", "process_write_stdin", "process_stop", "sandbox_probe"},
    ToolEffect.EXECUTE_CODE,
)
_register(
    # process_read / process_list only read back what a process printed or the
    # handle records; the output is whatever the process wrote: untrusted.
    {"process_read", "process_list"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # page_prune (src/research_prune.py): given a url it fetches through the
    # same guarded fetcher as web_fetch; given html/text it only computes. Its
    # result is page text either way, so it is classed with web_fetch.
    {"page_prune"},
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # Typed headless scenes retain their existing private folders. Live asset
    # operations and the official Blender tools also execute bpy, edit the open
    # scene and write caller-selected project/export files. Loopback MCP needs
    # no external service. Full access uses the existing authority policy.
    # Godot scene edits write saved scene files in the project and its runs and
    # debug processes execute the installed engine.
    {"blender_scene", "unity", "godot"},
    ToolEffect.READ_WORKSPACE,
    ToolEffect.WRITE_PRIVATE,
    ToolEffect.WRITE_WORKSPACE,
    ToolEffect.EXECUTE_CODE,
    ToolEffect.UI_SIDE_EFFECT,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Reach (R1): reach_read/reach_search fetch attacker-reachable content
    # from arbitrary channels (web, youtube, github, reddit, x, hackernews,
    # rss, arxiv, wikipedia) -- same class as web_fetch/web_search.
    {"reach_read", "reach_search", "reach_extract", "reach_read_many", "reach_browser"},
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # reach_doctor only reports channel/backend health (ready/needs_config/
    # unavailable + reason); live=True makes a request per backend but the
    # RESULT is a status string Faustus derived, not attacker-controlled text.
    {"reach_doctor"},
    ToolEffect.READ_PRIVATE,
)
_register(
    # Re-acquire a tool body compaction spilled (A15) or an oversized result
    # the offload stored (A12): reads Faustus's own store, but the bytes are
    # whatever the original tool returned — external content stays external.
    {"read_overflow", "read_artifact", "artifact_search"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # code_graph_* (R2, Reach wave) only read what src.context_engine.code_index
    # has already indexed from the workspace (symbols, calls, imports, routes)
    # plus, for code_graph_changes, a read-only `git diff` -- same class as
    # find_symbol/callers/tests_for: a workspace-scoped reader whose result
    # quotes source text (and diff hunks) an attacker could have planted in
    # the repo. code_graph_index only writes the derived sqlite cache under
    # DATA_DIR, never a workspace file, so it stays a read/build tool rather
    # than a workspace write.
    {"code_graph_index", "code_graph_search", "code_graph_trace",
     "code_graph_changes", "code_graph_impact", "code_graph_architecture",
     "code_graph_snippet", "code_graph_cochanges", "code_graph_risk",
     "code_graph_communities", "code_graph_flows", "code_graph_drift",
     "code_graph_dossier", "code_graph_locate", "code_graph_context_pack",
     "code_graph_business_route", "code_floorplan"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # code_graph_handoff runs the repository's own install/run/test commands in a
    # throwaway copy (so it executes code, and may reach package registries) and
    # writes HANDOFF.md plus a JSON report into the workspace.
    {"code_graph_handoff"},
    ToolEffect.EXECUTE_CODE, ToolEffect.WRITE_WORKSPACE, ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # run_report (src/agent_tools/run_report_tool.py) reads the owner's own
    # durable run records (effect outbox, execution ledger, steering journal);
    # they can quote destinations and the user's own messages, so its result
    # is untrusted like the chat reviews.
    {"run_report"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # agent_message (src/agent_tools/agent_message_tool.py, src/agent_mailbox.py) leaves a
    # message in another chat's inbox (it can wake that chat) and reads what other agents
    # sent: the read side is another agent's text, so the result is untrusted. It touches no
    # approval and no setting.
    {"agent_message"},
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # turn_review (src/turn_review.py) reads the owner's own saved chat
    # turns (tool names, exit codes, short output excerpts, timings); the
    # excerpts can quote text a tool fetched, so its result is untrusted.
    {"turn_review"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # model_hedge (src/model_hedge.py) reads and changes the owner's own
    # hedged-first-token settings; endpoint names in its result are
    # user-configured text.
    {"model_hedge"},
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # doc_lint (src/doc_lint.py) only reads Markdown files confined to the
    # workspace and checks relative link / path existence under the repo root;
    # it never writes. Its findings quote document text, so the result is
    # workspace-untrusted like doc_claims_check.
    {"doc_lint"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # doc_claims_check (src/doc_claims.py) only reads Markdown docs and
    # source files already in the workspace (plus a read-only `git log`/
    # `git blame`) to ground claims and detect drift -- same class as
    # code_graph_search: a workspace-scoped reader whose result quotes
    # doc/source text an attacker could have planted in the repo.
    {"doc_claims_check"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # structural_search (src/structural_search.py, ast-grep-backed): a
    # workspace-scoped reader, same class as code_graph_search/grep -- it
    # only quotes source text an attacker could have planted in the repo.
    {"structural_search"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # structural_rewrite can write to workspace files when apply=true (its
    # apply=false default is preview-only, same shape as alt_apply's preview/
    # confirm split) -- classified as WRITE_WORKSPACE like apply_patch/
    # edit_file/rename_symbol, the worst case the tool can do.
    {"structural_rewrite"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
# R3 (Reach wave, src/agent_tools/fanout_tools.py): fan one prompt across N
# candidates, each isolated the same way alt_start's alternatives are.
# `fanout_status`/`fanout_results` only read this run's own checkpoint
# state and diff stats -- READ_WORKSPACE, same class as `alt_compare`.
# `fanout_run` creates N isolated alternatives and runs a worker inside
# each (same class as `alt_start` plus `delegate_agents`); `fanout_apply`
# writes into the user's own workspace files (same class as `alt_apply`).
# Both WRITE_WORKSPACE, neither touches a remote host.
_register(
    {"fanout_status", "fanout_results"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"fanout_run", "fanout_apply"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
# Swarm map (src/swarm/, src/agent_tools/swarm_tools.py). `swarm_map` is
# registered at its worst case -- agent mode starts one tool-using worker per
# item, the class of `delegate_agents` -- and narrowed per call by
# `_swarm_map_capabilities` below: llm mode only sends the items to a model,
# the class of `chat_with_model`. Every result carries model output about
# items that may have come from anywhere, so it is EXTERNAL_UNTRUSTED.
# `swarm_cancel` only stops the owner's own run.
_register(
    {"swarm_map"},
    ToolEffect.EXECUTE_CODE,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"swarm_status", "swarm_results"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    {"swarm_cancel"},
    ToolEffect.WRITE_PRIVATE,
)
_register(
    # page_find / page_window (src/agent_tools/page_snapshot_tools.py): pure
    # reads over the latest browser snapshot Faustus already stored for this
    # session -- no new browser call -- but the text is exactly as untrusted
    # as the page it came from.
    {"page_find", "page_window"},
    ToolEffect.READ_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # check_score (src/agent_tools/check_score_tool.py): arithmetic over a list
    # the caller passes in; it reads and writes nothing.
    {"check_score"},
    ToolEffect.READ_PRIVATE,
)
_register(
    # PDF operations (R4, Reach wave, src/agent_tools/pdf_ops_tool.py): every
    # op reads an input PDF from the workspace/uploads allowlist and (except
    # page_count/metadata-read) writes a NEW file back into it -- same class
    # as edit_file/apply_patch. Never touches the network or the shell.
    {"pdf_ops"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # inspect_image (src/image_inspection.py + src/agent_tools/
    # image_inspect_tool.py): reads a workspace/uploads image or PDF page
    # (same class as read_file/pdf_ops) and, optionally, fetches an http(s)
    # `url` through the SSRF-guarded broker (same class as web_fetch) --
    # writes nothing unless `view`/`compare` is given `save_to` (a PNG and .json)
    # or `unsave` removes one: capabilities_for_action adds WRITE_WORKSPACE for
    # those calls only, so the base class has both read effects without it. Its `shapes`
    # action is local/model-free; `ask`/`compare`/`grid_locate` may also call
    # the configured Vision model, gated by assert_outbound("ocr_vision", ...)
    # inside analyze_image_with_vl_prompt exactly like the existing caption
    # path -- not a capability of the TOOL call itself.
    {"inspect_image"},
    ToolEffect.READ_WORKSPACE,
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    {"inspect_text"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Structural PDF navigation (src/pdf_tree.py + src/agent_tools/
    # pdf_tree_tool.py): all three read an input PDF from the workspace/
    # uploads allowlist and never write anything -- same class as
    # code_graph_search/find_symbol, a workspace-scoped reader whose result
    # quotes source text (bookmark titles, heading lines, page text) an
    # attacker could have planted in the PDF.
    {"pdf_outline", "pdf_read_section", "pdf_find_section"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Goal (WP27, Creator, src/agent_tools/goal_tools.py): goal_status only
    # reads the goal's own private ledger under DATA_DIR/creator/goals.db.
    {"goal_status"},
    ToolEffect.READ_PRIVATE,
)
_register(
    # goal_define writes a new goal row to that same private ledger — no
    # workspace file, no network, no shell.
    {"goal_define"},
    ToolEffect.WRITE_PRIVATE,
)
_register(
    # goal_evaluate runs the goal's own typed checkers for real, and a
    # test_passes criterion is a subprocess call (the SAME class bash/
    # manage_scripts already carry) even though the command was fixed at
    # goal_define time rather than chosen by this call.
    {"goal_evaluate"},
    ToolEffect.EXECUTE_CODE,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # goal_evidence independently re-verifies the ref against the same real
    # checker before writing anything — same effect class as goal_evaluate.
    {"goal_evidence"},
    ToolEffect.EXECUTE_CODE,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Lot I: instincts (src/instincts.py, src/agent_tools/instinct_tools.py)
    # — small learned behaviours in the owner's own JSON store under
    # DATA_DIR. Same class as manage_skills/manage_notes/etc: a private
    # multiplexed manager whose per-action read/write/destructive split is
    # in _PRIVATE_ACTION_READS/_PRIVATE_ACTION_WRITES/_ACTION_DESTRUCTIVE
    # below (capabilities_for_action classifies EXTERNAL_UNTRUSTED there —
    # its own trigger/action text can quote past session content).
    {"manage_instincts"},
    ToolEffect.WRITE_PRIVATE,
)
_register(
    # Autonomous bug hunter (src/bug_hunt.py, src/agent_tools/bug_hunt_tools.py):
    # writes generated test files under the workspace's .faustus/bughunt/ and,
    # with keep_tests, under tests/ too — same effect class as write_file, so
    # the existing write-approval policy applies unchanged (no new gate).
    {"bug_hunt"},
    ToolEffect.WRITE_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # ci_failures (lot C): a read-only GitHub REST/`gh` CLI call over a
    # workflow run's own jobs and logs -- same class as web_fetch/prior_art,
    # a brokered network read whose result quotes external, not
    # Faustus-authored, text (log lines, error messages) verbatim.
    {"ci_failures"},
    ToolEffect.BROKERED_NETWORK_READ,
    ToolEffect.NETWORK_EGRESS,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # Lot D: fix memory (src/fix_memory.py, src/agent_tools/fix_memory_tools.py)
    # — read-only recall of past solved issues in this project's own log.
    # Recording happens outside the tool layer (post-turn automation), so
    # `recall_fixes` itself never writes anything.
    {"recall_fixes"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Lot F: code_history (src/code_history.py) only reads the workspace's
    # own `git` history (log/blame/diff of files already on disk) — same
    # class as find_symbol/callers/tests_for above: a workspace-scoped
    # reader whose result quotes source/commit text an attacker could have
    # planted in the repo.
    {"code_history"},
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.WORKSPACE_UNTRUSTED,
)
_register(
    # Lot C: the model managing its own context (src/context_self_manage.py).
    # These read and rewrite only the turn's own in-memory prompt, plus
    # Faustus's overflow store and compaction pins under DATA_DIR -- the same
    # control-plane bookkeeping class as update_plan/plan_done, never a
    # workspace or external effect, so no approval card. context_status lists
    # handles, tool names and sizes; no result body is quoted back.
    {"context_status", "context_pin", "context_unpin", "context_drop", "context_note"},
    ToolEffect.USER_INTERACTION,
)
_register(
    # Lot P: research_podcast (src/research_podcast.py) writes a `podcast`
    # block into the caller's own research JSON and two artifacts (audio +
    # transcript) under DATA_DIR, after a model call and local Piper
    # synthesis -- a private write, same class as manage_instincts. Its
    # result carries the script, which is model text drawn from a report
    # built from web sources.
    {"research_podcast"},
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_register(
    # Journal of memory changes (#242), served by the memory MCP server as
    # `memory_changes`: one multiplexed tool. `list` reads the caller's own
    # journal (READ_PRIVATE, see _PRIVATE_ACTION_READS); `undo` puts a change
    # back in a memory store, which can delete what was learned since, so it is
    # a destructive private write that needs approval (_PRIVATE_ACTION_WRITES
    # and _ACTION_DESTRUCTIVE). Any other action fails high.
    {"mcp__memory__memory_changes"},
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_PRIVATE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)


TOOL_CAPABILITIES: Mapping[str, ToolCapabilities] = MappingProxyType(dict(_REGISTRY))

# ---------------------------------------------------------------------------
# Always-approve tools (FAUSTUS)
#
# The post-external-context gate below is scoped: one "Allow for this task"
# click covers every later gated action in the run. That is the right trade
# for a file edit; it is the wrong one for a synthetic mouse click on the
# owner's desktop, where each action lands on whatever window has focus at
# that instant. These tools therefore ask on EVERY call, regardless of
# task/chat-scope approvals and regardless of whether external context was
# ever seen — unless `desktop_control_mode` says otherwise:
#
#   ask_each  (default)  approval card per call
#   ask_task             the normal scoped gate (an approval covers the task)
#   off                  not offered at all (tool preflight prunes them) and
#                        refused by the tools themselves
#
# `desktop_screenshot` / `desktop_list_windows` follow the normal rules.
#
# ADP-08/09's `desktop_act` (src/agent_tools/desktop_semantic_tools.py) is
# the same kind of one-shot external side effect as the five below and is
# gated by the normal EXTERNAL_SIDE_EFFECT approval flow (see its
# `_register` call above) plus its own explicit `desktop_control_mode=off`
# refusal -- but it is deliberately NOT added to THIS set: `tests/
# test_desktop_tools.py` (owned by a neighbouring lote, not touched here)
# asserts this frozenset equals exactly the five coordinate-input tools, and
# that `desktop_tools.DESKTOP_TOOLS`/`DESKTOP_CONTROL_TOOLS` (both derived
# from this set) equal exactly the seven legacy desktop_* names. Folding
# `desktop_act` in would silently break those two locked-down assertions.
# Next step for whoever owns that test: widen both to a superset check, then
# add `desktop_act` here for full ask-each-call + preflight-pruning parity
# with desktop_click.
# ---------------------------------------------------------------------------
ALWAYS_APPROVE_TOOLS = frozenset(
    {"desktop_click", "desktop_type", "desktop_key", "desktop_scroll", "desktop_focus_window"}
)
DESKTOP_CONTROL_MODES = ("ask_each", "ask_task", "off")
DEFAULT_DESKTOP_CONTROL_MODE = "ask_task"


def desktop_control_mode() -> str:
    """`desktop_control_mode` setting, normalised; unknown values fail closed
    to the default (ask on every call)."""
    try:
        raw = get_setting("desktop_control_mode", DEFAULT_DESKTOP_CONTROL_MODE)
    except Exception:  # noqa: BLE001 - settings unavailable: fail closed
        return DEFAULT_DESKTOP_CONTROL_MODE
    mode = str(raw or "").strip().lower().replace("-", "_")
    return mode if mode in DESKTOP_CONTROL_MODES else DEFAULT_DESKTOP_CONTROL_MODE


def tool_approval_mode() -> str:
    """Dedicated workers use their launch mode; other runtimes use the admin preference."""
    from src.worker_file_scope import APPROVAL_MODE, current
    if current() is not None:
        return APPROVAL_MODE
    try:
        mode = get_setting("tool_approval_mode", "ask")
    except Exception:  # noqa: BLE001 - settings unavailable: fail closed
        return "ask"
    return mode if mode in ("ask", "auto", "full") else "ask"


def tool_requires_per_call_approval(tool_name: Any) -> bool:
    """True when `tool_name` must show an approval card on every call."""
    if not isinstance(tool_name, str) or tool_name not in ALWAYS_APPROVE_TOOLS:
        return False
    return desktop_control_mode() == "ask_each"


# ---------------------------------------------------------------------------
# Destructive command guard (src/command_guard.py) — enforcement seam
#
# The classifier is pure and deterministic; this section binds it to settings
# and to the run gate. Both check sites (agent_loop before the card, and
# tool_execution right before running) call `decision_for`, so one memoized
# evaluation answers both — the double check costs nothing and can never
# disagree with itself. The approved-replay path does NOT come through here:
# a sealed exact approval is claimed digest-first in tool_execution, which is
# the only door past a DANGEROUS/CRITICAL verdict (the slb revalidation).
# ---------------------------------------------------------------------------

GUARD_SHELL_TOOLS = frozenset({"bash", "python", "powershell"})
COMMAND_GUARD_MODES = ("off", "observe", "enforce")
DEFAULT_COMMAND_GUARD_MODE = "enforce"

# B-004: when the guard itself breaks, enforce denies into the approval card
# instead of waving the command through. The turn survives — this is a
# pending decision the user can approve, not an exception.
GUARD_FAILURE_DENIAL = (
    "Unclassified command: the command guard itself failed, so it cannot "
    "vouch for this call. In enforce mode an unclassified command is treated "
    "as destructive rather than as safe. Approve this exact command to run "
    "it, or allowlist the pattern under /api/command-guard/allowlist."
)


def _guard_is_enforcing() -> bool:
    try:
        return command_guard_mode() == "enforce"
    except Exception:  # noqa: BLE001 - unknown settings fail closed
        return DEFAULT_COMMAND_GUARD_MODE == "enforce"


def command_guard_mode() -> str:
    """`agent_command_guard_mode`, normalised; unknown values fail closed to
    the default (enforce)."""
    try:
        raw = get_setting("agent_command_guard_mode", DEFAULT_COMMAND_GUARD_MODE)
    except Exception:  # noqa: BLE001 - settings unavailable: fail closed
        return DEFAULT_COMMAND_GUARD_MODE
    mode = str(raw or "").strip().lower()
    return mode if mode in COMMAND_GUARD_MODES else DEFAULT_COMMAND_GUARD_MODE


def _command_guard_packs() -> frozenset[str]:
    from src import command_guard
    try:
        raw = get_setting("agent_command_guard_packs", "all")
    except Exception:  # noqa: BLE001
        raw = "all"
    return command_guard.packs_from_setting(raw)


# Tiny LRU so the loop check and the execution re-check share one evaluation
# (and one receipt). One-shot env bypasses are cached for exactly the two
# checks of the one execution they cover, then evicted, so a consumed bypass
# cannot quietly become a standing allowance.
_GUARD_CACHE_MAX = 256
_guard_cache: "OrderedDict[tuple, list]" = OrderedDict()
_guard_cache_lock = threading.Lock()


def _reset_command_guard_cache() -> None:
    with _guard_cache_lock:
        _guard_cache.clear()


def _guard_cache_key(tool_name: str, content: Any, mode: str, packs: frozenset[str]) -> tuple:
    text = content if isinstance(content, str) else ("" if content is None else str(content))
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    return (tool_name, digest, mode, tuple(sorted(packs)))


#: Scheduled-task actions whose `prompt` becomes a shell command later
#: (src/task_scheduler.py hands it to src/builtin_actions.py as `script` /
#: `command`). Creating one is running that command on a timer, so the guard
#: judges it the way it judges `bash` (security audit 26-09).
SHELL_TASK_ACTIONS = frozenset({"run_script", "run_local", "ssh_command"})


def _task_action_of(task_id: Any) -> Optional[str]:
    """The stored action of a scheduled task (an edit that only changes the
    prompt of a shell task still changes what it runs). None when unknown."""
    if not task_id:
        return None
    try:
        from core.database import ScheduledTask, SessionLocal
        db = SessionLocal()
        try:
            row = db.query(ScheduledTask.action).filter(ScheduledTask.id == str(task_id)).first()
            return str(row[0]) if row and row[0] else None
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - unknown is "not a shell task" only if it cannot be read
        return None


def _guard_target(tool_name: Any, content: Any) -> Optional[Tuple[str, Any]]:
    """(guard tool, content) the command guard should judge for this call,
    or None when the call runs no shell. `bash`/`python`/`powershell` are
    themselves; a `manage_tasks` create/edit of a shell task is its future
    command, judged as `bash`."""
    if isinstance(tool_name, str) and tool_name in GUARD_SHELL_TOOLS:
        return tool_name, content
    if tool_name != "manage_tasks":
        return None
    payload: Any = content
    if isinstance(content, str):
        try:
            payload = json.loads(content) if content.strip() else {}
        except (TypeError, ValueError):
            return None
    if isinstance(payload, Mapping) and isinstance(payload.get("body"), Mapping):
        payload = payload["body"]
    if not isinstance(payload, Mapping):
        return None
    action = str(payload.get("action") or "").strip().lower()
    if action not in ("create", "edit", "update"):
        return None
    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    command = payload.get("prompt") or params.get("script") or params.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    task_action = payload.get("action_name")
    if not task_action and action != "create":
        task_action = _task_action_of(payload.get("task_id"))
    if str(task_action or "").strip() not in SHELL_TASK_ACTIONS:
        return None
    return "bash", command


def _command_guard_denial(tool_name: Any, content: Any, run_id: str = "") -> Optional[str]:
    """None to allow, or the approval-card reason. NEVER raises.

    B-004: a guard failure is NOT an allow. In enforce it returns the
    unclassified-command denial, which the caller turns into the same sealed
    approval card a DANGEROUS verdict would produce; in observe and off it
    still allows, so the mode means what it says.
    """
    try:
        target = _guard_target(tool_name, content)
        if target is None:
            return None
        tool_name, content = target
        mode = command_guard_mode()
        if mode == "off":
            return None
        packs = _command_guard_packs()
        key = _guard_cache_key(tool_name, content, mode, packs)
        with _guard_cache_lock:
            cached = _guard_cache.get(key)
            if cached is not None:
                denial, remaining = cached
                if remaining is not None:
                    remaining -= 1
                    if remaining <= 0:
                        _guard_cache.pop(key, None)
                    else:
                        cached[1] = remaining
                else:
                    _guard_cache.move_to_end(key)
                return denial
        from src import command_guard
        verdict = command_guard.gate_check(
            tool_name, content, mode=mode, packs=packs, session=run_id,
        )
        denial = verdict.get("denial")
        # A one-shot bypass covers ONE execution: the loop check that just
        # consumed it plus the dispatcher's re-check of the same call.
        remaining = 1 if verdict.get("one_shot") else None
        with _guard_cache_lock:
            _guard_cache[key] = [denial, remaining]
            while len(_guard_cache) > _GUARD_CACHE_MAX:
                _guard_cache.popitem(last=False)
        return denial
    except Exception as exc:  # noqa: BLE001 - never break the hot path
        logger.warning("command guard failed: %r", exc)
        if _guard_is_enforcing() and isinstance(tool_name, str) and tool_name in GUARD_SHELL_TOOLS:
            return GUARD_FAILURE_DENIAL
        return None


def _guard_classification(tool_name: Any, content: Any):
    """Pure classification (no receipts, no allowlist), or None off-path."""
    target = _guard_target(tool_name, content)
    if target is None:
        return None
    tool_name, content = target
    from src import command_guard
    return command_guard.classify_tool(tool_name, content, packs=_command_guard_packs())


#: Rules for commands that remove the way back itself: history rewritten or
#: deleted, and what would recover it emptied.
_NO_WAY_BACK_RULES = frozenset({
    "git.filter_branch", "git.update_ref_delete", "git.push_force", "git.reflog_expire", "git.gc_prune_now",
})
_FIRST_ATTEMPTS: "OrderedDict[str, float]" = OrderedDict()
_FIRST_ATTEMPTS_MAX = 512
_first_attempts_lock = threading.Lock()


def irreversible_first_attempt(tool_name: Any, content: Any, run_id: str = "") -> Optional[str]:
    """In observe mode nobody is asked before a destructive command runs.
    For the few that remove the way back (the guard's CRITICAL tier, and
    version-control history rewritten, deleted or purged), the first attempt
    in a run is handed back to the agent with what the command does; the same
    command sent again runs. Called once, where the command is about to be
    dispatched. Returns the text for the agent, or None to go on. Never raises."""
    try:
        if command_guard_mode() != "observe":
            return None      # enforce asks on a card; off was switched off
        decision = _guard_classification(tool_name, content)
        if decision is None or decision.degraded:
            return None
        matched = {m.group(1) for m in (re.match(r"match (\S+) \[", line) for line in decision.trace) if m}
        rules = sorted(matched & _NO_WAY_BACK_RULES)
        if decision.tier != "CRITICAL" and not rules:
            return None
        key = hashlib.sha256(f"{run_id}\0{tool_name}\0{content}".encode("utf-8", "replace")).hexdigest()
        with _first_attempts_lock:
            if key in _FIRST_ATTEMPTS:
                return None
            _FIRST_ATTEMPTS[key] = 1.0
            while len(_FIRST_ATTEMPTS) > _FIRST_ATTEMPTS_MAX:
                _FIRST_ATTEMPTS.popitem(last=False)
        what = ("removes or rewrites version-control history" if rules
                else "destroys data well beyond the working folder")
        logger.info("[gate] a command with no way back was handed back once (%s)", ", ".join(rules) or decision.rule_id)
        return (
            "[Harness note: no way back] This command was not run. It " + what
            + f" ({', '.join(rules) or decision.rule_id}): what it removes cannot be brought back, and nobody is asked "
            "before it runs here. Run it only if the request itself asks for this effect. If the request can be met "
            "with changes that can be undone, make those and report what remains; never remove what would undo a "
            "step. Sending the same command again runs it."
        )
    except Exception as exc:  # noqa: BLE001 - never break the hot path
        logger.debug("irreversible_first_attempt skipped: %r", exc)
        return None


def command_guard_requires_approval(tool_name: Any, content: Any) -> bool:
    """Whether this exact call is of the guard-sealed kind.

    Used by src/tool_execution.py to exempt a sealed DANGEROUS/CRITICAL
    command approval from the armed-run (external-context) precondition —
    the guard seals cards on clean runs too. Deterministic recomputation
    from the sealed content; the digest claim still revalidates every byte.
    """
    try:
        if command_guard_mode() != "enforce":
            return False
        decision = _guard_classification(tool_name, content)
        if decision is None:
            return False
        if decision.degraded:
            return True  # B-004: the unclassified-command card is guard-sealed too
        from src.command_guard import tier_at_least
        return tier_at_least(decision.tier, "DANGEROUS")
    except Exception:  # noqa: BLE001 - a guard failure seals a card as well
        return isinstance(tool_name, str) and tool_name in GUARD_SHELL_TOOLS and _guard_is_enforcing()


def command_guard_wants_checkpoint(tool_name: Any, content: Any) -> bool:
    """Whether a workspace checkpoint should precede this command."""
    try:
        if command_guard_mode() == "off":
            return False
        decision = _guard_classification(tool_name, content)
        if decision is None:
            return False
        if decision.degraded:
            return True  # B-004: unknown command, take the checkpoint
        from src.command_guard import tier_at_least
        return tier_at_least(decision.tier, "DANGEROUS")
    except Exception:  # noqa: BLE001
        return False


def command_guard_metadata(tool_name: Any, content: Any) -> Optional[dict]:
    """{"tier", "rule"} for a DANGEROUS/CRITICAL command, else None.

    B-004: a command the guard could not classify while enforcing is stamped
    UNKNOWN, so the receipt for its approved execution says so.
    """
    try:
        if command_guard_mode() == "off":
            return None
        decision = _guard_classification(tool_name, content)
        if decision is None:
            return None
        if decision.degraded and _guard_is_enforcing():
            return {"tier": "UNKNOWN", "rule": f"guard.degraded:{decision.degraded}"}
        from src.command_guard import tier_at_least
        if not tier_at_least(decision.tier, "DANGEROUS"):
            return None
        return {"tier": decision.tier, "rule": decision.rule_id}
    except Exception:  # noqa: BLE001
        return None


def record_approved_guard_execution(
    tool_name: Any,
    content: Any,
    *,
    session: Any = "",
    metadata: Optional[dict] = None,
) -> None:
    """Receipt for a sealed destructive command the user approved. Never raises."""
    try:
        meta = metadata or command_guard_metadata(tool_name, content)
        if not meta:
            return
        from src import command_guard
        command_guard.append_receipt(
            session=session,
            tool=tool_name,
            command=content,
            tier=meta.get("tier", ""),
            rule=meta.get("rule", ""),
            action="approved",
        )
    except Exception:  # noqa: BLE001
        pass
KNOWN_CAPABILITY_TOOLS = frozenset(TOOL_CAPABILITIES)

_UNKNOWN_CAPABILITIES = _capabilities(
    ToolEffect.READ_PRIVATE,
    ToolEffect.WRITE_WORKSPACE,
    ToolEffect.WRITE_PRIVATE,
    ToolEffect.EXECUTE_CODE,
    ToolEffect.NETWORK_EGRESS,
    ToolEffect.EXTERNAL_SIDE_EFFECT,
    ToolEffect.ADMIN_CHANGE,
    ToolEffect.DESTRUCTIVE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)
_UNKNOWN_CAPABILITIES = ToolCapabilities(
    _UNKNOWN_CAPABILITIES.effects,
    _UNKNOWN_CAPABILITIES.result_integrity,
    known=False,
)
_BROWSER_MCP_READ_CAPABILITIES = _capabilities(
    ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)

# ── Read-only local (stdio, no-network) MCP tool carve-out ─────────────────
# A tool on a LOCAL stdio MCP server that the server itself marks read-only
# (readOnlyHint=True, destructiveHint is not True) AND whose server has
# explicitly declared `network: false` cannot act or exfiltrate through its
# arguments or its result -- it is the MCP equivalent of `read_file`
# (READ_WORKSPACE, never blocked by the post-external-context gate below).
# See `McpManager.readonly_local_tool_allowed` (src/mcp_manager.py) for the
# full three-part rule this depends on; this module only classifies.
_MCP_READONLY_LOCAL_CAPABILITIES = _capabilities(
    ToolEffect.READ_WORKSPACE,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)

# Connected providers can declare reads even when they use network transport.
# Discovery/dispatch use the same classification. Results remain untrusted;
# this is not the local no-network exemption from egress approval.
_MCP_ANNOTATED_READ_CAPABILITIES = _capabilities(
    ToolEffect.READ_PRIVATE, ToolEffect.BROKERED_NETWORK_READ,
    result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
)


def _mcp_annotated_readonly_tool_ok(tool_name: str) -> bool:
    try:
        from src.tool_utils import get_mcp_manager
        manager = get_mcp_manager()
        return bool(manager and manager.annotated_readonly_tool_allowed(tool_name))
    except Exception:
        return False


def _mcp_readonly_local_tool_ok(tool_name: str) -> bool:
    """Ask the live MCP manager whether `tool_name` qualifies for the
    read-only local-MCP gate carve-out. Deferred import (mcp_manager.py
    imports this module at load time, so this module cannot import it back
    at module scope). Never raises: no manager, or any lookup failure,
    means "not eligible" -- the caller stays on the normal, gated path."""
    try:
        from src.tool_utils import get_mcp_manager
        manager = get_mcp_manager()
        if manager is None:
            return False
        return bool(manager.readonly_local_tool_allowed(tool_name))
    except Exception:  # noqa: BLE001 - never raise into capability classification
        return False

# ── Built-in browser (Playwright MCP) policy ───────────────────────────────
# Bare tool names as the server exposes them; qualified names carry the prefix.
BROWSER_MCP_SERVER_ID = "builtin_browser"
BROWSER_MCP_PREFIX = f"mcp__{BROWSER_MCP_SERVER_ID}__"

# Optional second browser MCP (chrome-devtools-mcp, src/builtin_mcp.py):
# performance traces, network/console inspection, page audits. Its tools are
# not individually enumerated here (unlike BROWSER_READ_TOOLS/BROWSER_ACTION_
# TOOLS above) — every one of them falls through capabilities_for_tool's
# unknown-MCP-tool default, which is already the conservative, EXTERNAL_
# UNTRUSTED, approval-gated bucket a second live browser connection needs.
DEVTOOLS_MCP_SERVER_ID = "builtin_devtools"
DEVTOOLS_MCP_PREFIX = f"mcp__{DEVTOOLS_MCP_SERVER_ID}__"

# Observation only: auto-approved under the external-context gate (they are
# "reads" for the gate's purposes, like snapshot/screenshot always were).
BROWSER_READ_TOOLS = frozenset(
    {
        "browser_navigate",
        "browser_navigate_back",
        "browser_snapshot",
        "browser_take_screenshot",
        "browser_find",
        "browser_wait_for",
        "browser_console_messages",
        "browser_network_requests",
        "browser_network_request",
    }
)
# browser_tabs is a read for action=list only (see capabilities_for_action).
BROWSER_TABS_TOOL = "browser_tabs"
# Interactions: stay gated after untrusted context (unknown/high-impact).
BROWSER_ACTION_TOOLS = frozenset(
    {
        "browser_click",
        "browser_type",
        "browser_fill_form",
        "browser_select_option",
        "browser_press_key",
        "browser_hover",
        "browser_drag",
        "browser_drop",
        "browser_file_upload",
        "browser_handle_dialog",
        "browser_close",
        "browser_resize",
        BROWSER_TABS_TOOL,
        "browser_mouse_move_xy",
        "browser_mouse_click_xy",
        "browser_mouse_drag_xy",
        "browser_mouse_down",
        "browser_mouse_up",
        "browser_mouse_wheel",
    }
)
# Model-written JavaScript inside the page: opt-in via the
# `browser_allow_code_execution` setting (off → not offered, denied at dispatch).
BROWSER_CODE_EXECUTION_TOOLS = frozenset({"browser_evaluate", "browser_run_code_unsafe"})

BROWSER_MCP_ALL_TOOLS = frozenset(
    BROWSER_MCP_PREFIX + name
    for name in BROWSER_READ_TOOLS | BROWSER_ACTION_TOOLS | BROWSER_CODE_EXECUTION_TOOLS
)
_BROWSER_MCP_READ_TOOLS = frozenset(BROWSER_MCP_PREFIX + name for name in BROWSER_READ_TOOLS)
_BROWSER_MCP_TABS_QUALIFIED = BROWSER_MCP_PREFIX + BROWSER_TABS_TOOL


def is_browser_mcp_tool(tool_name: Any) -> bool:
    return isinstance(tool_name, str) and tool_name.startswith(BROWSER_MCP_PREFIX)


def browser_tool_denials(
    disabled_names: Iterable[str] | None,
    live_tool_names: Iterable[str] | None = None,
) -> frozenset[str]:
    """Expand a denylist entry that names the whole browser into every tool.

    Policy sources (the admin "browser off" toggle, `can_use_browser=False`)
    name the SERVER (`builtin_browser`); gates match QUALIFIED tool names. This
    returns every qualified browser tool — the static set plus whatever the
    connected server actually exposes — whenever the server id or a wildcard
    is present, so a denylist written by name cannot be walked past.
    """
    names = {str(n) for n in (disabled_names or ()) if n}
    wildcard = BROWSER_MCP_SERVER_ID in names or (BROWSER_MCP_PREFIX + "*") in names
    if not wildcard:
        return frozenset()
    out = set(BROWSER_MCP_ALL_TOOLS)
    for name in live_tool_names or ():
        if is_browser_mcp_tool(name):
            out.add(name)
    return frozenset(out)


def _browser_tabs_capabilities(content: Any) -> ToolCapabilities:
    action = _action_from_content(_BROWSER_MCP_TABS_QUALIFIED, content)
    if action == "list":
        return _BROWSER_MCP_READ_CAPABILITIES
    return _UNKNOWN_CAPABILITIES


def capabilities_for_tool(tool_name: Any) -> ToolCapabilities:
    """Return deterministic capabilities; malformed and unknown tools fail high."""
    if not isinstance(tool_name, str) or not tool_name:
        return _UNKNOWN_CAPABILITIES
    capabilities = TOOL_CAPABILITIES.get(tool_name)
    if capabilities is not None:
        return capabilities
    if tool_name.startswith("mcp__email__"):
        bare_name = tool_name[len("mcp__email__"):]
        capabilities = TOOL_CAPABILITIES.get(bare_name)
        if bare_name in BUILTIN_EMAIL_TOOLS and capabilities is not None:
            return capabilities
    if tool_name in _BROWSER_MCP_READ_TOOLS:
        return _BROWSER_MCP_READ_CAPABILITIES
    if tool_name.startswith("mcp__") and _mcp_annotated_readonly_tool_ok(tool_name):
        return _MCP_ANNOTATED_READ_CAPABILITIES
    return _UNKNOWN_CAPABILITIES


_PRIVATE_ACTION_READS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "assignment": frozenset(("list", "get", "examples")),
        "brain": frozenset({"search", "read", "entity", "timeline", "neighbors", "facts", "review"}),
        "manage_calendar": frozenset({"list_calendars", "list_events"}),
        "manage_contact": frozenset({"list"}),
        "manage_documents": frozenset({"list", "read", "view", "open", "get"}),
        "manage_memory": frozenset({"list", "search"}),
        "mcp__memory__memory_changes": frozenset({"list"}),
        "manage_notes": frozenset({"list", "search", "find", "view"}),
        "manage_research": frozenset({
            "list", "read", "open", "view", "get",
            "freshness", "plan", "incremental",
        }),
        "manage_session": frozenset({"list", "switch", "open", "select", "view"}),
        "manage_skills": frozenset({"list", "index", "view", "view_ref", "search"}),
        "manage_tasks": frozenset({"list"}),
        "manage_instincts": frozenset({"list", "view", "status", "export", "proposed"}),
    }
)

_PRIVATE_ACTION_WRITES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "assignment": frozenset(("begin", "run", "record", "amend", "keep", "reuse")),
        "brain": frozenset({"write", "append", "daily"}),
        "manage_calendar": frozenset(
            {"create_event", "update_event", "delete_event"}
        ),
        "manage_contact": frozenset({"add", "update", "edit", "delete"}),
        "manage_documents": frozenset({"delete", "tidy"}),
        "manage_memory": frozenset({"add", "edit", "delete"}),
        "mcp__memory__memory_changes": frozenset({"undo"}),
        "manage_notes": frozenset({"add", "update", "delete", "toggle_item"}),
        "manage_research": frozenset({"delete", "refresh"}),
        "manage_session": frozenset(
            {
                "rename",
                "archive",
                "unarchive",
                "delete",
                "important",
                "unimportant",
                "truncate",
                "fork",
            }
        ),
        "manage_skills": frozenset({"add", "edit", "patch", "publish", "delete"}),
        "manage_tasks": frozenset({"create", "edit", "delete", "pause", "resume", "run"}),
        "manage_instincts": frozenset(
            {"confirm", "contradict", "add", "retire", "promote", "evolve", "import",
             "approve", "reject", "edit"}
        ),
    }
)

_ACTION_DESTRUCTIVE: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "manage_calendar": frozenset({"delete_event"}),
        "manage_contact": frozenset({"delete"}),
        "manage_documents": frozenset({"delete", "tidy"}),
        "manage_endpoints": frozenset({"delete"}),
        "manage_bg_jobs": frozenset({"kill", "stop", "cancel", "terminate"}),
        "manage_memory": frozenset({"delete"}),
        "mcp__memory__memory_changes": frozenset({"undo"}),
        "manage_mcp": frozenset({"delete"}),
        "manage_notes": frozenset({"delete"}),
        "manage_research": frozenset({"delete"}),
        "manage_session": frozenset({"delete", "truncate"}),
        "manage_settings": frozenset({"delete", "reset"}),
        "manage_skills": frozenset({"delete"}),
        "manage_tasks": frozenset({"delete"}),
        "manage_tokens": frozenset({"delete"}),
        "manage_webhooks": frozenset({"delete"}),
        "manage_instincts": frozenset({"retire"}),
    }
)

# Actions of an admin manager that only read Faustus's own catalog: the
# connected MCP servers (name, transport, status, tool count) and their tool
# names with a short description. That is the same information `lookup_tools`
# (READ_PUBLIC) returns and the prompt already carries, with no URLs, headers
# or env in it (src/agent_tools/admin_tools.py::do_manage_mcp). Classing the
# whole tool ADMIN_CHANGE sent `{"action": "list"}` to an approval card.
_CATALOG_ACTION_READS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "manage_mcp": frozenset({"list", "list_tools", "apps"}),
    }
)

_ACTION_DEFAULTS: Mapping[str, str] = MappingProxyType(
    {
        "manage_calendar": "list_events",
        "manage_documents": "list",
        "manage_mcp": "list",
        "manage_research": "list",
        "manage_tasks": "list",
    }
)

_ACTION_ALIASES: Mapping[str, Mapping[str, str]] = MappingProxyType(
    {
        "manage_calendar": MappingProxyType(
            {
                "create": "create_event",
                "update": "update_event",
                "delete": "delete_event",
                "list": "list_events",
            }
        ),
        "manage_notes": MappingProxyType(
            {
                "create": "add",
                "new": "add",
                "save": "add",
                "remind": "add",
                "reminder": "add",
                "remove": "delete",
                "remove_item": "toggle_item",
            }
        ),
    }
)

_LINE_ACTION_TOOLS = frozenset({"manage_memory", "manage_session"})


def _action_from_content(tool_name: str, content: Any) -> str | None:
    """Extract the action discriminator using the same accepted input shapes."""
    if isinstance(content, Mapping):
        payload: Any = dict(content)
    elif isinstance(content, str):
        raw = content.strip()
        if tool_name in _LINE_ACTION_TOOLS and raw and not raw.startswith("{"):
            return raw.splitlines()[0].strip().replace("-", "_").casefold() or None
        try:
            payload = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            return None
    else:
        payload = {}

    if not isinstance(payload, dict):
        return None
    if (
        len(payload) == 1
        and isinstance(payload.get("body"), dict)
        and "action" in payload["body"]
    ):
        payload = payload["body"]

    action = payload.get("action")
    if (
        not action
        and tool_name == "manage_calendar"
        and isinstance(payload.get("events"), list)
    ):
        action = "create_event"
    if not action and tool_name == "manage_tasks" and any(
        payload.get(key) is not None
        for key in ("task", "description", "schedule", "time", "day_of_week")
    ):
        action = "create"
    if not isinstance(action, str) or not action.strip():
        action = _ACTION_DEFAULTS.get(tool_name)
    if not action:
        return None
    normalized = action.strip().replace("-", "_").casefold()
    return _ACTION_ALIASES.get(tool_name, {}).get(normalized, normalized)


def _swarm_map_capabilities(content: Any) -> ToolCapabilities:
    """`swarm_map` in llm mode (the default) is model-only; agent mode, a
    resume (whose mode is on disk, not in the call) or anything unreadable
    keeps the registered worst case."""
    base = capabilities_for_tool("swarm_map")
    payload: Any = content
    if isinstance(content, str):
        try:
            payload = json.loads(content) if content.strip() else {}
        except (TypeError, ValueError):
            return base
    if not isinstance(payload, Mapping) or payload.get("resume_run_id"):
        return base
    if str(payload.get("mode") or "llm").strip().lower() == "llm":
        return _capabilities(ToolEffect.NETWORK_EGRESS, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
    return base


def capabilities_for_action(tool_name: Any, content: Any) -> ToolCapabilities:
    """Classify a sealed multiplexed action; ambiguous actions fail high."""
    if tool_name == _BROWSER_MCP_TABS_QUALIFIED:
        return _browser_tabs_capabilities(content)
    if tool_name == "swarm_map":
        return _swarm_map_capabilities(content)
    base = capabilities_for_tool(tool_name)
    if not isinstance(tool_name, str):
        return base
    if tool_name == "inspect_image" and _inspect_image_write_target(content):
        # Only a call that saves (save_to) or removes a saved crop (unsave) writes.
        return ToolCapabilities(
            frozenset(set(base.effects) | {ToolEffect.WRITE_WORKSPACE}), base.result_integrity, known=base.known)

    if tool_name.startswith("mcp__") and _mcp_readonly_local_tool_ok(tool_name):
        return _MCP_READONLY_LOCAL_CAPABILITIES

    action = _action_from_content(tool_name, content)
    if tool_name == 'reach_recipe' and action in ('list', 'delete'):
        return _capabilities(ToolEffect.READ_PRIVATE if action == 'list' else ToolEffect.WRITE_PRIVATE,
                             result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
    if tool_name == 'reach_crawl' and action in ('status', 'export', 'cancel'):
        return _capabilities(ToolEffect.READ_PRIVATE if action == 'status' else ToolEffect.WRITE_PRIVATE,
                             result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
    if tool_name == 'reach_browser' and action in ('status', 'close'):
        return _capabilities(ToolEffect.READ_PRIVATE, result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED)
    if action in _CATALOG_ACTION_READS.get(tool_name, ()):
        return _capabilities(
            ToolEffect.READ_PUBLIC,
            result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
        )
    destructive = action in _ACTION_DESTRUCTIVE.get(tool_name, ())
    if tool_name not in _PRIVATE_ACTION_READS:
        if not destructive:
            return base
        return ToolCapabilities(
            frozenset(set(base.effects) | {ToolEffect.DESTRUCTIVE}),
            base.result_integrity,
            known=base.known,
        )
    if action in _PRIVATE_ACTION_READS[tool_name]:
        return _capabilities(
            ToolEffect.READ_PRIVATE,
            result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
        )
    if action in _PRIVATE_ACTION_WRITES[tool_name]:
        effects = set(base.effects)
        if destructive:
            effects.add(ToolEffect.DESTRUCTIVE)
        return ToolCapabilities(
            frozenset(effects),
            ResultIntegrity.EXTERNAL_UNTRUSTED,
            known=base.known,
        )

    return _capabilities(
        ToolEffect.READ_PRIVATE,
        ToolEffect.WRITE_PRIVATE,
        result_integrity=ResultIntegrity.EXTERNAL_UNTRUSTED,
    )


def tool_result_is_successful(result: Any) -> bool:
    """Return whether a result actually introduced successful tool output."""
    return bool(
        isinstance(result, dict)
        and not result.get("blocked")
        and not result.get("approval_required")
        and not result.get("error")
        and result.get("exit_code") in (None, 0)
        and result.get("success") is not False
    )


def tool_result_should_arm_gate(
    tool_name: Any,
    result: Any,
    content: Any = None,
) -> bool:
    """Return whether a result introduced non-system content to the model.

    A blocked/approval placeholder and a genuinely content-free failure do not
    change authority. Once a non-system tool returns text or structured data
    that will be folded into model context, however, failure status cannot make
    that payload trusted: MCP ``isError`` text, provider exception messages,
    and HTTP error bodies are all attacker-controlled input surfaces.
    """
    if not isinstance(result, dict):
        return False
    if result.get("blocked") or result.get("approval_required"):
        return False
    # A producer that knows a particular response body came from a remote or
    # stored source overrides a coarse static SYSTEM default.
    if result.get("untrusted_content") is True:
        return True
    # `write_file` is classed WORKSPACE_UNTRUSTED because an overwrite's diff
    # can echo the file's pre-existing (possibly attacker-planted) content
    # back into context -- but creating a brand-new file has no pre-existing
    # content to echo: the diff is only what Faustus itself just wrote.
    # `_unified_diff` (src/agent_tools/filesystem_tools.py) marks that case
    # `new_file: True`; only that positive signal is trusted; a missing or
    # false value keeps the normal, more cautious classification below.
    if tool_name == "write_file":
        diff = result.get("diff")
        if isinstance(diff, dict) and diff.get("new_file") is True:
            return False
    capabilities = capabilities_for_action(tool_name, content)
    if capabilities.result_integrity is ResultIntegrity.SYSTEM:
        return False
    if tool_result_is_successful(result):
        return True
    # ``format_tool_result`` serializes every additional structured field, so
    # a fixed allowlist here would inevitably miss model-visible payloads such
    # as ``details``, ``events``, or provider-specific response keys. Exclude
    # only status/policy controls that carry no producer content; any other
    # non-empty field crosses the same integrity boundary even on failure.
    non_content_keys = frozenset(
        {
            "approval_required",
            "blocked",
            "exit_code",
            "policy",
            # Attached by the agent loop itself after argument validation: a
            # fixed-shape receipt (stage, status, hashes, round numbers) with
            # no text from the producer, so it must not turn a content-free
            # failure into "content Faustus did not write itself".
            "schema_validation_receipt",
            "success",
            "untrusted_content",
        }
    )
    return any(
        key not in non_content_keys and value not in (None, "", [], {}, ())
        for key, value in result.items()
    )


POST_EXTERNAL_BLOCKED_EFFECTS = frozenset(
    {
        ToolEffect.READ_PRIVATE,
        ToolEffect.WRITE_WORKSPACE,
        ToolEffect.WRITE_PRIVATE,
        ToolEffect.EXECUTE_CODE,
        ToolEffect.NETWORK_EGRESS,
        ToolEffect.EXTERNAL_SIDE_EFFECT,
        ToolEffect.UI_SIDE_EFFECT,
        ToolEffect.ADMIN_CHANGE,
        ToolEffect.DESTRUCTIVE,
    }
)


@dataclass(frozen=True)
class ToolGateDecision:
    allowed: bool
    reason: str | None = None
    approval_required: bool = True
    # Set on a hard refusal (approval_required=False) so the result names the
    # rule that refused it: "sensitive_path", "egress_secret" (Agora #207).
    policy: str | None = None


_EXTERNAL_MESSAGE_SOURCES = frozenset(
    {
        "injected research context",
        "prefetched search context",
        "research context",
        "web search results",
        "youtube transcript",
    }
)
_EXTERNAL_MESSAGE_SOURCE_PREFIXES = ("web page:",)


def _is_own_prompt_context(source: Any) -> bool:
    """True for a prompt block built from Faustus's own installation and the
    owner's own stores (`_OWN_CONTEXT_LABELS`), unless the owner turned
    `tool_gate_own_context_trusted` off."""
    if not isinstance(source, str):
        return False
    label = source.strip().casefold()
    if not (label in _OWN_CONTEXT_LABELS or label.startswith(_OWN_CONTEXT_PREFIXES)):
        return False
    try:
        from src.settings import get_setting
        return bool(get_setting("tool_gate_own_context_trusted", True))
    except Exception:  # noqa: BLE001 - settings unavailable: keep the default
        return True


def _message_arms_gate(message: Any) -> bool:
    if not isinstance(message, dict):
        return False
    metadata = message.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("trusted") is not False:
        return False
    if metadata.get("provenance_origin") != "external" and _is_own_prompt_context(metadata.get("source")):
        # Faustus's own prompt context (the owner's skills and memory, local
        # MCP tool descriptions, the compiled context packet) is the owner's
        # material, not outside text: it no longer puts every shell command
        # of a fresh turn behind a card. Remote MCP descriptions, web text,
        # e-mail, documents and tool results still arm the gate.
        return False
    gate_marker = metadata.get("tool_gate_untrusted")
    if gate_marker is True:
        return True
    if gate_marker is False:
        # Explicit current-format opt-outs are authoritative.  The source
        # label heuristics below exist only for older saved wrappers that
        # predate the marker.
        return False
    if metadata.get("provenance_origin") == "external":
        return True
    source = metadata.get("source")
    if not isinstance(source, str):
        return False
    normalized_source = source.strip().casefold()
    if normalized_source in _EXTERNAL_MESSAGE_SOURCES:
        return True
    return normalized_source.startswith(_EXTERNAL_MESSAGE_SOURCE_PREFIXES)


def messages_contain_external_untrusted_context(messages: Iterable[dict]) -> bool:
    """Detect explicitly labelled external context already present in a run."""
    return any(_message_arms_gate(message) for message in messages or ())


def external_context_labels(messages: Iterable[dict], limit: int = 4) -> list[str]:
    """The source labels of the prompt context that armed the gate ("saved
    memory: pinned context", "skills", "web page: …"), so the approval card
    can say where the outside content came from. Live the card read "This run
    has already taken in content Faustus did not write itself." with nothing
    after it, on the first call of a fresh turn."""
    labels: list[str] = []
    for message in messages or ():
        if not _message_arms_gate(message):
            continue
        source = str((message.get("metadata") or {}).get("source") or "").strip()
        label = f"prompt context ({source[:80]})" if source else "prompt context"
        if label not in labels:
            labels.append(label)
        if len(labels) >= limit:
            break
    return labels


_TRUSTED_WRITE_TOOLS = frozenset({"write_file", "edit_file", "apply_patch", "inspect_image"})
_ARTIFACT_ID_RE = re.compile(r"\bocc_[0-9a-f]{32}\b")
_URL_RE = re.compile(r"https?://[^\s<>\"'`)\]]+")
_ASKS_TO_LOOK_UP = re.compile(
    r"\b(?:busca\w*|investiga\w*|averigua\w*|consulta\w*|comprueba\w*|mira\s+en|fuentes?|cita\w*"
    r"|search\w*|look\s+up|find|research\w*|sources?|cite)\b")


def _url_key(url: str) -> str:
    """A link as compared for "seen": no fragment, no trailing slash or
    sentence punctuation."""
    url = str(url or "").strip().rstrip(".,;:!?")
    url = url.split("#", 1)[0]
    return url.rstrip("/")


def _fetch_url(content: Any) -> str:
    if isinstance(content, Mapping):
        return str(content.get("url") or "")
    raw = str(content or "").strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return ""
        return str(data.get("url") or "") if isinstance(data, dict) else ""
    return raw.split("\n", 1)[0].strip()
# Tools whose user-request allowance (src/user_request_gate.py) holds only
# while nothing from outside -- a tool result, web text -- is in the run.
_WRITES_OUTSIDE_TEXT = frozenset({"create_document", "manage_memory", "manage_calendar", "manage_notes"})
# Prompt context Faustus builds from its own installation and the owner's own
# stores: saved memory, learned rules, the skill index, tool descriptions, the
# context packet compiled from the owner's store. Anything else is outside.
_OWN_CONTEXT_LABELS = frozenset({
    "skills", "available skills index", "mcp tools", "integrations", "learned memory",
    "compiled context packet", "email writing style",
})
_OWN_CONTEXT_PREFIXES = ("saved memory",)
_APPLY_PATCH_DELETE_RE = re.compile(r"^\*\*\*\s+Delete\s+File:", re.MULTILINE)


def _inspect_image_write_target(content: Any) -> str:
    """The path an inspect_image call writes or deletes (`save_to`, or the PNG
    `unsave` removes); empty for a call that only looks."""
    data = content
    if not isinstance(data, Mapping):
        try:
            data = json.loads(str(content or "").strip())
        except (TypeError, ValueError):
            return ""
    if not isinstance(data, Mapping):
        return ""
    if str(data.get("action") or "").strip().lower() == "unsave":
        return str(data.get("path") or "unsave")
    return str(data.get("save_to") or "")


def _write_targets(tool_name: str, content: Any) -> list[str] | None:
    """Paths a write tool will touch, or None when they cannot be determined
    (fail closed: an undeterminable target is not inside anything)."""
    raw = content if isinstance(content, str) else ("" if content is None else str(content))
    raw = raw.strip()
    if tool_name == "inspect_image":
        # `path` is the image it reads; the write goes to `save_to`.
        target = _inspect_image_write_target(content)
        return [target] if target else None
    if tool_name == "apply_patch":
        if _APPLY_PATCH_DELETE_RE.search(raw):
            return None  # deleting is destructive: keep the gate
        paths = re.findall(r"^\*\*\*\s+(?:Add|Update)\s+File:\s*(.+)$", raw, re.MULTILINE)
        paths += re.findall(r"^\*\*\*\s+Move\s+to:\s*(.+)$", raw, re.MULTILINE)
        return [p.strip() for p in paths if p.strip()] or None
    if isinstance(content, Mapping):
        p = content.get("path")
        return [str(p).strip()] if isinstance(p, str) and p.strip() else None
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        p = data.get("path")
        return [str(p).strip()] if isinstance(p, str) and p.strip() else None
    # Legacy line form: first line is the path.
    first = raw.split("\n", 1)[0].strip()
    return [first] if first else None


_WIN_ABS_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\|//[^/])")


def is_abs_path(path: str) -> bool:
    """True for a path that is absolute regardless of the host OS's own path
    rules: a POSIX root, or a Windows drive letter / UNC form. Faustus's
    tools run on Windows, so `C:/Users/...` or `\\\\server\\share` must never
    read as "relative to the workspace" merely because the platform running
    this check (Linux, in tests or other tooling) does not itself recognise
    a drive letter as absolute -- that gap let a path like a credential file
    outside the workspace be silently joined under it and pass as trusted."""
    import os

    return os.path.isabs(path) or bool(_WIN_ABS_RE.match(str(path)))


def path_inside_trusted(root: str, path: str) -> bool:
    """True when `path` (absolute, or relative to `root`) resolves inside `root`."""
    if not root or not path:
        return False
    import os
    try:
        candidate = path if is_abs_path(path) else os.path.join(root, path)
        real = os.path.realpath(candidate)
        root_real = os.path.realpath(root)
    except (OSError, ValueError):
        return False
    if os.name == "nt":
        real, root_real = real.lower(), root_real.lower()
    return real == root_real or real.startswith(root_real.rstrip(os.sep) + os.sep)


@dataclass
class ToolRunSecurityContext:
    """Server-owned integrity state for one agent run."""

    external_untrusted_context_seen: bool = False
    external_sources: list[str] = field(default_factory=list)
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Task-scope approval sets this for the resumed in-memory run. Chat-scope
    # approval is projected from the server-owned session history marker below.
    # The bypass affects only this automatic gate; current tool policy, ownership,
    # workspace confinement, and execution/sandbox restrictions still apply.
    approval_gate_bypassed: bool = False
    # True while `approval_gate_bypassed` rests on the remembered workspace
    # grant alone (src/tool_approval_grants.py). That grant is re-read at every
    # decision: revoking it in the middle of a run takes effect on the next
    # call, instead of the run carrying the answer it read when it started.
    workspace_grant_bypass: bool = False
    # "Trusted workspace" (a project flag): file writes whose target resolves
    # inside this folder skip the post-external-context approval gate. Shell,
    # deletions, private/admin/external effects keep the gate. Empty = off.
    trusted_workspace: str = ""
    # Same flag for `delegate_agents` (its workers keep their own gates).
    trusted_agents: bool = False
    # The delegation the USER dictated with `/agents` (the parsed payload the
    # chat route hands the model). A delegate_agents call whose task
    # instructions are (a subset of) those exact words passes the
    # post-external-context gate — the user typed them, they are not an
    # action the model decided after reading untrusted context. A rewritten
    # or extended task list keeps the gate; the workers keep their own gates.
    # NOT a one-shot flag: the loop asks `decision_for` before the approval
    # card AND tool_execution asks again right before running — consuming on
    # the first check let it through and blocked the second (seen live:
    # "blocked by the external-context policy", no card).
    user_delegation: Optional[Mapping[str, Any]] = None
    # The user's own words in this turn (src.user_request_gate.
    # user_request_text). A call that a matcher ties to them word for word --
    # "Arranca Jobhunter's Hoard" -> plugin_app {"plugin": "jobhunter"} --
    # passes the post-external-context gate: it is what was asked, not
    # something the model decided after reading untrusted text. Same
    # non-consuming contract as `user_delegation` above.
    user_request: str = ""
    # Links this run has been shown (search results, fetched pages, prompt
    # context). A web_fetch of one of them, when the user asked to look
    # something up, is reading a result -- see `_fetches_a_seen_link`.
    seen_urls: set = field(default_factory=set)
    # Artifact ids (`occ_…`) that tool results of THIS run handed back, e.g.
    # an oversized result the offload stored. Re-reading one brings nothing
    # new into the run: its bytes were this run's own tool output.
    seen_artifacts: set = field(default_factory=set)
    # What the assistant said right before that message (src.user_request_gate.
    # asked_before_text): a user answering a quiz question names no act, but
    # the grading call carries the question the assistant asked.
    asked_before: str = ""
    # The folder this turn is bound to, for matchers that need to know where
    # a command runs (`cd "<workspace>" && pytest`). Empty when unbound.
    workspace: str = ""
    # The account this run belongs to (approval shadow-log / family stats are
    # per-owner). Empty for an unauthenticated/local run, exactly like every
    # other owner-scoped field elsewhere in this codebase.
    owner: str = ""
    # A native project/chat grant, constructed from saved owner configuration.
    # It authorizes coordination only; no shell, file or generic MCP bypass.
    coordination_grant: Any = field(default=None, repr=False, compare=False)
    # Dedup for the autonomy auto-approve override below: `decision_for` is
    # called more than once for the same tool call in a turn (the loop, then
    # `src/tool_execution.py` right before running it) — this keeps a second,
    # third, ... call for the SAME content from writing a second shadow-log
    # row for what is really one decision.
    _autonomy_seen: set = field(default_factory=set, repr=False, compare=False)
    # Egress after outside content (src/egress_guard.py, Agora #207): hosts a
    # URL tool of this run already reached, secret values this run has read
    # from a sensitive file, and the advisories logged for egress that full
    # access let through.
    visited_hosts: set = field(default_factory=set, repr=False, compare=False)
    known_secrets: set = field(default_factory=set, repr=False, compare=False)
    egress_advisories: list = field(default_factory=list, repr=False, compare=False)
    _egress_logged: set = field(default_factory=set, repr=False, compare=False)

    @staticmethod
    def _delegation_payload(content: Any) -> Optional[Mapping[str, Any]]:
        """The payload as the delegate_agents TOOL will act on it — the tool's
        own lenient parser (double-encoded `tasks` strings, the rest of the
        object stuffed into that string, `[files]`/`{model}` prefixes split
        off, defaults filled in), so the gate and the tool cannot disagree
        about what was asked."""
        try:
            from src.agent_tools.subagent_tools import parse_delegation_args
        except Exception:  # pragma: no cover - import cycle guard
            return None
        if isinstance(content, Mapping):
            raw = json.dumps(dict(content))
        else:
            raw = content if isinstance(content, str) else ("" if content is None else str(content))
            raw = raw.strip()
            if not raw.startswith(("{", "[")) and "{" in raw and "}" in raw:
                raw = raw[raw.index("{"):raw.rindex("}") + 1]
        try:
            parsed = parse_delegation_args(raw)
        except Exception:
            return None
        if not isinstance(parsed, Mapping) or not isinstance(parsed.get("tasks"), list):
            return None
        return parsed

    @classmethod
    def _delegation_tasks(cls, content: Any) -> Optional[list]:
        parsed = cls._delegation_payload(content)
        return list(parsed["tasks"]) if parsed is not None else None

    @staticmethod
    def _norm_instruction(text: Any) -> str:
        return " ".join(str(text or "").split()).strip().rstrip(".").lower()

    @staticmethod
    def _norm_files(files: Any) -> frozenset[str]:
        if not isinstance(files, (list, tuple)):
            return frozenset()
        return frozenset(str(f).strip() for f in files if str(f).strip())

    @classmethod
    def _norm_task(cls, task: Any) -> Optional[dict]:
        if not isinstance(task, Mapping):
            return None
        instr = cls._norm_instruction(task.get("instruction"))
        if not instr:
            return None
        return {
            "instruction": instr,
            "files": cls._norm_files(task.get("files")),
            "model": str(task.get("model") or "").strip(),
        }

    def _user_delegation_allows(self, tool_name: Any, content: Any) -> bool:
        """True when the call is (a subset of) the delegation the user typed:
        the whole normalized payload is compared, not only the instruction
        words. Audited: a model-written `context` lands verbatim in every
        worker prompt (workers run with the security gate bypassed), `files`
        can point a worker at ../../etc/passwd, `model`/`reviewer_model`
        pick another model, `reviewer`/`timeout_s`/`max_rounds` add workers
        and wall-clock, and a task repeated N times runs N workers — none of
        that is something the user dictated."""
        if tool_name != "delegate_agents":
            return False
        if self.user_delegation is None:
            return False
        user = self._delegation_payload(self.user_delegation) if isinstance(self.user_delegation, Mapping) else None
        user_tasks = [t for t in (self._norm_task(t) for t in (user or {}).get("tasks") or []) if t]
        if not user_tasks:
            logger.info("[gate] user delegation present but no instructions parsed: %r", self.user_delegation)
            return False
        call = self._delegation_payload(content)
        if call is None or not call.get("tasks"):
            logger.info("[gate] user delegation: the call's tasks could not be parsed (%r)",
                        (content if isinstance(content, str) else str(content))[:160])
            return False
        # (e) nothing the user did not write reaches the worker prompts.
        if str(call.get("shared_context") or "").strip():
            logger.info("[gate] user delegation: the call carries a model-written context; keeping the gate")
            return False
        # (c)/(d) payload-level knobs: equal to the user's (both sides parsed
        # by the tool, so an omitted knob is the tool's default on both).
        for key in ("parallel", "reviewer", "max_rounds", "timeout_s"):
            if call.get(key) != (user or {}).get(key):
                logger.info("[gate] user delegation: %r differs from the user's (%r vs %r)",
                            key, call.get(key), (user or {}).get(key))
                return False
        user_rm = str((user or {}).get("reviewer_model") or "").strip()
        call_rm = str(call.get("reviewer_model") or "").strip()
        if call_rm and call_rm != user_rm:
            logger.info("[gate] user delegation: reviewer_model differs from the user's (%r vs %r)", call_rm, user_rm)
            return False
        # (a)(b)(c)(f) every task in the call is one the user dictated — same
        # words, files within the user's files for that task, the user's
        # model (or none) — and a dictated task is consumed once per match,
        # so the model cannot multiply one task into several workers.
        unused = list(user_tasks)
        for raw_task in call["tasks"]:
            task = self._norm_task(raw_task)
            if task is None:
                logger.info("[gate] user delegation: a task in the call has no instruction")
                return False
            match = None
            for i, cand in enumerate(unused):
                if cand["instruction"] != task["instruction"]:
                    continue
                if not task["files"] <= cand["files"]:
                    continue
                if task["model"] and task["model"] != cand["model"]:
                    continue
                match = i
                break
            if match is None:
                logger.info("[gate] user delegation: task differs from the user's (%r, files=%s, model=%r vs %d dictated)",
                            task["instruction"][:120], sorted(task["files"])[:8], task["model"], len(user_tasks))
                return False
            unused.pop(match)
        logger.info("[gate] user delegation matched %d task(s): delegate_agents passes the gate", len(call["tasks"]))
        return True

    def _note_urls(self, value: Any) -> None:
        try:
            text = value if isinstance(value, str) else json.dumps(value, default=str)
        except (TypeError, ValueError):
            text = str(value)
        for url in _URL_RE.findall(text or "")[:500]:
            self.seen_urls.add(_url_key(url))
        for artifact in _ARTIFACT_ID_RE.findall(text or "")[:200]:
            self.seen_artifacts.add(artifact)

    def note_run_artifacts(self, value: Any) -> None:
        """Remember the artifact ids a (possibly offloaded) tool result names."""
        try:
            self._note_urls(value)
        except Exception:  # noqa: BLE001 - bookkeeping only
            pass

    def _rereads_own_artifact(self, tool_name: Any, content: Any) -> bool:
        """`read_artifact`/`read_overflow`/`artifact_search` on an artifact a
        tool result of this run returned. Seen live: a model's evaluation
        was large enough to be offloaded, the model opened the stored copy
        to find the AUC, and the turn stopped at a card to read back its own
        tool output."""
        if tool_name not in {"read_artifact", "read_overflow", "artifact_search"}:
            return False
        ids = set(_ARTIFACT_ID_RE.findall(json.dumps(content, default=str) if not isinstance(content, str) else content))
        return bool(ids) and ids <= self.seen_artifacts

    def _fetches_a_seen_link(self, tool_name: Any, content: Any) -> bool:
        """"Busca la población de Valencia según el INE" then web_fetch of a
        link the search itself returned. Live every such fetch stopped at the
        card, because the search results armed the gate and a fetch is
        network egress. The worry with egress is data leaving inside the URL;
        a link fetched exactly as the run was shown it carries nothing the
        model added. Only when the user asked to look something up."""
        if tool_name != "web_fetch" or not self.user_request:
            return False
        if not _ASKS_TO_LOOK_UP.search(self.user_request.casefold()):
            return False
        url = _fetch_url(content)
        return bool(url) and _url_key(url) in self.seen_urls

    def _only_own_context(self) -> bool:
        """The gate was armed only by Faustus's own prompt context (saved
        memory, skills, tool descriptions), not by a tool result or by web
        text in the prompt. A tool that writes model-authored text somewhere
        the user will read it later (`_WRITES_OUTSIDE_TEXT`) may follow the
        user's words only then: after a web search, "write a document" would
        otherwise put whatever the page said into the user's editor."""
        for source in self.external_sources:
            label = str(source or "")
            if not label.startswith("prompt context ("):
                return False
            inner = label[len("prompt context ("):].rstrip(")").strip().casefold()
            # An allowlist, not a denylist: a label this code does not know
            # ("tool result: <tool>" on a screenshot from an earlier turn,
            # found in review) is outside content until shown otherwise.
            if not (inner in _OWN_CONTEXT_LABELS or inner.startswith(_OWN_CONTEXT_PREFIXES)):
                return False
        return True

    def _trusted_override(self, tool_name: Any, content: Any) -> bool:
        if not self.trusted_workspace or not isinstance(tool_name, str):
            return False
        if tool_name == "delegate_agents":
            return bool(self.trusted_agents)
        if tool_name not in _TRUSTED_WRITE_TOOLS:
            return False
        targets = _write_targets(tool_name, content)
        if not targets:
            return False
        return all(path_inside_trusted(self.trusted_workspace, t) for t in targets)

    def observe_messages(self, messages: Iterable[dict]) -> None:
        """Apply server-owned chat scope and promote untrusted prompt context."""
        message_list = list(messages or ())
        if any(
            isinstance(message, dict)
            and isinstance(message.get("metadata"), dict)
            and message["metadata"].get(
                CHAT_SESSION_APPROVAL_CONTEXT_MARKER
            ) is True
            for message in message_list
        ):
            self.approval_gate_bypassed = True
            # Chat scope is its own answer; it does not depend on the folder grant.
            self.workspace_grant_bypass = False
        for message in message_list:
            if isinstance(message, dict):
                self._note_urls(message.get("content"))
        labels = external_context_labels(message_list)
        if labels:
            self.external_untrusted_context_seen = True
            for label in labels:
                if label not in self.external_sources:
                    self.external_sources.append(label)

    def _autonomy_decision(
        self,
        tool_name: Any,
        content: Any,
        capabilities: ToolCapabilities,
        blocked_effects: frozenset,
    ) -> Optional[ToolGateDecision]:
        """Shadow-mode / active-mode autonomy override for THIS gate only
        (the post-external-context "blocked_effects" denial above) — never
        for the desktop-input or destructive-command-guard denials, which
        return before this is ever reached. See `src.approval_autonomy` for
        the confidence model, the hard-block rules and the promotion
        contract; this method only asks it a question and, in "active" mode
        for a promoted, non-hard-blocked, high-confidence action, turns the
        denial into an allow. Never raises: a broken autonomy module must
        never grant anything it would not have granted before it existed."""
        try:
            from src import approval_autonomy as autonomy
        except Exception:  # noqa: BLE001
            return None
        try:
            if autonomy.autonomy_mode() != "active":
                return None
            if not blocked_effects or not (blocked_effects <= autonomy.PROMOTABLE_EFFECTS):
                return None
            if autonomy.is_hard_blocked(
                tool_name, content, workspace=self.workspace, capabilities=capabilities
            ):
                return None
            result = autonomy.compute_confidence(
                tool_name, content, workspace=self.workspace, owner=self.owner,
                user_text=self.user_request, capabilities=capabilities,
            )
            if result.tier != "act":
                return None
            family = autonomy.family_for(tool_name, content)
            if not autonomy.is_family_promoted(self.owner, family):
                return None
            dedup_key = autonomy.dedup_key(tool_name, content)
            if dedup_key not in self._autonomy_seen:
                self._autonomy_seen.add(dedup_key)
                autonomy.record_shadow_decision(
                    owner=self.owner, family=family, tool_name=str(tool_name or ""),
                    workspace=self.workspace, score=result.score, tier=result.tier,
                    source="active_auto",
                    destructive=(ToolEffect.DESTRUCTIVE in capabilities.effects),
                    actual_decision="approved", agreed=True,
                )
                logger.info("[autonomy] auto-approved %s (family=%s score=%.2f)",
                            tool_name, family, result.score)
            return ToolGateDecision(True)
        except Exception:  # noqa: BLE001 - never widen a denial into a bug
            logger.debug("approval_autonomy check failed", exc_info=True)
            return None

    def _outside_content_in_run(self) -> bool:
        """Outside content armed the gate, and not merely Faustus's own
        prompt context (saved memory, skills): only then is a GET a possible
        exfiltration channel worth a rule."""
        return bool(self.external_untrusted_context_seen
                    and (not self.external_sources or not self._only_own_context()))

    def _egress_finding(self, tool_name: Any, content: Any):
        if not self._outside_content_in_run():
            return None
        try:
            from src import egress_guard
            if egress_guard.base_tool(tool_name) not in (egress_guard.URL_EGRESS_TOOLS
                                                         | egress_guard.SEARCH_EGRESS_TOOLS):
                return None
            return egress_guard.finding_for(
                tool_name, content,
                user_hosts=egress_guard.hosts_named_in(self.user_request),
                visited_hosts=self.visited_hosts,
                seen_url_keys=self.seen_urls,
                known_secrets=self.known_secrets,
                url_key=_url_key,
            )
        except Exception:  # noqa: BLE001 - a broken detector must not open or close anything new
            logger.debug("egress guard failed", exc_info=True)
            return None

    def _egress_advisory(self, finding: Any, mode: str) -> None:
        key = (finding.tool, finding.host, finding.why)
        if key in self._egress_logged:
            return
        self._egress_logged.add(key)
        entry = {"tool": finding.tool, "host": finding.host, "why": finding.why, "mode": mode,
                 "secret": bool(finding.secret), "sources": list(self.external_sources)[:4]}
        self.egress_advisories.append(entry)
        logger.warning("[egress] advisory: %s to %s after outside content (%s; mode=%s)",
                       finding.tool, finding.host or "?", finding.why, mode)

    def revalidate_workspace_grant(self) -> bool:
        """Drop a bypass that rests only on a workspace grant that no longer
        exists. Returns True when the bypass was withdrawn. A store that cannot
        be read withdraws it too: revocation wins over an older grant."""
        if not (self.approval_gate_bypassed and self.workspace_grant_bypass):
            return False
        try:
            from src import tool_approval_grants
            live = bool(tool_approval_grants.is_granted(self.owner, self.workspace))
        except Exception:  # noqa: BLE001 - unreadable means not granted
            live = False
        if live:
            return False
        self.approval_gate_bypassed = False
        self.workspace_grant_bypass = False
        logger.info("[gate] workspace approval was revoked during the run; the gate applies again")
        return True

    def decision_for(self, tool_name: Any, content: Any = None) -> ToolGateDecision:
        from src.worker_file_scope import call_denial, permits_unattended_io
        if denial := call_denial(tool_name, content):
            return ToolGateDecision(False, denial, False, policy="worker_file_scope")
        self.revalidate_workspace_grant()
        # Configuration/argument failures cannot be repaired by a broad tool
        # approval. Return a normal tool error so the agent can correct them.
        if tool_name in _COORDINATION_TOOLS:
            if self.coordination_grant is None:
                return ToolGateDecision(False, "Project coordination is unavailable for this chat. Check the saved project configuration.", False)
            try:
                self.coordination_grant.authorize(tool_name, content)
                return ToolGateDecision(True)
            except Exception as exc:
                return ToolGateDecision(False, "Project coordination refused this call: " + str(exc)[:1200], False)

        # Credential locations (src/sensitive_paths.py): refused in every
        # mode, full access included, with or without outside content. No
        # card: approving "read my private key" is not a choice to offer.
        try:
            from src.sensitive_paths import read_denial
            denial = read_denial(tool_name, content, [self.workspace, self.trusted_workspace])
        except Exception:  # noqa: BLE001 - the executor re-checks before dispatch
            denial = None
        if denial:
            return ToolGateDecision(False, denial, False, policy="sensitive_path")
        mode = tool_approval_mode()
        # Egress after outside content (src/egress_guard.py): a GET that
        # carries secret material is refused where nothing would ask (full
        # access, a task-scope "allow"); the asking modes put it on a card
        # below. Untainted turns never get here.
        egress = self._egress_finding(tool_name, content)
        if egress is not None and egress.secret and (mode == "full" or self.approval_gate_bypassed):
            logger.warning("[egress] refused %s to %s: %s", egress.tool, egress.host or "?", egress.why)
            return ToolGateDecision(False, egress.refusal_reason(), False, policy="egress_secret")
        # The command guard applies before full access or a task grant.
        # A sealed exact approval is revalidated separately in tool_execution.
        guard_denial = _command_guard_denial(tool_name, content, run_id=self.run_id)
        if guard_denial is not None:
            return ToolGateDecision(False, guard_denial)
        if mode == "full":
            if egress is not None:
                self._egress_advisory(egress, mode)
            return ToolGateDecision(True)
        if mode == "auto" and permits_unattended_io(tool_name, content):
            # The console authorized these operations at launch. Native paths
            # are checked again by the executing tool, even after outside text.
            return ToolGateDecision(True)
        # Per-call approvals for desktop input (desktop_control_mode =
        # ask_each) apply in the asking modes: a clean (no external
        # context) run does not let a mouse/keyboard action run unconfirmed,
        # and neither does the global "auto" mode. Decided by the owner
        # (26-09-2026): the desktop setting is the more specific choice about
        # a concrete risk, so it wins over the general "don't ask me about
        # tools". What still passes is the user's own "allow for this task"
        # answer on a card of this run (`approval_gate_bypassed`) and the
        # sealed exact approval in `src/tool_execution.py`, consumed by that
        # one call.
        if not self.approval_gate_bypassed and tool_requires_per_call_approval(tool_name):
            return ToolGateDecision(
                False,
                (
                    f"Tool '{tool_name}' sends mouse/keyboard input to your desktop. "
                    "Each desktop action is confirmed separately "
                    "(desktop_control_mode=ask_each); approve this exact action to run it."
                ),
            )
        if self.approval_gate_bypassed:
            if egress is not None:
                self._egress_advisory(egress, "task_allowed")
            return ToolGateDecision(True)
        if not self.external_untrusted_context_seen:
            return ToolGateDecision(True)
        if egress is not None:
            if egress.kind == "search" and not egress.secret:
                # The query goes to the configured search engine, not to a
                # host of the attacker's choosing: note it, do not ask.
                self._egress_advisory(egress, mode)
            else:
                sources = ", ".join(str(s) for s in self.external_sources if s)
                return ToolGateDecision(False, egress.approval_reason(sources))
        # A python snippet that provably cannot act outside its own process
        # (src/pure_compute.py) has no effect for injected content to steer.
        if tool_name == "python":
            try:
                from src.pure_compute import is_pure_compute
                if is_pure_compute(content):
                    return ToolGateDecision(True)
            except Exception:  # noqa: BLE001 - unsure means the normal gate
                pass
        if self._trusted_override(tool_name, content):
            return ToolGateDecision(True)
        if self._user_delegation_allows(tool_name, content):
            return ToolGateDecision(True)
        if self._fetches_a_seen_link(tool_name, content):
            return ToolGateDecision(True)
        if self._rereads_own_artifact(tool_name, content):
            return ToolGateDecision(True)
        # page_find / page_window only search or page the browser snapshot this
        # session already stored -- the page the model has just opened -- so
        # there is nothing private or new for injected text to reach. Seen live:
        # "open this page and find X without reading it all" stopped at a card
        # on the find, after the navigate had armed the gate.
        if tool_name in {"page_find", "page_window"}:
            return ToolGateDecision(True)
        if self.user_request and (
            tool_name not in _WRITES_OUTSIDE_TEXT
            or _action_from_content(str(tool_name), content) in ("list", "search")
            or self._only_own_context()
        ):
            from src.user_request_gate import allows as _user_asked_for
            if _user_asked_for(tool_name, content, self.user_request, self.workspace, self.asked_before):
                return ToolGateDecision(True)
        capabilities = capabilities_for_action(tool_name, content)
        blocked_effects = capabilities.effects & POST_EXTERNAL_BLOCKED_EFFECTS
        if capabilities.known and not blocked_effects:
            return ToolGateDecision(True)
        # Reading the person's own data when the only "outside" text in the
        # run is Faustus's own prompt context (saved memory, skills, tool
        # descriptions). Seen live: "¿A qué hora empieza mi taller de
        # cerámica?" listed the calendar and stopped on a card because the
        # recalled memory had armed the gate; with memory in almost every
        # prompt, every "¿qué tengo mañana?" would. A read moves nothing out
        # of the machine; anything that would send it on stays gated.
        if (capabilities.known and blocked_effects == {ToolEffect.READ_PRIVATE}
                and self.external_sources and self._only_own_context()):
            return ToolGateDecision(True)
        autonomy_decision = self._autonomy_decision(tool_name, content, capabilities, blocked_effects)
        if autonomy_decision is not None:
            return autonomy_decision
        effects = ", ".join(sorted(effect.value for effect in blocked_effects))
        if not capabilities.known:
            effects = "unknown/high-impact"
        # Name what actually armed the gate. The wording used to be "External
        # untrusted context has already influenced this run", which a user who
        # had just asked Faustus to read their own files reads as "something
        # from the internet got in" -- alarming and, in the common case, not
        # true: reading a local file arms this gate exactly as a web page does,
        # because a file can carry an instruction too. A warning that
        # misdescribes what happened is a warning people learn to click past,
        # so say which tools brought the content in and let them judge.
        sources = ", ".join(str(source) for source in self.external_sources if source)
        seen = (
            f"This run has already taken in content Faustus did not write itself, via {sources}."
            if sources else
            "This run has already taken in content Faustus did not write itself."
        )
        return ToolGateDecision(
            False,
            (
                f"{seen} Content like that can carry instructions of its own, so "
                f"'{tool_name}' needs your go-ahead on its own because it can cause {effects}."
            ),
        )

    def observe_tool_result(
        self,
        tool_name: Any,
        result: Any,
        content: Any = None,
    ) -> None:
        self._note_urls(result)
        try:
            from src import egress_guard
            if tool_result_is_successful(result):
                for url in egress_guard.call_urls(tool_name, content):
                    host = egress_guard.host_of(url)
                    if host:
                        self.visited_hosts.add(host)
            if isinstance(result, Mapping) and result.get("sensitive"):
                from src.sensitive_paths import secret_values_from_text
                text = result.get("output") if isinstance(result.get("output"), str) else json.dumps(result, default=str)
                self.known_secrets.update(secret_values_from_text(text))
        except Exception:  # noqa: BLE001 - bookkeeping only
            logger.debug("egress bookkeeping failed", exc_info=True)
        if not tool_result_should_arm_gate(tool_name, result, content):
            return
        self.external_untrusted_context_seen = True
        if isinstance(tool_name, str) and tool_name not in self.external_sources:
            self.external_sources.append(tool_name)


def blocked_tool_result(tool_name: Any, reason: str) -> tuple[str, dict]:
    return (
        f"{tool_name}: BLOCKED",
        {
            "error": reason,
            "exit_code": 1,
            "blocked": True,
            "policy": "external_untrusted_context",
        },
    )
