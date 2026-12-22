# src/settings.py
"""Centralized settings and features management.

Single source of truth for reading/writing data/settings.json and data/features.json.
All modules should import from here instead of accessing files directly.
"""

import copy
import json
import threading
import time
import logging
from typing import Any, Mapping, Optional

from src.constants import SETTINGS_FILE, FEATURES_FILE

logger = logging.getLogger(__name__)


class SettingsError(ValueError):
    """A patch this store refuses: unknown key, or a value of the wrong type."""


class SettingsConflict(RuntimeError):
    """Somebody else wrote between your read and your write (B-012).

    Carries both revisions so the caller can decide: re-read and re-apply, or
    tell a human their form was based on a stale page.
    """

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(
            f"settings changed under you: you read revision {expected}, "
            f"disk is at {actual}"
        )
        self.expected = int(expected)
        self.actual = int(actual)


#: Where the monotonic revision lives inside the saved document. Stripped from
#: everything this module hands out, so no caller has to know it exists.
REVISION_KEY = "__revision__"

#: Serialises this process's own readers and writers. The cross-process half
#: is core.file_lock; both are needed — threads share the cache, processes do
#: not, and only the file lock is visible to a second uvicorn worker.
_WRITE_LOCK = threading.RLock()

# Keys retained in the raw settings store for compatibility and rollback, but
# deliberately unavailable through generic settings APIs or agent tools.  They
# must stay in ``DEFAULT_SETTINGS`` so old files continue to load without data
# loss; callers that present or mutate settings should use this set as a
# tombstone boundary.
RETIRED_SETTING_KEYS = frozenset({"default_model_fallbacks"})

# Settings that decide whether private data leaves for another app: only a person may change them. The agent's
# `manage_settings` tool and `POST /api/settings` refuse them when the call comes from the model (see
# src/agent_tools/admin_tools.py and routes/auth_routes.py); the daily spend cap has its own set in src/spend_cap.py.
HUMAN_ONLY_SETTINGS = frozenset({
    "whatsapp_commitments_enabled",     # WhatsApp messages offered to People's Hoard (src/whatsapp_commitments.py)
    "whatsapp_commitments_all_chats",
    "whatsapp_commitments_chats",
})

# Tiny TTL cache for settings/features. get_setting() is called on hot paths
# (every chat, every preprocess); without this it re-parses the JSON each call.
# Picks up edits within _CACHE_TTL seconds, which is fine for human-edited config.
_CACHE_TTL = 2.0
_settings_cache: tuple[float, dict, int] | None = None
_features_cache: tuple[float, dict] | None = None
# Which file the settings cache was read from: a test that repoints
# SETTINGS_FILE (every git/board suite does) must never be served the
# previous file's document for up to _CACHE_TTL seconds.
_settings_cache_path: str | None = None

def _invalidate_caches():
    global _settings_cache, _features_cache
    _settings_cache = None
    _features_cache = None

# ── Default values ──

DEFAULT_SETTINGS = {
    # Agent email safety: when True, the MCP send_email / reply_to_email
    # tools don't SMTP directly. They stage the composed message into the
    # scheduled_emails table with status='agent_draft' and return a
    # pending_id + the rendered email so the user can review and approve
    # (or cancel) before it actually goes out. Default ON because models
    # have been observed inventing signatures and sending to real
    # recipients without confirmation.
    "agent_email_confirm": True,
    # Debugging aid (src/llm_trace.py): record every model call of a session
    # (exact request + assembled response, secrets redacted) to
    # DATA_DIR/llm_traces/<session_id>.jsonl so a bad turn can be inspected
    # and "forked" (re-sent to another model) via /api/llm-traces/*. Default
    # ON — the write is fire-and-forget on a background thread and never
    # blocks or breaks a real call.
    "llm_trace_enabled": True,
    # Per-model calibration of src.model_context.estimate_tokens (see
    # src/token_calibration.py): each real call's actual prompt-token usage
    # is fed back into an EMA ratio for that model, off the hot path and
    # never able to break or slow a call. Default ON.
    "token_calibration_enabled": True,
    # A request whose messages exceed this many characters is not stored
    # verbatim (a sha256 fingerprint + size note is kept instead), so one
    # huge turn cannot balloon a trace file or the debugging UI that lists it.
    "llm_trace_max_request_chars": 2_000_000,
    # Trace files older than this are deleted opportunistically (no separate
    # cron job) the next time anything writes a trace.
    "llm_trace_retention_days": 7,
    # Creator workspace (WP02, docs/spec/creator/plan): typed revisioned
    # documents (canvas/timeline/transcript/song/storyboard) and per-project
    # Creator profile under /api/creator/*. Default OFF: with the flag off,
    # every /api/creator/* route responds 404 and nothing is read or written
    # (checked before any store access, never after).
    # (Also gates WP06's additive deployment-evidence side-write in
    # src/model_calibration.py::save_tested, which reads it before writing.)
    "creator_enabled": False,
    # SEC-09: static, offline pre-scan (src/security_scan.py) of a
    # third-party MCP server's command/local script and advertised tool
    # descriptions, and of an imported skill's folder, shown to the admin
    # BEFORE it is trusted/enabled. When True (default), an install/approval
    # that scanned CRITICAL cannot be approved without an explicit
    # `override` flag in the approve request. Never blocks silently and
    # never blocks a server/skill already trusted before this scan existed
    # -- it only gates the explicit approve step.
    "security_scan_block_critical": True,
    # WP30: conservative resource admission for Creator media jobs
    # (src/creator/resources.py). "serial" (default) allows one heavy load
    # at a time per device; "measured" allows concurrency only when the
    # measured VRAM free on that device covers every admitted footprint plus
    # the new one, with creator_vram_margin_mb of headroom left over. Read
    # fresh on every admission, never cached.
    "creator_resource_mode": "serial",
    "creator_vram_margin_mb": 512,
    # WP04: bounded local/URL ingestion into the Creator library
    # (src/creator/ingest.py). A file above this many bytes is rejected
    # before anything is written to disk or the artifact store — checked
    # against the source's own size first, no exceptions for a "trusted"
    # caller. Default 300 MB.
    "creator_ingest_max_bytes": 300 * 1024 * 1024,
    # A probed video/audio container longer than this many seconds is
    # rejected before it is copied into the durable artifact store. Default
    # 30 minutes.
    "creator_ingest_max_duration_s": 1800,
    # WP15: ASR worker defaults (src/creator/adapters/whisper.py,
    # src/creator/asr.py). "base" is faster-whisper's own balanced default;
    # "cpu" never touches src/creator/resources.py's GPU admission gate — a
    # job only calls resources.admit() when its resolved device is "cuda".
    # max_concurrent bounds the in-process worker pool ("cola de 1" by
    # default, the same conservative default WP30 picks for heavy jobs).
    "creator_asr_default_model": "base",
    "creator_asr_device": "cpu",
    "creator_asr_max_concurrent": 1,
    # WP24: Music Studio worker defaults (src/creator/adapters/music.py,
    # src/creator/music.py). "" (empty) default_engine means "use whichever
    # of acestep/audiocraft describe() finds installed" — neither ships
    # with this repo and neither is ever installed automatically. Same
    # "cola de 1" default as ASR/ffmpeg for a heavy generative job.
    "creator_music_default_engine": "",
    "creator_music_device": "cpu",
    "creator_music_max_concurrent": 1,
    "image_gen_enabled": False,
    "image_model": "",
    "image_execution_backend": "configured",
    "image_quality": "medium",
    "vision_model": "",
    # Endpoint the Vision model is resolved on ("" = any endpoint; with no
    # model either, a vision-capable model is auto-detected, local first).
    "vision_endpoint_id": "",
    # Before a request goes to a model that cannot see, image blocks in the
    # conversation become their cached description or a short placeholder.
    "vision_history_filter": True,
    "vision_enabled": True,
    # Ordered fallback chain for the Vision model (image analysis, OCR, tagging).
    "vision_model_fallbacks": [],
    # One targeted vision question (inspect_image). A vision model on the CPU
    # needs minutes for a full scanned page.
    "vision_timeout_seconds": 600,
    # Longest side of an image sent to the Vision model for one question when
    # the caller did not ask for more (a CPU-only model is minutes per page).
    "vision_max_side": 1280,
    # The most a caller may ask for (max_side) when the Vision model answers:
    # 2400 px made each question on a CPU vision model take minutes.
    "vision_max_side_limit": 1600,
    # A crop smaller than this (longest side, px) is enlarged before the
    # Vision model sees it (0 = never). Live, 25-09-2026: a 453x288 crop of
    # handwritten operations came back as invented words ("Build & connect")
    # from a strong vision model; the same crop at 3x read correctly.
    "vision_min_side": 1024,
    # Every this many inspect_image calls on the SAME image with nothing
    # written in between, the answer carries a note: write your current best
    # answer down first, then ask only about the gaps (0 = never). Exam runs
    # spent hours re-inspecting one map without writing the deliverable.
    "vision_write_every": 6,
    # Longest answer one vision question may produce (0 = no limit). Live,
    # 24-09-2026: a CPU vision model asked to transcribe a crop fell into a
    # repetition loop and generated 3,600+ tokens at ~6 tokens/s (10 min).
    "vision_max_tokens": 1536,
    # Context window for one vision-helper call on a local Ollama (a caption:
    # image + short prompt). 0 = the server's default, which can be the chat
    # model's whole window and triples the helper's VRAM.
    "vision_num_ctx": 8192,
    # Pending approval cards are mirrored to the data dir and restored on
    # start, inside their (absolute) TTL, so a restart does not strand a
    # paused turn.
    "tool_approvals_survive_restart": True,
    # Cache of vision answers by image, prompt and model (src/vision_cache.py).
    "vision_cache_enabled": True,
    "vision_cache_max_age_days": 30,
    # Tool-result images (FAUSTUS). A tool that returns an image (an MCP
    # browser screenshot, desktop_screenshot) hands it to the model as an
    # image block when the model can see; the longest side is capped at
    # agent_tool_image_max_px (JPEG q80 when shrunk). Only the last
    # agent_keep_images tool images stay in the prompt; older ones become
    # "[earlier image omitted]" (-1 = keep all).
    "agent_tool_images": True,
    "agent_tool_image_max_px": 1280,
    "agent_keep_images": 1,
    # Pictures the agent opened itself (read_file on a scan, a chart) count
    # apart from screen views; 0 = by the model's window (24 from 128k, 4 below).
    "agent_keep_content_images": 0,
    # Older tool images are dropped this many at a time on a model with a
    # window of 32k or more, so the prompt before them stays the same for a
    # few rounds and a local server's prompt cache keeps it (1 = one by one).
    "agent_keep_images_batch": 4,
    # How the conversation is turned into a provider request
    # (src/history_projection.py). canonical = one repair on a canonical
    # history with a receipt per change; legacy = the previous pruning;
    # shadow = send the legacy result and record any difference.
    "llm_projection_mode": "canonical",
    # When a request carries no tool schemas, render earlier native tool calls
    # and their results as fenced text, which is what a model that gets its
    # tools as text blocks can read. Off = the history is sent as it is.
    "llm_fence_history_without_tools": False,
    # A chat keeps its tool set from turn to turn (the tool list sits at the
    # start of the prompt, so a new list re-reads it all); a turn that needs
    # more widens it up to this many tools, past that it starts over.
    "agent_sticky_toolset": True,
    # What a chat has at the start of its requests stays the same from turn to
    # turn; what changes goes at the end, beside the date (src/prompt_layout.py).
    "agent_steady_prompt": True,
    # When the person starts to write in a chat the server may have let go of,
    # its last request is read again ahead of the message (src/read_ahead.py).
    "agent_read_ahead": True,
    # Tools that reach a chat after its first turn (src/late_tools.py): "off"
    # adds them to the list, "auto" declares them where they arrive if the
    # server reads them there, "always" also describes them in the text
    # elsewhere. Off until measured with the model in use: it changes where
    # the model finds a tool, not only what its server reads again.
    "agent_late_tools": "off",
    # Each agent chat keeps its rounds on one llama-server slot (`id_slot`)
    # so an early change in a long prompt costs the tokens after it, not the
    # whole prompt on another slot (src/llama_slots.py).
    "llamacpp_pin_session_slot": True,
    # Save the llama-server slot of a document pinned to a chat and restore it
    # on later turns, so the document is not read again after another chat took
    # the slot or the server restarted (src/slot_cache.py). Off: it needs the
    # server started with --slot-save-path pointing at the same folder.
    "llamacpp_slot_cache": False,
    # Largest system + pinned document prefix (estimated tokens) worth a file.
    "llamacpp_slot_cache_max_tokens": 8000,
    # The folder llama-server writes to (--slot-save-path). Empty: <data>/slot_cache.
    "llamacpp_slot_cache_dir": "",
    # Saved states are trimmed by total size and by age, oldest use first.
    "llamacpp_slot_cache_max_mb": 4096,
    "llamacpp_slot_cache_max_age_days": 14,
    # The owner's own prompt context (skills, saved memory, local MCP tool
    # descriptions, the compiled context packet) does not arm the approval
    # gate; web text, e-mail, documents, remote MCP and tool results do.
    "tool_gate_own_context_trusted": True,
    "agent_sticky_toolset_max": 48,
    # Contract of a model step (src/step_snapshot.py): every call is judged
    # against the tool set that step announced and against live revocation.
    # "enforce" refuses a revoked tool or an MCP tool whose schema changed
    # after the step announced it; "shadow" only reports; "off" skips it.
    "agent_step_snapshot_mode": "enforce",
    # What a call to a tool the step never announced does: "allow", "shadow"
    # (run and record it) or "refuse".
    "agent_step_snapshot_unannounced": "shadow",
    # Extra rounds (src/extra_round_policy.py): every round beyond the
    # configured cycle is granted by one policy that records its cause and
    # budget. "enforce" applies it, "shadow" records the decision and keeps
    # the legacy limit, "legacy" does neither.
    "agent_extra_round_policy": "enforce",
    # Exposure (src/tool_authority.py): heavy, narrow tools are listed as
    # one-line catalog entries until the request or the model asks for them,
    # instead of carrying a full schema on every turn.
    "agent_tool_exposure": True,
    # A request about what the person keeps in their apps carries the search over
    # all of them and the first tools of the ones it is about
    # (ToolIndex.app_kit, src/app_topics.py), with the rules of such work.
    "agent_app_kit": True,
    # Mid-turn context pressure (src/context_compactor.apply_midturn_pressure):
    # each agent round spills fat/old tool results to data/context_overflow and
    # folds history so a long overnight turn stays under a soft ceiling instead
    # of crawling at 90%+ until rounds_exhausted.
    "agent_midturn_compact_enabled": True,
    # How the conversation compactor folds the older half
    # (src/context_compactor.maybe_compact): "model" asks the Utility model
    # for a summary; "extract" quotes and cuts each message, with no model
    # call, so it never rewrites, costs nothing and works offline.
    "compaction_summary_mode": "model",
    "agent_midturn_compact_pct": 0.70,
    "agent_midturn_keep_tool_rounds": 6,
    "agent_midturn_spill_chars": 8000,
    "agent_context_overflow_keep_hours": 48,
    # The model managing its own context (src/context_self_manage.py): the
    # context_status/pin/unpin/drop/note tools are offered only once a run is
    # long -- usage at or over offer_pct of the window, or from round
    # offer_round when one is set (0 = usage decides; round 12 stands in when
    # the window is not known) -- or when the user asks; never on every turn.
    # max_pins caps the pins the MODEL may hold per session (user pins are
    # not counted).
    "agent_context_tools_enabled": True,
    "agent_context_tools_offer_pct": 0.45,
    "agent_context_tools_offer_round": 0,
    "agent_context_tools_max_pins": 20,
    # A single tool result whose string fields total more than this many
    # characters (src/tool_result_offload.py) is stored whole in the
    # artifact store BEFORE the model sees it, and replaced in the prompt by
    # a bounded preview + an artifact_id it can open by range or query. This
    # is independent of agent_midturn_spill_chars/context_overflow (that
    # mechanism spills across whole ROUNDS once the transcript is under
    # pressure; this one catches a single oversized RESULT the moment it
    # comes back, whether or not the turn is under pressure yet).
    "agent_tool_result_offload_chars": 20000,
    # Full-text (BM25 via SQLite FTS5) search over offloaded tool results
    # (src/offload_search.py): every artifact an offload stores whole is
    # also chunked and indexed so the model can search inside it with
    # `artifact_search` instead of paging through `read_artifact` blindly.
    "offload_search_enabled": True,
    # Deterministic, command-aware compression of the IN-PROMPT copy of a
    # shell/bash/powershell tool result (src/command_output_filters.py).
    # Applied AFTER the full output has already been persisted/offloaded
    # (src/tool_result_offload.py) — it only shrinks what the model reads
    # this round, never what is stored. Recognises pytest/unittest/node
    # test runners, git diff/status, grep/rg, and package-manager installs;
    # anything else falls back to a generic ANSI/dedup cleanup. Never makes
    # output longer, and fails open (any error returns the original text).
    "command_output_compression": True,
    # Chunks older than this are pruned opportunistically on the next index
    # write (cheap, no separate cron).
    "offload_search_retention_days": 14,
    # While a local agent run is in flight, every Ollama request uses this
    # keep_alive so a long bash cannot unload the weight. Restored on run end.
    "agent_run_keep_alive": "2h",
    # Every tool result the model reads starts with a wall-time line (how long
    # the call took, how long the turn has run, the local clock) — time as a
    # construct the model can reason about (src/tool_clock.py).
    "agent_tool_wall_time": True,
    "agent_run_keep_alive_restore": True,
    # Load the default chat model at startup and keep it resident
    # (src/model_warmup.py): keep_alive "-1" = never unload; re-checked every
    # `warm_default_model_every_s` (a residency keeper, not just a startup
    # warmup any more) so a shorter keep_alive from another client, or the
    # model vanishing from `ollama ps` entirely, gets caught fast — the phone
    # (routes/mobile_routes.py) can ask a question at any moment and must not
    # pay a cold load. 20s default; the old 120s value is still accepted.
    "warm_default_model": True,
    "warm_default_model_keep_alive": "-1",
    "warm_default_model_every_s": 20,
    # X-D correction: how long a resident, non-default, non-embedding local
    # model that was actually used counts as "the owner explicitly picked
    # this one" — the keeper waits out this window before reloading the
    # default back in once that model is gone or idle.
    "warm_default_model_yield_minutes": 10,
    # Engine swap (src/engine_swap.py, inspired by llama-swap): managed
    # llama.cpp engines (src/engines.py) start on demand when a local model
    # call targets them, and unload when idle, so the GPU is not held by an
    # idle llama-server. `engine_autostart` off disables the on-demand
    # start (an engine already running is still used; one that is down
    # just fails the request as before). `engine_idle_ttl_minutes` 0
    # disables the idle reaper entirely (default: engines stay up once
    # started, like today).
    "engine_autostart": True,
    # The local Ollama server (loopback, OLLAMA_HOST port or 11434) is started
    # with `ollama serve` when a call or the residency keeper finds its port
    # closed and the binary is installed (src/ollama_autostart.py).
    "ollama_autostart": True,
    # A local server stuck answering garbage is checked and restarted
    # (src/model_server_heal.py). Commands are "host:port=command" for servers
    # no launcher keeps running; the timeout covers a big model loading again.
    "model_server_auto_heal": True,
    "model_server_restart_commands": [],
    "model_server_heal_timeout_s": 420,
    "engine_autostart_timeout_s": 180,
    "engine_idle_ttl_minutes": 0,
    "engine_idle_check_s": 30,
    "agent_ui_verify": True,
    "agent_inline_attachment_max_chars": 4000,
    "agent_project_todos": True,
    # Desktop input tools (desktop_click/type/key/scroll/focus_window):
    # "ask_each" = approval card on EVERY call, "ask_task" = the normal
    # scoped approval gate, "off" = not offered at all. Only read in the
    # asking approval modes: full access skips desktop confirmation.
    "desktop_control_mode": "ask_task",
    # Act on a window through its accessibility tree, without moving the
    # person's pointer or changing the focused window, whenever the control
    # allows it; the mouse is the fallback. Windows are also captured from
    # their own drawing, so a covered one is still read.
    "desktop_background_first": True,
    # How the running model looks at the screen (src/desktop_semantics/
    # model_profile.py): auto = by its name, computer_use = trained to operate
    # applications (larger captures, 0-999 grid), generic = any other.
    "desktop_model_profile": "auto",
    # CMP-06: connection to an externally configured, READ-ONLY Herdr
    # runtime (src/external_runtimes/herdr.py). `token` is stored
    # `secret_storage`-encrypted (`enc:` prefix), never plaintext, even
    # though the settings file is where it lives; empty base_url means
    # "not connected" (routes/external_runtimes_routes.py reports that
    # plainly rather than trying an empty URL).
    "external_runtimes_herdr": {"base_url": "", "token": ""},
    # "full" is the default for a readable settings document (owner decision
    # of 15-10-2026). It skips general approvals. The command guard still
    # applies. "ask" and "auto" retain the general approval checks.
    "tool_approval_mode": "full",
    # Destructive command guard (src/command_guard.py): classifies bash/python
    # commands into SAFE/CAUTION/DANGEROUS/CRITICAL. "enforce" = the two
    # destructive tiers need a sealed exact approval before running,
    # "observe" = classify and log receipts only, "off" = no classification.
    "agent_command_guard_mode": "enforce",
    # Which rule packs run: "all" or a comma list of fs, git, db,
    # containers, system.
    "agent_command_guard_packs": "all",
    # Disk ballast (src/disk_ballast.py): preallocated files that can be
    # unlinked instantly for real headroom, plus the scoring of what Faustus
    # itself created and could go. "observe" = measure and report, move
    # nothing (the default: shipping this changes nothing); "canary" = at most
    # 10 quarantines an hour; "enforce" = quarantine at the rate asked for.
    # Nothing is ever deleted directly in any mode — a candidate is MOVED to
    # DATA_DIR/_quarantine with an undo, and a .git directory anywhere inside
    # it vetoes it outright.
    "agent_disk_ballast": "observe",
    # Web provenance (src/web_provenance.py): page text the integrated browser
    # hands the model carries one HTML comment per block naming the URL, the
    # character range and a sha256 of that range, so a citation can be checked
    # against the source and text that drifted since the fetch is detectable.
    # Comments are invisible in the rendered text; off = byte-identical.
    "agent_web_provenance": True,
    # Public base URL used to build clickable deep-links in outgoing alerts
    # (e.g., urgency alert email). Example: "https://chat.example.com"
    "app_public_url": "",
    # CONTRATO_MODOS: global fallback behaviour-mode id (src/behavior_modes.py)
    # used when a turn has no per-request override and its session has no
    # override of its own. "default" == no extra stance, Faustus as it always
    # was — an admin changes this to make e.g. "adversarial" the house style.
    "behavior_mode_default": "default",
    "tts_enabled": True,
    "tts_provider": "disabled",
    "tts_shared_enabled": False,
    "tts_shared_transport": "hub",
    "tts_shared_url": "",
    "tts_shared_token": "",
    "tts_model": "tts-1",
    "tts_api_format": "mp3",
    "tts_voice": "alloy",
    "tts_speed": "1",
    # Command-template TTS (tts_provider = "command"): a local executable run
    # with {input_path}/{output_path}/{voice}/{speed}/{language} substituted
    # (services/tts/command_voice.py). Empty means the provider has nothing
    # to run.
    "tts_command_template": "",
    # Prospero's Hoard voice (tts_provider = "prospero", services/tts/prospero_voice.py):
    # its loopback address (empty = http://127.0.0.1:8815) and the voice engine it
    # speaks with (empty = kittentts, the CPU engine). tts_voice picks the voice.
    "tts_prospero_url": "",
    "tts_prospero_engine": "",
    "stt_enabled": False,
    "stt_provider": "disabled",
    "stt_model": "base",
    "stt_language": "",
    "stt_device": "auto",
    # Command-template STT (stt_provider = "command"), same placeholder set
    # (services/stt/command_stt.py).
    "stt_command_template": "",
    # Whole-utterance phrases that silence the current voice reply instead of
    # being sent to the model (studio/src/voice/engine.ts isStopPhrase). The
    # client merges these with its own built-in list; editing this only adds
    # to it, it never removes the built-ins.
    "voice_stop_phrases": ["stop", "para", "cállate", "callate", "silencio", "espera", "shut up", "wait"],
    # Dictate anywhere (src/dictation_paste.py, routes/dictation_routes.py,
    # desktop/dictation.cjs): a global push-to-talk hotkey, Windows-only,
    # that transcribes into whatever app has focus instead of only Studio's
    # own composer. Off by default — it is a systemwide hotkey + clipboard
    # takeover, so it stays opt-in even when STT itself is on.
    "dictation_anywhere_enabled": False,
    "dictation_global_hotkey": "Ctrl+Alt+Space",
    # Desktop quick question uses the same server and Studio conversation.
    "quick_question_enabled": True,
    "quick_question_hotkey": "Ctrl+Shift+Space",
    "quick_question_request": {},
    # "clipboard" (save/paste/restore via Ctrl+V) or "type" (SendInput
    # Unicode, for apps that block synthetic paste).
    "dictation_paste_method": "clipboard",
    "search_provider": "searxng",
    # Default fallback chain — when the primary provider fails or
    # rate-limits, we try DuckDuckGo next. Free, no API key required, so
    # safe to ship on by default for every user.
    "search_fallback_chain": ["duckduckgo"],
    "search_url": "",
    # Self-hosted Firecrawl appliance. The default is the loopback service and
    # is never swapped for api.firecrawl.dev when it is unreachable: silently
    # failing over would ship a local-first user's queries to a third party.
    "firecrawl_url": "http://localhost:3002",
    "search_result_count": 5,
    # SafeSearch level applied to every provider that exposes one.
    # "strict"   — apply the provider's strongest filtering level (default;
    #              keeps unrelated low-quality/spam recommendations out)
    # "moderate" — provider-default filtering behavior
    # "off"      — disable filtering entirely (advanced users only)
    #
    # Providers that honor this setting (translated to each provider's native
    # param in src/search/providers.py:_safesearch_for):
    #     SearXNG       safesearch=0/1/2 (JSON API, HTML scrape, news fallback)
    #     Brave Search  safesearch=off/moderate/strict
    #     DuckDuckGo    safesearch=off/moderate/on (library + HTML kp param)
    #     Google PSE    safe=active (omitted for "off"; PSE has no middle tier)
    #     Serper.dev    safe=active (omitted for "off"; proxies Google's `safe`)
    # Providers NOT touched: Tavily (no SafeSearch knob; filters at index time)
    # and any custom backend reached via search_url — they keep whatever the
    # backend itself decides, so operators stay in control of self-hosted /
    # niche search instances.
    "search_safesearch": "strict",
    "firecrawl_api_key": "",
    "brave_api_key": "",
    "google_pse_key": "",
    "google_pse_cx": "",
    "tavily_api_key": "",
    "serper_api_key": "",
    # Prior art (GIT-08): reuse/adapt/write, verified live against
    # api.github.com. Off switch mirrors search_provider == "disabled" —
    # verify/search then skip the network entirely and report `verified:
    # false` with the reason, never a silent empty result. The token is
    # optional (60 req/h unauthenticated works fine for occasional use);
    # set it to raise GitHub's rate limit. Never logged, sent only to
    # api.github.com (src/prior_art.py:_headers).
    "prior_art_enabled": True,
    "prior_art_github_token": "",
    # Reading the repository a project folder declares as its own source: its
    # later history for the files being worked on (src/origin_policy.py,
    # src/origin_reader.py). Off withdraws the tool and every lookup made on
    # a workspace's behalf. Only the declared address, a date and ids named
    # by that repository's history are sent.
    "project_origin_enabled": True,
    "research_endpoint_id": "",
    "research_model": "",
    "research_search_provider": "",
    "research_max_tokens": 16384,
    "research_extraction_timeout_seconds": 90,
    # Lightweight planning/query LLM calls happen before any search starts.
    # Keep them separately tunable so slow local backends are not capped by
    # the old 30s/60s per-call defaults.
    "research_planning_timeout_seconds": 90,
    "research_query_timeout_seconds": 90,
    # Perspective-guided question planning (src/deep_research.py): before
    # round 1, ask the model for 2-4 distinct perspectives on the topic and
    # 2-3 questions each, merged with the flat sub-question list and fed in
    # as round 1's search queries. One extra model call, made only when this
    # is on. Off by default for the same reason as research_blind_review
    # below: it is an extra call on EVERY run, not just complex ones.
    "research_perspectives": False,
    "research_perspectives_max": 3,
    "research_extraction_concurrency": 3,
    # Page pruning (src/research_prune.py): before the model reads a page for
    # a research run, keep only the blocks that look like content (text
    # density, link density, tag and class hints) and rank them against the
    # question with BM25, up to `research_prune_max_chars`. Off restores
    # reading the whole extracted page.
    "research_prune_pages": True,
    "research_prune_max_chars": 6000,
    "research_prune_threshold": 0.48,
    # Look at the page (src/visual_index/lookpage.py): when the text extractor
    # returns little (under `research_look_min_chars`), or the page is mostly
    # tables, charts or canvases whose data is not in the text, capture it with
    # the browser in strips and show them to the resident vision model with the
    # question of the research. What it reads is added as evidence marked "read
    # from a screenshot", never as page text. Bounded per page and per run. No
    # vision model: nothing is captured and the report says the data is visual.
    "research_look_at_pages": True,
    "research_look_min_chars": 600,
    "research_look_max_strips_per_page": 4,
    "research_look_max_strips_per_run": 16,
    "research_look_max_pages_per_run": 8,
    "research_look_max_tiles": 3,
    "research_look_timeout_seconds": 180,
    # The same look in the agent's web_fetch: when the fetched text is little or
    # the page is visual, append what the vision model reads from a screenshot.
    "web_fetch_look_at_page": True,
    # Visual index (src/visual_index/): PDF pages, web pages and pictures as
    # screenshot strips, searched by meaning with a local multimodal embedder
    # (torch + transformers are optional installs; the weights download on first
    # use into `visual_index_models_dir`, default data/models/visual-embedding).
    # GPUs 0 and 1 are never used, whatever `visual_index_gpus` says; the model
    # asks the GPU arbiter for memory on the listed cards, else runs on the CPU,
    # and is dropped after `visual_index_idle_unload_seconds` without use.
    "visual_index_enabled": True,
    "visual_index_max_pages": 100,
    "visual_index_max_web_tiles": 8,
    "visual_index_view_limit_per_turn": 6,
    "visual_index_device": "auto",
    "visual_index_gpus": "2,3",
    "visual_index_gpu_lease": True,
    "visual_index_lease_timeout_seconds": 20,
    "visual_index_idle_unload_seconds": 120,
    "visual_index_models_dir": "",
    # Run the embedder in ANOTHER Python (src/visual_index/worker.py), so the
    # index can use a GPU without changing Faustus' own environment (whose
    # torch may be CPU-only on purpose). Empty: the model loads in the Faustus
    # process, as before. Otherwise the full path of a python.exe (or of the
    # environment's folder) whose torch is a CUDA build, with transformers
    # >=4.57, pillow and numpy installed. The worker is started with
    # CUDA_VISIBLE_DEVICES set to the one card chosen (never GPU 0 or 1; the CPU
    # when no card is free), closed with `visual_index_idle_unload_seconds`, and
    # each request waits at most `visual_index_worker_timeout_seconds`.
    "visual_index_python": "",
    "visual_index_worker_timeout_seconds": 900,
    # Typed 3D scenes rendered headless with Blender (src/blender_scene).
    # `blender_path` is the blender executable (or its folder); empty means
    # search BLENDER_PATH, PATH and the usual install folders.
    # `blender_timeout_seconds` is how long one scene run may take.
    "blender_path": "",
    "godot_executable": "",
    "blender_timeout_seconds": 300,
    # Telegram chat bridge (src/chat_bridges/telegram_bridge.py): opt-in. A bot
    # created with the platform's bot-creation chat is polled with long
    # polling (no public URL). `telegram_bot_token` is a credential (masked on
    # read, stored `enc:` encrypted); `telegram_allowed_chat_ids` is the only
    # list of chats that may talk to the agent (empty = nobody);
    # `telegram_agent_mode` is `agent` (tools, approvals wait in Studio) or
    # `chat` (a plain model reply); `telegram_model` empty = the default chat
    # model; `telegram_owner` empty = the first administrator; the API base is
    # overridable so a test can point at a fake server.
    "telegram_bridge_enabled": False,
    "telegram_bot_token": "",
    "telegram_allowed_chat_ids": [],
    "telegram_agent_mode": "agent",
    "telegram_model": "",
    "telegram_owner": "",
    # X self-chat bridge (src/chat_bridges/xchat_bridge.py): opt-in. Tokens and the
    # encryption key blob are credentials, stored `enc:` encrypted.
    "xchat_bridge_enabled": False,
    "xchat_access_token": "",
    "xchat_refresh_token": "",
    "xchat_client_id": "",
    "xchat_user_id": "",
    "xchat_private_keys": "",
    "xchat_key_version": "1",
    "xchat_poll_seconds": 10,
    "xchat_agent_mode": "agent",
    "xchat_model": "",
    "xchat_owner": "",
    "xchat_api_base": "",
    # Spotify (src/spotify.py): the owner's own developer app (PKCE, no secret).
    "spotify_client_id": "",
    "spotify_redirect_uri": "",
    "telegram_api_base": "https://api.telegram.org",
    # Measured stop (src/research_saturation.py): end the run, without asking
    # the model, after `research_saturation_patience` rounds in a row that
    # each added fewer than `research_saturation_min_new_facts` new facts and
    # no new source. `research_confidence_stop` (0 = off) also stops once the
    # confidence signal (coverage, corroboration, saturation) reaches it.
    # `research_run_timeout_seconds` stays the hard ceiling.
    "research_saturation_stop": True,
    "research_saturation_min_new_facts": 2,
    "research_saturation_patience": 1,
    "research_confidence_stop": 0.7,
    # Hard wall-clock cap on a single deep-research run. The previous 600s
    # (10 min) default cut off slow local / edge LLMs mid-synthesis; 1800s
    # (30 min) is comfortable for most local setups while still bounding
    # runaway jobs. Set to 0 to disable the cap entirely (unlimited) — only
    # for very long deep-research runs, since a stalled job then runs an
    # unbounded model/API bill. Other values are bounded to [60, 86400].
    # Tune via Settings or by editing data/settings.json.
    "research_run_timeout_seconds": 1800,
    # Blind review (src/research_review.py): an independent reviewer model
    # scores the finished report with no visibility into the writer's plan,
    # search trace or self-assessment -- catches self-grading bias. Off by
    # default (an extra model call after every research run). The model/
    # endpoint default to "" so resolve_endpoint("research_blind_review", ...)
    # falls back to the Utility endpoint, then the Default Chat Model, then
    # the writer's own endpoint -- same chain every other internal pass uses.
    "research_blind_review": False,
    "research_blind_review_endpoint_id": "",
    "research_blind_review_model": "",
    "agent_max_tool_calls": 0,
    "agent_max_rounds": 150,  # per-message agent step cap (clamped 1..200)
    # Soft input-token budget for the agent loop. The DEFAULT value (6000) is the
    # "auto" sentinel: it means "scale the budget to the model's context window"
    # (#1230) — so long-context models aren't capped at 6000. Set ANY OTHER value
    # to enforce an explicit cap (clamped to the window only — hard_max does not
    # apply to explicit budgets, #1230); set 0 to disable soft-trimming. The
    # default is treated as auto because the settings-save path materializes
    # defaults, so a persisted 6000 can't be told apart from a deliberate 6000 —
    # to pin a budget near the default, use a nearby value (e.g. 5999).
    "agent_input_token_budget": 6000,
    # Ceiling on the *auto-derived* input budget; a configurable setting since #1273
    # (the merged #1230 left it a module constant). No effect on an explicit budget
    # — a deliberate value is honoured (#1230). Default matches
    # `src.context_budget.DEFAULT_HARD_MAX`; lower this for
    # cost-paranoid setups, raise it on premium APIs with very large windows you
    # want to actually use (e.g. 900_000 to fill a 1M-context model). See
    # `compute_input_token_budget`.
    "agent_input_token_hard_max": 200_000,
    "agent_stream_timeout_seconds": 300,
    # Local runners (Ollama, llama.cpp…) can sit silent for minutes while they
    # prefill a long prompt: on a local endpoint the per-read inactivity
    # timeout is raised to at least this many seconds (src/agent_loop.py).
    "agent_local_stream_timeout_seconds": 900,
    # Requests identified as coding work on a local endpoint run at most at
    # this temperature unless the chat pins one explicitly. Workspace binding
    # alone does not apply the cap. 0 = never cap.
    "agent_local_temperature_cap": 0.4,
    # Thinking watchdog for local thinking models: a round that has produced
    # only reasoning for longer than this is cut off once and retried with
    # think=false for the rest of the turn. 0 disables.
    "agent_local_think_budget_seconds": 240,
    # ...once the round has also produced this many reasoning characters (a
    # slow, shared engine is not a runaway); three budgets cut it regardless.
    "agent_local_think_min_chars": 6000,
    # When the round budget (agent_max_rounds) runs out mid-task the harness
    # injects the "continue" checkpoint itself and grants this many extra
    # cycles of max_rounds before the Continue button appears. 0 = button only.
    "agent_auto_continue_cycles": 1,
    # bash / python tool: a command that prints nothing for this long is killed
    # with its whole process tree (src/agent_tools/subprocess_tools.py). 0 = never.
    "agent_subprocess_idle_timeout_seconds": 300,
    # Code Mode (T6, A10/A11): the model writes a short Python program that
    # composes several tool calls in one isolated-subprocess round instead of
    # one model round trip per call (src/code_mode/, run_code tool). Off by
    # default -- the run_code tool refuses to run while this is False.
    "agent_code_mode": False,
    # Wall-clock ceiling for one run_code subprocess. Exceeding it kills the
    # process tree and returns a diagnostic receipt (terminated_by="timeout").
    "agent_code_mode_timeout_seconds": 60,
    # Max tools.call() invocations one run_code program may make before it is
    # killed (terminated_by="max_calls").
    "agent_code_mode_max_calls": 50,
    # Max bytes of captured stdout/stderr one run_code program may produce
    # before it is killed (terminated_by="output").
    "agent_code_mode_max_output_bytes": 200_000,
    # A guest tool call that needs human approval (the per-call
    # ALWAYS_APPROVE_TOOLS gate only -- see src/code_mode/bridge.py's
    # `_pausable_approval_block`) pauses the script and asks; off returns the
    # plain denial immediately, the pre-A12 behaviour.
    "agent_code_mode_pause_for_approval": True,
    # Saved procedures (src/procedures): a request that fits one is answered by it, without a model; and what is solved three
    # times the same way becomes one.
    "agent_procedures": True,
    "agent_procedures_learn": True,
    # How long a paused run_code script waits for that human answer before
    # the call is denied as timed out. Does not count against the script's
    # own wall-time budget (agent_code_mode_timeout_seconds) -- that clock is
    # paused for exactly this long while waiting.
    "agent_code_mode_approval_wait_seconds": 300,
    # Where run_code executes (src/code_mode/confined.py): "confined" runs the
    # program in a container with only the workspace mounted, no network unless
    # granted and none of this process's environment; if the container backend
    # is unavailable the call is refused. "host" is the explicit opt-in to a
    # host process with this user's full file and network authority.
    # Process handles (src/process_manager.py): the process_* tools.
    "agent_process_manager": True,
    "agent_process_max_handles": 16,
    "agent_process_max_runtime_seconds": 14400,
    "agent_process_buffer_bytes": 262144,
    "agent_code_mode_runtime": "confined",
    # Confined runtime: how the workspace root is mounted. "read_only" (default)
    # means writes must go through tools.call, where policy and approval apply.
    "agent_code_mode_workspace_access": "read_only",
    # Confined runtime: allow network from inside the container. Off by default.
    "agent_code_mode_network": False,
    # Confined runtime: let a run_code call open the network to the hosts it
    # names in `allowed_hosts` (#255) even though agent_code_mode_network is
    # off. Off by default: then a list can only NARROW a network the settings
    # already grant, and a model-chosen list cannot widen what the operator closed.
    "agent_code_mode_host_lists": False,
    # Confined runtime limits: memory (MB, no swap) and process count.
    "agent_code_mode_memory_mb": 512,
    "agent_code_mode_max_processes": 128,
    # Server-shaped commands (python app.py, flask, uvicorn, …) never inherit
    # the adaptive idle trained on long pytest/compiles. 0 = no extra cap.
    "agent_server_idle_timeout_seconds": 45,
    # Learn the idle timeout from what this box really does (src/adaptive_timeout.py):
    # 3 x the median of the last 20 command durations, clamped to [30, 600] s, and
    # only ever LONGER than the fixed value above — a box whose commands legitimately
    # run silent for minutes stops having them killed. Off = the fixed value exactly.
    "agent_adaptive_idle_timeout": True,
    # Workspace coding turns skip personal-memory retrieval (local models weave
    # unrelated facts about the user into the code) — routes/chat_routes.py.
    "agent_workspace_no_memory": True,
    # Tool preflight (src/tool_preflight.py): before the tool list goes out,
    # drop the tools that structurally cannot work in this turn — e.g.
    # `project_context` in a chat that is not inside a project, or the email
    # tools on a box with no mailbox configured. Saves the small local models a
    # round per trap and the schema tokens with it; if a call is made anyway,
    # the model gets the reason instead of a generic "disabled". Only ever
    # removes tools, and never one the workspace floor guarantees. Set false to
    # send every selected tool regardless.
    "agent_tool_preflight": True,
    # Defer domain-extra tool schemas into a compact catalog + lookup_tools
    # helper so a turn does not dump 40 native schemas. Selected tools stay
    # executable; lookup_tools loads full schemas on demand. Set false to
    # send every selected schema like before.
    "agent_tool_catalog": True,
    # MCP tool descriptions in the prompt (src/mcp_manager.py
    # get_tool_descriptions_for_prompt): scoped by default to this turn's
    # selected MCP tools (they already have native schemas — this is a
    # one-line reminder) plus a "N more tools" line per server with nothing
    # selected. agent_mcp_prompt_full_listing=True restores the old behaviour of
    # dumping every connected server's every tool, every turn. The scoped
    # block itself is capped at agent_mcp_prompt_budget_tokens (0 disables it).
    # lookup_tools / tool-RAG are unaffected either way — they read the tool
    # index, not this prompt text.
    "agent_mcp_prompt_budget_tokens": 1500,
    "agent_mcp_prompt_full_listing": False,
    "agent_tool_rerank": False,
    # The small trained model that says which tools a request needs
    # (src/tool_router.py). Off: words and the general embedder, as before it.
    "agent_tool_router": True,
    # ── Reliability harness (src/agent_harness.py and friends) ──
    # Claims-vs-evidence checks, syntax check, fabricated-path detection.
    "agent_harness_checks": True,
    # Label every significant figure of a tool-backed answer (observed / cited /
    # derived / count / unsupported), ask once for a correction, then strike
    # unsupported figures through (src/grounding_ledger.py). Off by default.
    "agent_answer_grounding_ledger": False,
    # Shadow snapshot of the workspace before the first change of a turn
    # (src/workspace_checkpoints.py): "restore to before this turn" + per-file
    # diffs without the user's git. Repo size cap and per-file size cap in MB.
    "agent_checkpoints": True,
    "agent_checkpoint_max_repo_mb": 2048,
    "agent_checkpoint_max_file_mb": 8,
    # Retention (workspace_checkpoints.prune, at start and daily): a shadow repo
    # whose folder is gone goes at once, one unused for N days goes, and the
    # oldest go while data/checkpoints is over the total cap. 0 = rule off.
    "agent_checkpoint_retention_days": 14,
    "agent_checkpoint_total_mb": 4096,
    # Run the project's own tests after a turn that changed files
    # (src/project_tests.py): pytest / npm test / cargo / go / make, detected;
    # "related" runs only the test files that name a changed module (pytest),
    # "all" runs the whole suite. Automatic repairs use the current turn budget;
    # explicit nonnegative repair limits remain fixed (0 = report only).
    "agent_project_tests": True,
    "agent_project_tests_scope": "related",
    "agent_project_tests_timeout_seconds": 300,
    "agent_project_tests_fix_rounds": -1,
    # Harness-driven UI smoke test (src/ui_smoke.py): a turn that mutates
    # static/templates/*.html/*.js/*.css starts the project's own web server
    # in a free port, fetches its pages, and re-fetches every referenced
    # script/stylesheet/ES import to check status AND Content-Type — the
    # class of bug (`.mjs` served as text/plain) that passed 170 unit tests
    # while the whole UI stayed dead (chat 782b7d89, 16-09-2026). Loads
    # Playwright headless when it is installed, for real console errors.
    "agent_ui_smoke": True,
    "agent_ui_smoke_timeout_seconds": 60,
    "agent_ui_smoke_playwright": True,
    # ui_smoke's Playwright pass also runs a dependency-free accessibility
    # audit (img alt, accessible names, labels, lang, title, duplicate ids,
    # heading order, color contrast) and a perf snapshot (LCP, load time,
    # JS/CSS transfer size). Perf is warnings-only and never fails a turn.
    # Serious a11y findings are always surfaced as `quality_warnings`, but by
    # default do not fail the smoke result the way console errors do; set
    # this True to make a serious a11y finding block like a console error.
    "agent_ui_smoke_a11y_blocking": False,
    # H2: at the start of a code turn, compare requirements*/pyproject/
    # package.json against what the project's interpreter and node_modules
    # actually have; tell the model what is missing BEFORE it runs anything.
    "agent_dependency_drift": True,
    # ...and optionally install it through the approved install_dependencies
    # flow (EXEC-05) instead of leaving it for the model to discover by traceback.
    "agent_auto_install_missing_deps": False,
    # After a failing run, re-run the same test files against the turn's
    # checkpoint to tell new failures from pre-existing ones (no fix round
    # when everything was already failing before the change).
    "agent_project_tests_baseline": True,
    "agent_project_test_command": "",
    # Static analysis of the lines a turn changed, between the syntax check and
    # the project's tests (src/static_checks.py): ruff --select F,E9 / pyflakes,
    # eslint, go vet — correctness rules only, never style, and only findings on
    # lines the turn added (the checkpoint diff decides). "off" | "names" |
    # "types" ("types" also runs tsc --noEmit and cargo check, which are slower).
    # One bounded fix round; with no tool installed it is "unavailable" and
    # costs no round. The override command gets the changed paths appended.
    "agent_static_analysis": "names",
    "agent_static_analysis_command": "",
    # Independent, tool-less review of the turn's diff (src/auto_review.py):
    # "off", "same" (this chat's model) or a model name on the same endpoint.
    "agent_auto_review": "off",
    "agent_auto_review_timeout_seconds": 180,
    "agent_auto_review_fix_round": True,
    "agent_auto_review_fix_rounds": 1,
    # Large multi-file diffs: instead of one call truncated at MAX_DIFF_CHARS
    # (which silently drops the tail of a big diff from review), the diff is
    # split per file and reviewed in small groups, each within its own budget.
    # Triggers when the diff would be truncated OR touches more than this many
    # files.
    "auto_review_group_threshold_files": 6,
    # off (default): group deterministically (directory/module, a test file
    # with its source, config files together). On: ask the reviewer model
    # once to group by file INDEX (cheap — no paths in the prompt), with a
    # robust parse and a deterministic fallback on any failure.
    "auto_review_group_with_model": False,
    # Hard cap on how many groups are actually reviewed; files in groups
    # beyond the cap are reported as "not reviewed" rather than dropped
    # silently.
    "auto_review_max_groups": 4,
    # Doubt review (src/doubt_review.py): before a non-trivial edit lands on
    # a file `code_graph_risk` scores at or above `agent_doubt_review_min_tier`,
    # a fresh-context, tool-less reviewer (no history, only the task, the
    # file's risk summary and the proposed diff) is asked to find reasons the
    # change is wrong. Advisory by default: the edit still applies and the
    # verdict is appended to the tool result.
    "agent_doubt_review": False,
    "agent_doubt_review_min_tier": "high",
    "agent_doubt_review_max_per_turn": 2,
    "agent_doubt_review_block": False,
    "agent_doubt_review_timeout_seconds": 45,
    "agent_doubt_review_model": "auto",
    # Constrained JSON decoding for the tool-less internal passes that need a
    # JSON answer (today: the diff reviewer). "auto" — when the endpoint is a
    # native Ollama one, the pass sends its JSON Schema in Ollama's `format`
    # and the server masks the logits, so the model cannot emit a token that
    # breaks the schema; a measured 44 % parse rate for the reviewer on a 9B
    # model is what this is for. "off" — no schema is ever sent and every
    # pass falls back to the tolerant text parser it still carries.
    # Never applied to a request that also carries tools (Ollama does not
    # combine `format` with `tools` reliably), so the agent loop is untouched.
    "local_structured_output": "auto",
    # Reply language to use when a conversation settles none of its own
    # (src/reply_language.py). Empty is the old behaviour: say nothing and let
    # the model choose, which is right for an install that does not know its
    # user and wrong for a personal one where every conversation is in the
    # same language -- a short message with no function words got answered in
    # whatever the model felt like. One of es/en/fr/de/pt/it, or empty.
    "reply_language_default": "",
    # Typed choice decisions (src/typed_choice.py): let a tool-less internal
    # pass that needs to pick among a small fixed set of options (currently:
    # the verify_claim tool's optional layer-5 judge, src/tool_execution.py)
    # read the option letters' log-probabilities from ONE constrained
    # forward pass instead of generating a sentence and parsing it. Off by
    # default — the pass keeps its exact current behaviour (no judge for
    # verify_claim) until this is turned on; falls back to the previous
    # behaviour whenever the typed-choice call itself errors.
    "typed_choice_logprobs": False,
    # Typed decisions (src/typed_decision.py): a closed question about a
    # text answered from ONE prefill by reading the next-token probabilities
    # of the allowed answer letters. Advisory only: every caller keeps its
    # rule logic as the first pass (when that is already confident) and as
    # the fallback. Never loads or evicts a model: a model that is not
    # already resident answers "unavailable" unless typed_decisions_may_load.
    "typed_decisions_enabled": True,
    # Hard wall-clock budget for one decide() call (all its fields).
    "typed_decision_timeout_ms": 1500,
    # Optional local native multi-question endpoint; the default keeps the
    # current logprob helper. No remote API, model download or implicit load.
    "typed_decision_provider": "logprobs",
    "typed_decision_ollaya_url": "http://127.0.0.1:11435",
    "typed_decision_ollaya_model": "laya:multilingual",
    # Below this renormalised probability the answer is "unknown".
    "typed_decision_min_confidence": 0.7,
    # Below this total probability on the allowed letters the model wanted
    # to say something else: "unknown".
    "typed_decision_min_mass": 0.5,
    "typed_decisions_may_load": False,
    # Per-caller switches (each also needs typed_decisions_enabled):
    # the web-search freshness check on a chat turn (src/freshness.py),
    # typing entities the second brain left as "other" (src/brain/extract.py),
    # and advisory memory-conflict suggestions (src/memory_conflicts.py).
    "typed_decision_freshness": True,
    "typed_decision_entity_types": True,
    "typed_decision_memory_conflicts": True,
    # Typed decisions at three forks of the agent loop (src/decision_forks.py),
    # each off by default and each writing a receipt into the turn trace:
    # after a failed tool call (retry / change arguments / other tool / stop,
    # injected as an advisory hint); when the top tool-index scores tie (which
    # tied tool to offer first); and in extractive compaction (which old tool
    # results to keep verbatim, the last messages stay pinned).
    "typed_decision_error_fork": False,
    "typed_decision_tool_tie": False,
    # Relative gap to the best lexical score within which two tools tie.
    "typed_decision_tool_tie_tolerance": 0.03,
    "typed_decision_compaction_keep": False,
    # Constrained choice (src/constrained_choice.py): closed-set decisions through a
    # grammar (llama.cpp) or a JSON-schema enum (Ollama), validated parse + one repair
    # elsewhere. Off restores the previous free-text path of each migrated point.
    "constrained_choice_enabled": True,
    # "auto" detects the backend from the URL; "llamacpp" / "ollama" force it; "free" never constrains.
    "constrained_choice_backend": "auto",
    # Models declare the risk of state-changing calls (src/self_declared_risk.py):
    # an optional `security_risk` parameter on those tools; HIGH forces the
    # approval card, nothing ever lowers the gate. The parameter is removed
    # before the tool runs.
    "self_declared_risk": True,
    # Per-model load defaults for Ollama models (Settings → Local models →
    # Options…, src/model_load_options.py): {"<endpoint_id>|<model>":
    # {"num_ctx", "num_gpu", "keep_alive"}}. Applied under explicit
    # per-request overrides on every Ollama request for that model.
    "model_load_options": {},
    # Sampler floor for a native Ollama chat request when the saved per-model
    # options (above) carry neither knob: Ollama's own default (repeat_penalty
    # 1.0, no min_p) let a fresh session degenerate into a repeated token
    # ("0000…") until Ollama itself aborted with "prediction aborted, token
    # repeat limit reached" (HTTP 400 mid-stream) — seen live on a local 27B
    # model. Applied in src.llm_core._with_model_defaults; an explicit saved
    # or per-request value always wins over these.
    "local_repeat_penalty_default": 1.05,
    "local_min_p_default": 0.05,
    # Sampler floor for temperature/top_p/top_k on a LOCAL endpoint (Ollama
    # native or a self-hosted OpenAI-compatible loopback server — llama.cpp's
    # llama-server, vLLM, LM Studio-style). The engines' own defaults
    # (temperature 1.0, top_p 0.95, no top_k) left a local 27B rambling
    # ("But wait… Actually…") for minutes per simple request; measured good
    # values for that model cut a unit of work from ~100s to ~30-60s and
    # removed the rambling. Applied under the SAME precedence as
    # `local_repeat_penalty_default`/`local_min_p_default` above: global
    # default -> per-model `model_load_options[...].extra` -> an explicit
    # per-turn/session override (`/temp`, `/topp`, `/topk`, `gen_overrides`),
    # which always wins. 0 (or empty) means "do not send" for any of the
    # three. Never applied to a remote provider.
    "local_temperature_default": 0.6,
    "local_top_p_default": 0.8,
    "local_top_k_default": 20,
    # Real incident: a 02:00 scheduled skill audit resolved to a 32B model
    # and loaded it into VRAM (37.5 GB) while the owner's main model was
    # mid-task on another engine — an unattended job must never swap what is
    # resident. `src.background_job_guard.should_run_with_model` is the
    # choke point every scheduled/background job calls right before it
    # spends a model call: with this OFF (default), a job that is not
    # user-initiated and would need to LOAD a model that isn't already
    # resident on the local Ollama runner is skipped (logged, not silently
    # dropped) instead of loading it. A user-initiated run (a button click)
    # is never affected by this setting.
    "background_jobs_may_load_models": False,
    # Promises made in WhatsApp chats ("te lo mando el lunes", "me debes la factura") offered to People's Hoard
    # (src/whatsapp_commitments.py). Private chats, so it is opt-in twice: this switch (OFF by default) AND the chats the
    # person names (a chat name, its JID or the phone number), or every one-to-one chat with `_all_chats`. Group chats are
    # never sent; message text goes only to People's tool through the hub, never onto the event bus.
    "whatsapp_commitments_enabled": False,
    "whatsapp_commitments_all_chats": False,
    "whatsapp_commitments_chats": [],
    # Keep the paired WhatsApp bridge running where this Faustus runs: started after a reboot, a crash or a move to a
    # Spark, never on a copy the Hoard Hub moved elsewhere (src/whatsapp_keeper.py). Pressing Stop still stops it.
    "whatsapp_keep_running": True,
    # Gibberish-script guard (src.llm_core._DegenerateStreamGuard): over a
    # sliding window of `local_gibberish_window_chars` streamed characters,
    # abort as degenerate when more than this fraction of alphabetic
    # characters fall outside the Latin script (Spanish/English conversation
    # expected: Latin letters incl. accents, digits, punctuation, emoji).
    # Catches a collapse into pure Cyrillic/CJK runs that never repeats one
    # short unit, so the repeat-based checks above miss it. Never evaluated
    # before the window fills, so a short quoted foreign phrase inside an
    # otherwise-Latin answer cannot trip it.
    "local_gibberish_script_threshold": 0.40,
    "local_gibberish_window_chars": 300,
    # Seconds a streamed answer may go silent once it has started before the
    # call is closed as degenerate (src.llm_core._lines_until_stall). The first
    # line may take as long as the prompt needs. 0 = no cap.
    "llm_stream_idle_timeout_s": 120,
    # Output cap for a self-hosted OpenAI-compatible endpoint that is NOT
    # Ollama (llama.cpp's llama-server, vLLM, LM Studio-style servers —
    # src.llm_core._apply_local_generation_stability) when neither a saved
    # nor a per-turn max_tokens is set. `max_tokens` absent/-1 means
    # "unbounded" on these servers the same way it does on Ollama; seen live
    # on llama-server: an uncapped turn ran 15 minutes for 7800+ tokens.
    "local_openai_max_tokens_default": 8192,
    # Reasoning-token budget sent as a top-level `reasoning_budget` alongside
    # `chat_template_kwargs.enable_thinking: true` for a self-hosted
    # OpenAI-compatible endpoint that is NOT Ollama (src.llm_core, the same
    # `_is_self_hosted_openai_compatible(...) and not _is_local_ollama_target(...)`
    # gate as the sampler floor). llama.cpp's server (recent builds) accepts
    # `reasoning_budget` at the top level; unknown fields are ignored
    # elsewhere, so this is safe to always send when thinking is on. 0
    # (or any non-positive value) omits the field entirely.
    "local_openai_reasoning_budget_default": 4096,
    # "Keep going while there is progress" (src/agent_loop.py, the round-budget
    # check): when the round/cycle budget is hit but recent rounds each made
    # progress (a tool call actually ran, ledger events grew), extend the
    # budget automatically instead of ending the turn — up to the hard
    # ceiling below. Only stops early after `_no_progress_streak` reaches 3
    # consecutive rounds with no progress, and even then ends with a concrete
    # question (question_store), never a bare placeholder.
    "agent_auto_continue_on_progress": True,
    "agent_auto_continue_max_rounds": 200,
    # How many times the empty-round nudge (no text, no tool call) retries
    # before giving up and asking the user a concrete question instead of
    # ending the turn silently. Was hardcoded to 1.
    "agent_empty_round_max_nudges": 8,
    # PENDIENTES 23-09 noche / src/research_streak.py: how many CONSECUTIVE
    # rounds of reading only remote content (web_search/web_fetch, or a bash/
    # powershell call that is just curl/wget/Invoke-WebRequest/git clone),
    # with no file written and no plan/todo update, trigger one gentle
    # nudge asking the model to summarise, decide if it has enough, and
    # either answer or name the one fact still missing. Non-blocking: the
    # model is free to keep reading afterwards. 0 disables it.
    "agent_web_streak_nudge": 8,
    # Rounds a plan step may stay in progress with the plan unchanged before
    # the loop asks the model to close it and move on (0 = off).
    "agent_todo_stall_nudge": 12,
    # ...or this many minutes, whichever comes first (and at least 3 rounds).
    # On a slow local model 12 rounds are close to two hours; seen live, one
    # exam step ate a whole 3-hour turn. 0 = rounds only.
    "agent_todo_stall_minutes": 30,
    # Rounds of tool calls that write nothing, close no plan step and ask the
    # user nothing, whatever the tools, before one note asks for a first
    # version; twice this insists once (src/progress_watch.py). 0 = off.
    "agent_no_progress_rounds": 50,
    # PENDIENTES 23-09 noche / src/tool_index.py: names this instance's tool
    # index collection explicitly (e.g. so two instances keep sharing one on
    # purpose, or to pin a name across a data-dir move). Left empty (the
    # default), the collection name is derived automatically from a stable
    # hash of this instance's own data directory, so different instances
    # (different ports/data dirs) never share one collection by accident.
    "tool_index_collection_suffix": "",
    # BUG-STOP-01: a hard wall-clock ceiling per turn, independent of round
    # count — the backstop for a turn whose rounds are each individually
    # cheap (so the round-budget/progress-gate checks above never trip) but
    # that has still been running for an unreasonable amount of real time
    # (a slow local endpoint, a turn stuck making tiny "progress" forever).
    # Checked at the top of every round; once exceeded the turn ends with a
    # summary of what it did and a concrete question — never silently.
    "agent_turn_max_seconds": 14400,
    # Standing instructions from the repo (AGENTS.md / CLAUDE.md / …) in the
    # system prompt, and the repository map (files + symbols) before the
    # user's message (src/project_instructions.py, src/repo_map.py).
    "agent_project_instructions": True,
    "agent_project_instructions_max_chars": 6000,
    # Instruction files in subdirectories (src/instruction_hierarchy.py): the
    # root file stays in the system prompt, a nested file is delivered once per
    # chat with the first tool result that touches its directory, the closest
    # directory wins, and nested files are covered by the folder approval.
    "agent_instruction_hierarchy": False,
    # Trust-on-first-use for those instruction files (src/workspace_trust.py).
    # AGENTS.md travels with a clone and lands in the SYSTEM prompt, so an
    # unapproved folder gets a neutral note naming the files instead of their
    # text. "off" = today's behaviour, the file is always injected. "ask"
    # (default) auto-trusts a folder Faustus has already checkpointed — linking
    # a folder must stay cheap — and holds back the rest until approved.
    # "strict" auto-trusts nothing. A failure anywhere in the machinery falls
    # back to injecting the block: blanking the user's own rules is worse than a
    # missed check.
    "agent_workspace_trust": "ask",
    # Portable continuity record (src/continuity_checkpoint.py): the latest
    # request, its constraints and every authorization with the structured
    # proof it rests on. "record" keeps it (default, prompt unchanged);
    # "annotate" also labels consent-looking prose inside an old summary as
    # narrative; "off" keeps nothing. Prose never grants anything in any mode.
    "agent_continuity_checkpoint": "record",
    # Off by default: when on, a chat-session approval recorded by THIS
    # installation for THIS chat keeps applying even if the stored messages no
    # longer carry the approval event (for example a client that resends the
    # conversation without metadata). Revocable per chat.
    "agent_continuity_carry_session_grant": False,
    # The agent's shell in the Docker sandbox (src/sandbox_exec.py), and what
    # happens when the container cannot serve this host. On native Windows the
    # host always runs it (Git Bash / PowerShell / the project's Python) — a
    # Linux image cannot verify a Windows project. `auto` does the same on
    # POSIX when the daemon does not answer. `strict` refuses on POSIX only.
    "agent_sandbox_execution": False,
    "agent_sandbox_mode": "auto",
    # A persistent, per-session container (src/sandbox_provider.py) instead
    # of one --rm container per call. Off by default.
    "agent_sandbox_persistent_session": False,
    # What the next command does when that session's container is found
    # missing (removed outside Faustus, e.g. `docker rm`): recreate_empty =
    # fresh, empty sandbox, and the result says what was lost; fail = refuse.
    "sandbox_missing_policy": "recreate_empty",
    "agent_repo_map": True,
    "agent_repo_map_tokens": 1500,
    # An un-ranged read_file on a file too big to return whole (src/read_plan.py):
    # instead of the first 20000 characters and nothing else, answer with the
    # line count, the symbol index with line numbers (the same extraction the
    # repo map uses), the first ~80 lines, and the literal call that fetches any
    # other range. Off = the old blind cut off the top. A read that already
    # carries offset/limit is never touched either way.
    "agent_read_outline": True,
    # Share of the model's context window one un-ranged read may occupy. The cap
    # only ever comes DOWN from MAX_READ_CHARS: 20000 characters is a third of an
    # 8k window, so on a small model one unasked-for read evicts the user's own
    # message on the next trim. An unproven window keeps the full ceiling.
    "agent_read_window_fraction": 0.25,
    # Learned memory (src/memory_engine.py): the rules and memories the store
    # scored from turn outcomes, packed into the prompt beside the skills
    # block. Off = nothing is injected and no outcome is attributed; the store
    # keeps whatever it already learned.
    "agent_learned_memory": True,
    "agent_learned_memory_chars": 1800,
    # Job B: the hard cap the injected memory block (memory_engine.pack_detail)
    # never exceeds, regardless of agent_learned_memory_chars — items are
    # dropped whole in priority order rather than truncated mid-item.
    "memory_block_max_chars": 6000,
    # Job A: build the memory block once per session and reuse it for the
    # rest of that session, instead of rebuilding it every turn. Off = the
    # old per-turn rebuild. Invalidated when the session is reopened, when
    # memory is written, or explicitly (memory_engine.invalidate_snapshot).
    "memory_snapshot_per_session": True,
    # Contradiction tracking (src/memory_conflicts.py): when a NEW memory
    # disagrees with an EXISTING active one ("uses Python" vs "uses Rust"),
    # record it as an open conflict instead of silently keeping both active
    # forever. Off = detection never runs on write, and the ranking penalty/
    # marker in public_item() never applies; conflicts already recorded stay
    # readable and resolvable either way.
    "memory_conflict_detection": True,
    # Time on memories (src/brain/temporal.py). Parse: read "since March",
    # "hasta 2025", "ya no" in a new memory and fill its validity window.
    # Supersede: when a newer memory says the same subject has a different
    # value ("works at B" after "works at A"), close the old one's window
    # instead of leaving an open contradiction — both stay, at different times.
    "memory_temporal_parse": True,
    "memory_temporal_supersede": True,
    # Facts with a lease (src/memory_leases.py): a personal memory about a
    # moment (where they live, who they work for, what they are doing) is
    # only current for a while. Past its lease it is still told to the model,
    # marked "as of <date>, may be outdated", and waits on the Memory screen
    # to be renewed or forgotten; a newer fact of the same kind closes it.
    # `memory_lease_days` overrides the days by kind (0 = no lease), e.g.
    # {"location": 14, "job": 0}. Defaults: location 30, status 30, project
    # 90, job 365, preference none. Off = nothing gets a lease or is marked.
    "memory_leases_enabled": True,
    "memory_lease_days": {},
    "memory_lease_review_window_days": 7,
    # The second brain (src/brain/): a markdown vault Faustus owns, typed
    # entities with time, and entity pages kept by the utility model.
    # Off = no sync, no extraction; the files and brain.db stay on disk.
    "brain_enabled": True,
    # Where the vault lives. Empty = DATA_DIR/brain/vault/<owner>.
    "brain_vault_dir": "",
    # Seconds between background vault syncs (DB -> files, edited files -> DB).
    "brain_vault_sync_seconds": 120,
    # A sync that finds more than this fraction of mirrored notes gone at once
    # refuses to act on the deletions (a moved folder is not a decision).
    "brain_vault_delete_guard_ratio": 0.3,
    # Entities: deterministic extraction on every memory; the LLM pass runs in
    # the background with the utility model and only keeps names it can find
    # in the source text.
    "brain_entity_extraction": True,
    "brain_llm_extraction": True,
    "brain_llm_extraction_batch": 12,
    # Entity wiki pages rewritten by the utility model when their facts change.
    "brain_wiki_summaries": True,
    # Offer entity cards and vault notes to the Context Engine as a source.
    "brain_context_source": True,
    # Where the brain's reads are answered: "local" (today), "shadow" (local
    # answers, the same read is also asked to Mopple and compared in
    # data/brain/mopple-shadow.jsonl) or "mopple" (central ranking of
    # vault searches, with live note text). See src/brain/mopple_shadow.py.
    "brain_backend": "local",
    # The same three values for document search and memory recall: "shadow"
    # answers locally and compares the same read against Mopple in
    # data/brain/mopple-shadow-<lane>.jsonl. See src/knowledge_shadow.py.
    # "mopple" ranks memories and scoped document passages centrally.
    "rag_backend": "local",
    "memory_backend": "local",
    # The same three values for the project concepts (src/project_concepts.py,
    # the per-project context the turn injects): see src/context_shadow.py.
    "context_backend": "local",
    # All four lanes share the real read policy
    # (src/mopple_read.py): the deadline of that read (clamped 100-5000 ms;
    # past it the local read answers), and the circuit breaker (opens after
    # this many failures in a row, retries after this many seconds).
    "mopple_read_timeout_ms": 800,
    "mopple_read_breaker_failures": 3,
    "mopple_read_breaker_cooldown_s": 60,
    # How the brain names the owner's own entity (the "yo"/"the user" node).
    # Empty = "Yo". Set it and a person node with that name folds into it.
    "owner_display_name": "",
    # Specialist experts (services/experts.py): a local agent with its own
    # corpus — a rubric, the user's own PDFs on disk, and citations that
    # resolve back to the page they came from. Off = no expert block is
    # injected; the experts, their corpora and their indexes stay on disk.
    "agent_experts": True,
    "agent_expert_context_chars": 2500,
    # Model tournament (src/tournament.py): the same prompt to N models blind
    # and in parallel, then rounds where each one sees all the previous answers
    # anonymised and weaves the complementary parts into a hybrid, then a
    # judged ranking. Off = /api/tournament refuses to START a run; everything
    # already recorded stays readable.
    "agent_tournament": True,
    "agent_tournament_max_models": 4,
    # Council (src/council/): a durable room where 2-8 models think, object and
    # review the same matter, and exactly one of them owns each file and each
    # effect. Default OFF, unlike the rest of this block, and deliberately: a
    # council multiplies one request by several models across several rounds,
    # and in `collaborate`/`pair` it also works on claimed files. Enabled by
    # default. Explicitly switching it off suspends execution while keeping
    # all existing rooms, transcripts, decisions and evidence readable.
    "agent_council": True,
    # State Mirror (src/state_mirror/): the read model of what is true right
    # now -- one row per project, service, model, run and artifact, and every
    # field carrying WHEN it was observed, by WHICH source and how strongly it
    # is known. Default OFF, like the council above, and for the neighbouring
    # reason: the sweep re-probes this machine on a timer and a refresh probes
    # it on demand, and work nobody asked for at that moment is a cost the
    # operator should switch on knowingly. Off = no sweep runs and no refresh
    # is performed, so nothing probes the machine, and /api/state/refresh and
    # /reconcile refuse and say so; every READ keeps answering, because
    # turning the mirror off is a decision about what may COST the machine and
    # never an instruction to hide what was already observed. A value shown
    # with its age on it is worth more than a blank panel.
    "agent_state_mirror": False,
    # How often that sweep looks for fields aged past their TTL and observes
    # them again. Only read while the switch above is on. A longer interval
    # means a service that died is noticed later, not that it is noticed less.
    "agent_state_mirror_sweep_seconds": 30,
    # Universal Delta Engine (src/delta_engine/): what changed between two
    # revisions, which of it was asked for, which of it was collateral, and
    # what could not be compared at all. Default OFF like the two above, and
    # for a reason of its own: a comparison READS both ends — it re-parses a
    # tree, re-reads a checkpoint, and on a large repository that is real work
    # nobody asked for at that moment. Off = /api/deltas refuses to compile an
    # intent or run a comparison and says so, while every read of a delta
    # already stored keeps answering: a conclusion recorded honestly stays
    # readable, because switching the engine off is a decision about what may
    # cost the machine and never an instruction to hide what was concluded.
    "agent_delta_engine": False,
    # The ceiling on how much of one side of a comparison is read into memory.
    # Past it the adapter stops and the delta says so in `coverage.excluded`
    # instead of reporting a difference it did not look for — a truncated
    # comparison that claims completeness is the failure this whole subsystem
    # exists to prevent, so it is declared and never silent.
    "agent_delta_engine_max_bytes": 8_000_000,
    # How many elements (files, symbols, nodes, fields) one comparison aligns
    # before it stops and declares the rest uncompared. A rename across a
    # thousand files is a real request; a delta that quietly compares the
    # first two hundred of them is not an answer to it.
    "agent_delta_engine_max_elements": 5000,
    # Greedy Completion Engine (src/completion_engine/): how far a turn pushes
    # past the literal request, and the account of what it added. The mode
    # itself has existed since the agent profiles landed — literal,
    # professional, greedy, maximalist — and until now it was a sentence in a
    # worker's preamble that nothing read. This switch is what makes it real.
    # Default OFF, and unlike the two above the reason is not cost: it is that
    # this changes what a turn DOES, and a switch that changes behaviour has to
    # be turned on by someone who meant to. Off = the engine still computes its
    # decision in shadow if the setting below says so, and nothing else.
    "agent_completion_engine": False,
    # Shadow mode: compute the completion decision, record what it WOULD have
    # done, and change nothing the model or the user sees. The same measurement
    # `agent_context_engine_shadow` exists for, and for the same reason: this
    # is the evidence that justifies turning the switch above on, and without
    # it the choice is between an unmeasured change and no change at all.
    "agent_completion_engine_shadow": True,
    # The share of a turn's budget held back for verifying what it did. Never
    # spendable on extra work, in any mode — depth is negotiable, evidence is
    # not. Lowering this does not buy more improvements; it buys less proof
    # that the improvements were safe.
    "agent_completion_verification_reserve": 0.15,
    # How many rounds of discovering-and-executing improvements one turn may
    # run past core. A ceiling on the loop itself, independent of budget: a
    # cheap improvement that spawns another cheap improvement forever is a
    # convergence failure, not a bargain.
    "agent_completion_max_bonus_rounds": 3,
    # Modo Enséñame (src/teach_mode/): record semantic tool events and compile
    # them into reviewable procedures. Off prevents capture/compilation and
    # lifecycle mutations; existing demonstrations remain readable.
    "agent_teach_mode": False,
    # The family's central memory as an agent source (src/family_memory.py): the
    # `family_memory_search` tool, offered while this is on AND the Hub and the
    # memory app answer (a cached probe). Off hides the tool everywhere.
    "agent_family_memory": True,
    # Project concepts (src/project_concepts.py): automatic injection of a
    # semantic-search result over the project's own concept graph into
    # context at the start of a turn. Off by default -- the agent can always
    # call concepts_understand itself; this only makes it automatic.
    "agent_project_concepts_inject": False,
    "agent_project_concepts_inject_k": 4,
    # Immune System (src/immune_system/): health verdicts, incident
    # containment and governed repair promotion. Off prevents new assessments
    # and repairs; recorded health remains readable by diagnostics.
    "agent_immune_system": False,
    # Workflow evaluations (src/workflows/evaluation.py): let a `judge` scorer
    # ask a model to grade a workflow's output against written criteria. Off:
    # every other scorer is deterministic, and a judge scorer reports itself
    # unavailable (and the case fails) instead of passing on nothing.
    "workflow_eval_model_judge": False,
    # Branching Futures (src/branching_futures/): isolated alternatives with a
    # shared base snapshot. Off prevents new futures/results/commits; history
    # remains inspectable.
    "agent_branching_futures": False,
    # Provenance graph (src/provenance_graph.py): the 2D audit view over the
    # memory and the workspace, built ONLY from declared edges — a dependency
    # the user wrote, an evidence span, a checkpoint diff, a citation that
    # resolves to a page, a literally verified text overlap. Off = the
    # /api/provenance reads answer with enabled:false and the page hides; the
    # records themselves are untouched, since the graph only ever reads them.
    "agent_provenance_graph": True,
    # Hard node budget for one graph. Past it the build stops and says
    # truncated — an illegible blob is worse than a partial answer.
    "agent_provenance_max_nodes": 2000,
    # Imported history (src/history_import.py): a ChatGPT / Claude / LM Studio
    # / Codex / Faustus export normalised into DATA_DIR/history.db and searched in two
    # tiers. Off = the /api/history reads answer with enabled:false and the
    # page hides; nothing already imported is touched, since turning the
    # switch off is a visibility decision, not a delete.
    "agent_history_import": True,
    # "@" file mentions from the composer (src/file_mentions.py): the paths the
    # user picked are re-resolved server-side and handed to the model, and small
    # mentioned files ride along inline so it does not spend a round on
    # read_file. 0 inline chars = list the paths only.
    "agent_file_mentions": True,
    "agent_file_mention_inline_chars": 6000,
    # `path:line` references pasted into the message (src/code_refs.py):
    # tracebacks, pytest failures and Node stacks already name the file AND
    # the line, so the lines around each frame ride along with the turn and
    # the model does not spend two rounds of grep + read_file rediscovering
    # what the paste said. 0 chars = list the frames only.
    "agent_code_refs": True,
    "agent_code_ref_chars": 4000,
    # ── Context Engine (src/context_engine/) ──
    # The compiler that decides what a model is told: one ContextPacket per
    # call, with a manifest, omissions and a budget, instead of nine subsystems
    # each concatenating their own block. Off by default and deliberately so —
    # the engine replaces the hot path, and a replacement nobody measured is
    # how a working prompt becomes a mystery. Turn on shadow first.
    "agent_context_engine": False,
    # Shadow mode (Phase 0/1): compile the packet, do NOT deliver it, and
    # record what the difference would have been against the prompt the app
    # really sent. Costs one compilation per turn and changes nothing the model
    # sees; this is the measurement that justifies flipping the switch above.
    "agent_context_engine_shadow": False,
    # Wall clock for the whole retrieval stage, not one source's share of it —
    # the sources run concurrently, so this is what a turn pays when the
    # slowest store is wedged. A voice turn gets half: nine seconds of silence
    # has already failed as a conversation whatever it eventually says.
    "agent_context_timeout_ms": 2000,
    # How long a row lives in the Context Ledger (context_packets: tokens,
    # section split and omission counts per packet, never content). Maintenance
    # prunes past this. Raise it to audit further back, at a few KB per turn.
    "agent_context_ledger_days": 30,
    "agent_context_maintenance_seconds": 300,
    # Queued project links are consumed quickly while the machine is idle.
    "agent_project_context_index_seconds": 15,
    # Entries in the L1 working set (src/context_engine/cache.py): manifests,
    # token counts and candidate lists kept per owner+project scope. Everything
    # in it is derived, so losing it costs latency and nothing else.
    "agent_context_cache_entries": 512,
    # Tails an edit/regenerate would otherwise delete, kept aside so they can
    # be put back (src/chat_versions.py, /versions).
    "chat_versions": True,
    "chat_versions_keep": 10,
    "chat_versions_keep_hours": 168,
    # Per-model scorecard of agent turns (src/scorecard.py, /scorecard).
    "agent_scorecard": True,
    # Default spec for GET /api/agent-runs/{run_id}/gate (src/trajectory_gate.py)
    # when the caller supplies none. Empty -> the module's own built-in
    # DEFAULT_SPEC is used instead.
    "trajectory_gate_default_spec": {},
    # Built-in MCP servers speak JSON-RPC on stdout; a stray print() from app
    # code in the same process corrupts that stream. The guard (src/stdio_guard.py)
    # sends stdout writes to stderr while a stdio session is live. Off = no guard.
    "agent_mcp_stdio_guard": True,
    # What a stdio MCP subprocess inherits (src/mcp_manager.py). A third-party
    # server used to get the whole process environment — every provider API key
    # and the internal loopback token. On, a NEWLY added server gets only the
    # structural variables (PATH, HOME/USERPROFILE, TEMP, SYSTEMROOT/COMSPEC,
    # LANG) plus its own declared env. This governs the DEFAULT FOR NEW SERVERS
    # ONLY: every server already configured keeps `inherit_env: true` and is
    # untouched, because a server that silently loses the variable it was
    # reading is a break the user cannot debug.
    "agent_mcp_min_env": True,
    # What an EXTERNAL agent CLI inherits (src/agent_runners.py, SEC-1/B-008).
    # It used to be the whole process environment: every provider key, cloud
    # credential and repository token the operator had exported went to a
    # third-party binary. Now it gets the structural variables plus what its
    # own row declares it reads. `agent_env_allow` is the explicit grant — a
    # comma-separated list of variable names every runner may additionally
    # read ("GITHUB_TOKEN, MY_VENDOR_KEY"). `agent_env_inherit_all` is the
    # escape hatch: the old behaviour, one setting, logged on every run that
    # uses it. Faustus's own internal token is withheld either way.
    "agent_env_allow": "",
    "agent_env_inherit_all": False,
    # Detached runs: on-disk replay log (survives restarts) and the task
    # queue — local endpoints share one lane, N runs at a time (1 = one GPU,
    # one generation); 0 = unlimited. API endpoints queue only when their
    # concurrency is > 0.
    "agent_runs_persist": True,
    "agent_runs_keep_hours": 48,
    # Effect outbox (H03): write-ahead record of effects that cannot be
    # repeated (mail, messaging, webhooks, third-party writes). Off restores
    # the transports' previous behaviour.
    "agent_effect_outbox": True,
    # Execution ledger (H08): causal, append-only record of calls, attempts,
    # results and approvals per run, independent of the visual replay.
    "agent_exec_ledger": True,
    # Agent mailbox (#235): messages between agents/chats. Off refuses every send
    # (the sender is told); the cap is the wakes an urgent message may cause per
    # recipient chat per hour (0 = an urgent message never starts a turn).
    "agent_mailbox": True,
    "agent_mailbox_wakes_per_hour": 6,
    "agent_queue_local_concurrency": 1,
    "agent_queue_api_concurrency": 0,
    "agent_queue_sparks_concurrency": 8,
    # delegate_agents: add a reviewer worker after the others by default.
    "agent_subagent_reviewer": False,
    # delegate_agents control board: watchdog heartbeat period (s), the idle /
    # loop threshold after which a worker counts as stalled (s), the
    # deterministic supervisor (nudge once, then stop) and how many workers
    # may run at the same time on one GPU (the rest wait, "queued").
    "agent_subagent_tick_seconds": 5,
    "agent_subagent_stall_seconds": 120,
    "agent_subagent_supervisor": False,
    "agent_subagent_max_parallel": 2,
    # Wide fan-outs: tasks per delegate_agents call, the lane for workers on
    # a hosted API (they do not take the GPU slot), model tiers a task can
    # name instead of a model, and an enforced model list (empty = any).
    "agent_subagent_max_parallel_api": 16,
    "agent_subagent_max_tasks": 0,
    "agent_subagent_tier_local": "",
    "agent_subagent_tier_fast": "",
    "agent_subagent_tier_mid": "",
    "agent_subagent_tier_frontier": "",
    "agent_subagent_allowed_models": "",
    # Named delegation routes (src/delegation_routes.py): the coordinator picks one
    # per worker by name; only names and descriptions reach the model.
    "agent_subagent_routes": [],
    "agent_subagent_route_default": "",
    # Keyed dispatch: file writes on disjoint paths run side by side with the
    # round's other independent calls (src/agent_loop.py).
    "agent_parallel_writes": True,
    # Resource claims (src/resource_claims.py): every file call takes read or
    # write claims before it runs, so a call that touches what another run is
    # writing waits for it. off | files | files_and_external (also MCP servers
    # and named processes). A call waits at most agent_resource_claim_wait_s
    # seconds and is then refused, not started.
    "agent_resource_claims": "files",
    "agent_resource_claim_wait_s": 120,
    # A guarded preview/apply refuses when the file's size or mtime changed
    # after the preview was read, not only when its bytes did.
    "agent_external_writer_check": True,
    # How many generations of workers one turn may produce
    # (src/subagent_permissions.py). 1 = the coordinator's workers may not
    # delegate again. Registered here so the ceiling is visible in Settings:
    # a limit nobody can see is one nobody knows they are relying on.
    "agent_subagent_depth": 1,
    # TASK-06: the four autonomy-budget ceilings (src/autonomy_budget.py)
    # that had no settings-backed value yet and rode on fixed module
    # constants instead — registered here the same way agent_subagent_depth
    # was, so a person can see and change them before they run out mid-turn.
    # `resolve_budget` still treats 0 as "unlimited" (the shared convention)
    # and multiplies whatever is set here by the chosen preset.
    "agent_autonomy_max_active_seconds": 0,
    "agent_autonomy_max_subagents": 0,
    "agent_autonomy_max_remote_spend": 0,
    # Per-turn ceiling in US dollars on paid endpoints; replaces the
    # remote-spend ceiling above when set (0 = use that one).
    "agent_turn_max_cost_usd": 0,
    "agent_autonomy_max_memory_mb": 0,
    # A31: run-wide token ceiling enforced by src/budget_account.py before a
    # worker/reviewer/judge is launched (reservations rejected up front, not
    # after the fact). 0 = no ceiling — the ledger still tracks reserved vs.
    # consumed tokens per run, it just never refuses a reservation for it.
    "agent_budget_tokens_per_run": 0,
    # Every model call a turn makes outside the main stream (advisor, typed
    # decisions, grounding retries, research extraction, memory upkeep, ...) is
    # booked per attempt under a purpose (src/turn_spend.py). "record" books it
    # and charges the turn's ledger; "enforce" also refuses a call once the
    # turn is over budget; "off" books nothing.
    "agent_turn_spend": "record",
    # Daily hard cap on spend with PAID remote providers (src/spend_cap.py).
    # On by default: once today's paid spend reaches either limit, new paid
    # calls are refused with a typed error until local midnight. Local models
    # are never counted. 0 turns that one limit off.
    "paid_spend_cap_enabled": True,
    "paid_spend_cap_daily_usd": 5.0,
    "paid_spend_cap_daily_tokens": 2_000_000,
    # R3 (Reach wave): src/fanout/ -- how many fan-out candidates (each its
    # own worker in its own isolated alternative) run their worker at the
    # same time. Two big LOCAL models rarely fit one card's VRAM at once, so
    # the runner additionally serialises candidates that look local to it
    # regardless of this ceiling (src/fanout/runner.py's own local lane).
    "agent_fanout_max_parallel": 2,
    # Comma-separated extra models fanout_run's default candidate list
    # offers alongside the chat's own model and the worker/dispatch models
    # already configured (src.fanout.plan.from_settings_default_candidates).
    # Empty by default -- nothing invented that was never configured here.
    "agent_fanout_model_pool": "",
    # A29: src/loop_breaker.py's deterministic escalation ladder — N identical
    # (tool, args, result) calls in a row nudge, another M block that tool,
    # another K stop the turn with stop_reason "non_progressing_loop". Not
    # yet wired into src/agent_loop.py's turn loop (see T7_wiring.md); the
    # module and these settings exist so the policy is independently
    # testable ahead of that wiring.
    "agent_loop_breaker_nudge_after": 3,
    "agent_loop_breaker_block_after": 6,
    "agent_loop_breaker_stop_after": 40,
    # Cycle (oscillation) detection inside the same LoopPolicy: a weak local
    # model rarely repeats the IDENTICAL call three times running (the
    # streak above), but it does oscillate — read A, read B, read A, read
    # B... — which never trips an exact-repeat streak since no two
    # consecutive calls are identical. This watches the same bounded call
    # history for a short repeating period (2-4 calls) and escalates
    # through the same nudge/block/stop ladder, counted separately from the
    # exact-repeat streak so neither resets the other.
    "agent_loop_breaker_cycle_detection": True,
    "agent_loop_breaker_cycle_min_repeats_p2": 3,
    "agent_loop_breaker_cycle_min_repeats_long": 2,
    # StuckWatch (src/loop_breaker.py): three more ways a turn gets stuck that
    # never look like a repeated call. Each limit is a count; 0 switches that
    # detector off. Monologue: this many assistant rounds in a row that said
    # something and called no tool while the loop held the turn open -> the
    # advisor / a note asks it to act or finish; the second time -> stop.
    # Context: this many consecutive "request too long" provider errors -> stop
    # with a clear message (the first one compacts harder and redoes the round).
    # Failed path: the same tool + arguments returning an error this many
    # times closes that path (the next identical attempt is refused unrun).
    "agent_loop_breaker_monologue_rounds": 6,
    "agent_loop_breaker_context_error_limit": 2,
    "agent_loop_breaker_failed_path_limit": 3,
    # H4: src/rewrite_policy.py — discourages repeated whole-file `write_file`
    # rewrites of the same existing, non-trivial file within one turn ("off"
    # disables it entirely). From the require_edit-th qualifying rewrite the
    # integrator's write_file refuses and points at edit_file/apply_patch;
    # from the block-th it refuses harder and the harness round injects a
    # "read the file and the diff first" instruction. Wired through
    # agent_loop turn_options → tool_execution ctx → WriteFileTool.
    "agent_rewrite_policy": "require_edit",
    "agent_rewrite_policy_require_edit_after": 2,
    "agent_rewrite_policy_block_after": 4,
    "agent_rewrite_policy_min_lines": 150,
    # H5: src/test_debt.py — a test seen as pre_existing/exempt (project_tests
    # baseline comparison) for this many TURNS becomes "overdue" and surfaces
    # as a high-priority todo until fixed or dismissed with a reason
    # (recorded after project_tests, merged into the continue-turn todos).
    "agent_test_debt": True,
    "agent_test_debt_turns": 3,
    # P1: src/plan_tracker.py — parse a large plan attachment (=== File/ZIP:
    # ... === inlined after the user's own text) once, persist it and its
    # per-task state under DATA_DIR/plan_tracker, and hand back a short
    # system brief plus only the current task instead of reinjecting the
    # whole body every chat (Silhouettes project: a 172 KB plan reinjected
    # across 6+ chats with no state between them).
    "agent_plan_tracker": True,
    "agent_plan_tracker_min_chars": 3000,
    "agent_plan_tracker_task_chars": 6000,
    # A plan typed or pasted in the message (no attachment) is imported when it
    # is a real task list at least this long (0 = never import pasted text);
    # an explicit execute request ("ejecuta este plan") needs no minimum.
    "agent_plan_tracker_paste_min_chars": 600,
    # Contract criteria (src/contract_criteria.py, task #1127): the normative
    # sentences of a long task message (must/never/only/exactly/at most...,
    # limits with units, error codes and formats in backticks; English and
    # Spanish) become one criterion each (one per subject: "`put`, `get` and
    # `compact` stream" is three), persisted beside the plan tracker. The
    # model links each one to a tool call of the turn with `criteria_check`;
    # the harness accepts the link only when that call ran after the last
    # change and its output shows the criterion. The completion audit keeps
    # its generic text and appends the open ones (paged by priority, sections
    # in turn), one `contract_gap` extra round follows if any stay open (unattended
    # only), and `harness_summary.criteria` plus the completion gate reason
    # `criteria_unverified` report the rest. Never asks, never blocks.
    #   off        nothing changes;
    #   unattended extract, audit and gap round on unattended runs (default);
    #   always     also extract and report on attended turns (no extra round).
    "agent_contract_criteria": "unattended",
    # Safety cap on criteria per message (10-1000), against pathological input
    # only: every criterion up to it stays in the book and counts toward the
    # gate; what the model is shown is paged within fixed budgets instead.
    # Past the cap, limits, error codes and formats are kept first and the
    # rest is counted as dropped.
    "agent_contract_criteria_max": 500,
    # Messages shorter than this (typed text plus text attachments) are never
    # read as a contract.
    "agent_contract_criteria_min_chars": 1500,
    # Extra rounds (cause `contract_gap`) when criteria stay open after the
    # completion audit; 0 = report only, at most 3.
    "agent_contract_criteria_extra_rounds": 1,
    # On: a link is accepted only if the call ran after the last change and its
    # OUTPUT shows the criterion's subject and terms (a limit as a measurement
    # in its unit, not bare digits). Off: the call must exist. Either way a
    # bare echo/printf/Write-Output is never evidence.
    "agent_contract_criteria_strict_evidence": True,
    # Experimental, OFF by default: when on, the runtime also links
    # requirements by itself from fresh runs (see CriteriaBook.auto_link); the
    # model's own criteria_check links still win. On a real 133-requirement
    # run most of what it proved was not demonstrated, so it is opt-in.
    "agent_contract_criteria_auto_link": False,
    # Keep working INSIDE the turn while the tracked plan has open tasks: when
    # the model ends a round without a tool call (or asks "continue?"), the
    # runtime sends it on to the next task instead of ending the turn, up to
    # this many continuations per turn. Stops with a concrete question after 3
    # continuations that close no task, on loop-breaker recovery, or at the cap.
    "agent_plan_autocontinue": True,
    "agent_plan_autocontinue_max": 40,
    # Typed goals of a plan task (`test_passes:` / `http_ok:` lines in the plan,
    # src/plan_goals.py): plan_done runs them and does not seal the task while
    # one fails. Each goal is bounded by the timeout below (10-600 s).
    "agent_plan_goals": True,
    "agent_plan_goal_timeout_seconds": 120,
    # Shell commands whose target (script, package.json, compose file, test path)
    # lives in one subfolder run from that folder; several candidates are listed
    # instead of running (src/command_preflight.py).
    "shell_preflight_enabled": True,
    # Lessons the agent learns are stored as proposals and injected only once the
    # user approves them; a proposal is offered only after a turn with at least
    # this many tool calls (src/instincts.py).
    "instincts_require_approval": True,
    "instincts_offer_min_tool_calls": 8,
    # Short hints appended to a tool result (never to the prompt prefix): a
    # re-scan after a search, repeated same-shape edits, shell find|wc pipelines.
    "agent_advisory_guards": True,
    # Period budget (src/period_budget.py): a pace line over a day or week per
    # provider; targets is JSON {provider: {"usd": x, "tokens": n}} (a bare
    # number is dollars; keys are a host, a provider kind or "*"). 0/{} = off.
    "budget_period_window": "week",
    "budget_period_targets": "{}",
    "budget_period_band_pct": 10,
    "budget_period_min_workers": 0,
    # Seconds per day the local generation slot may be held by unattended work.
    "budget_gpu_daily_seconds": 0,
    # Unattended work (dispatch, night shift, scheduled tasks) waits while a chat
    # turn is live.
    "budget_backoff_when_interactive": True,
    # After this many consecutive failed unattended runs new starts pause and a
    # notification goes out; the breaker closes by itself after the cooldown.
    "unattended_failure_breaker": 5,
    "unattended_breaker_cooldown_min": 30,
    # The same request of an app, a task or a job failing the same way this many
    # times in a row stops: it waits longer each time and says so once
    # (src/stalled_requests.py). 0 = off.
    "stalled_request_after": 3,
    # Cooldown for a provider endpoint after a 429 without Retry-After.
    "provider_cooldown_default_min": 15,
    # Dispatched jobs are linted for named files, an exact verify command and a
    # single outcome: off | warn | enforce (src/dispatch_spec_lint.py).
    "dispatch_spec_lint": "warn",
    # Chat mode for conversations that have not chosen one (/mode lean|normal):
    # lean drops the skills index, repo map, instincts and MCP/plugin tools; the
    # resolved prompt-shaping settings are pinned per chat (src/chat_mode.py).
    "agent_default_chat_mode": "normal",
    # Model the workers run on ("" = the coordinator's). Two different models
    # generate at the same time on Ollama; two requests to one model queue on
    # its single slot — pin the worker model to the other card (Local models →
    # Options → main_gpu) and the coordinator and its workers overlap.
    "agent_subagent_worker_model": "",
    # Workers dispatched from OUTSIDE the app (Fable / Claude Desktop through
    # POST /api/dispatch): which endpoint and model they run on. Empty = the
    # utility model, then the default chat model.
    "dispatch_endpoint_id": "",
    "dispatch_model": "",
    # A dispatched job's fix loop stops when its rounds stop producing change
    # (src/convergence.py): `fix_rounds` becomes a MAXIMUM instead of an exact
    # count, and a caller may ask for more of them because the loop ends itself.
    # Off = exactly today's fixed counter (and a maximum of 2 fix rounds).
    "agent_fix_round_convergence": True,
    # A fix round CONTINUES the worker that made the change instead of building
    # a new one from the task plus the failure text (src/dispatch.py). Re-deriving
    # context the first worker already had is the expensive half of a fix round.
    # Off = today's fresh worker every time.
    "agent_fixer_resume": True,
    # Read each worker's OWN output for a state while it runs (rule packs in
    # src/output_rules.py): rate_limited, waiting_for_input, stuck, auth_error,
    # disk_full, oom. The state and the literal that proves it appear in that
    # worker's `progress` entry — a worker in one of them is REPORTED, never
    # killed for it. Off = `progress` carries exactly what it carried before.
    "agent_worker_state_detection": True,
    # Live board: GET /api/dispatch/{id}/events?stream=1 answers as an SSE
    # stream (one event as it happens, a heartbeat every 15 s, a final `end`
    # with the verdict) so the Workers page fills in while a job runs instead
    # of when it ends. Off = that URL answers the same JSON it always did, and
    # the page polls every 3 s as before.
    "agent_dispatch_sse": True,
    # The `prove` step (src/prove.py): a finished dispatched job carries a
    # canonical proof packet — verdict (proved / partial / unproved /
    # contradicted), confidence, and a NAMED list of every reason the
    # confidence is not 1. `unproved` is its own value: no verification runner
    # and nothing observable changed, which is honest, not a failure.
    # Off = the job payload and the verdict line are exactly what they were.
    "agent_dispatch_prove": True,
    # Order ONE dispatched job's tasks by the impact score its project's
    # objectives graph already computes (services/objectives.py), highest
    # first, when the job is sequential. A task that names no objective keeps
    # its place. This is not a scheduler: nothing is ordered across jobs.
    # Off = the tasks run in the order they were written.
    "agent_objective_ordering": True,
    # At startup, look for records that stopped being written at the same
    # instant around the last boot (src/crash_recovery.py) — which is what a
    # power cut leaves behind — and mark those jobs `interrupted` with the
    # reason. It produces a PLAN that re-pins each job's own model and
    # parameters and resumes nothing by itself. Without a boot time from the
    # platform it does nothing at all. Off = no scan.
    "agent_crash_recovery": True,
    # An honest health score on /api/system/usage (src/health.py): a component
    # nothing reported contributes 0 and says "no data source yet", so a
    # machine nothing has been collected from scores near zero instead of
    # looking healthy by default — absence of signal is not absence of
    # problem. Off = the endpoint and the panel answer exactly as before.
    "agent_health_score": True,
    # Let a dispatched task name an agent Faustus did not write as its worker
    # (src/agent_runners.py, src/external_worker.py): Claude Code, OpenCode,
    # Qwen Code — whatever `ollama launch` knows and this machine has. It runs
    # inside the same harness (checkpoint, diff, verification, proof), but
    # Faustus's command guard CANNOT see inside another agent's own shell, so
    # every job that uses one carries `external_agent_unguarded` in its proof.
    # OFF by default: it runs third-party binaries on this machine.
    "agent_external_runners": False,
    # The hard bound on one external agent's run; its process TREE is killed.
    "agent_external_runner_timeout_s": 900,
    # Four-value outcomes for tool calls and worker runs (src/tool_outcome.py):
    # success / expected_error / cancelled / panic. A worker YOU stopped is
    # `cancelled` and no longer counts as a failed one. Off = the old arithmetic,
    # where anything that did not finish was an error.
    "agent_tool_outcomes": True,
    "agent_outcome_verification": True,
    # Which card Ollama fills first: -1 = Auto (the freest card, split when
    # nothing fits one), N = pin every model that fits card N to it (a model
    # pinned to a card it does not fit goes to the CPU, so bigger ones stay
    # Auto). src/gpu_policy.py.
    "gpu_placement_prefer": -1,
    # Before Faustus loads a local model that does not fit next to what is
    # already resident: "ask" shows the residents and waits for you to pick
    # which to unload (the new one loads only once they are gone); "auto"
    # evicts the least useful ones itself (unattended work, workers); "off"
    # loads regardless — Ollama then spills to CPU/PCIe and says nothing.
    # src/vram_admission.py. Born the night two 27B models took the machine
    # down (08-09-2026).
    "vram_admission": "ask",
    # How long an unanswered "no room" question waits before the load is
    # cancelled. Silence never loads a model that would not fit.
    "vram_admission_timeout_seconds": 600,
    # Tokens/s a local model is assumed to sustain when Deep Research sizes
    # the wait for a non-streamed call (prefill + max_tokens / this). 8 is a
    # 27B q4 split over consumer cards; raise it for a fast card, lower it
    # for a model that spills to RAM. src/deep_research.py::_call_budget.
    "research_local_tokens_per_second": 8,
    # The research wall-clock cap (research_run_timeout_seconds) times this
    # when the model is local: four rounds and one report call took 22 min
    # on a 27B q4; a report written in parts takes longer still.
    "research_local_time_multiplier": 3,
    # Workers get a lean toolset (no web / memory / skills / background jobs
    # unless the task mentions them): tool schemas were 65 % of a worker's
    # first round on a 9B model.
    "agent_subagent_lean_tools": True,
    # Extra directory roots that read_file / write_file may access, in
    # addition to the built-in project data/ and system temp dirs. Each
    # entry is an absolute path. Sensitive subpaths (.ssh, .gnupg, shell
    # rc files, SSH key files) are always blocked regardless of roots.
    "tool_path_extra_roots": [],
    # Argument-level tool policy rules (src/tool_arg_policy.py): a list of
    # {id, tool, arg, op, value, action, note} objects. Each rule constrains
    # one dotted argument path on a tool (exact name or glob) and either
    # denies the call outright or routes it into the existing human approval
    # flow when its constraint is violated. Empty list = no effect, same as
    # before this existed.
    "tool_arg_rules": [],
    # Git radar (src/git_radar.py): extra folder roots -- absolute paths --
    # scanned for git repositories on top of every project's linked folders,
    # so a repo that belongs to no Faustus project still shows up in Source
    # control and in the "needs commit/push" radar. Global to the install
    # (admin-edited), like `tool_path_extra_roots`.
    "git_watch_roots": [],
    # Folders the repository scan skips (Source control and the radar):
    # each entry is either a bare folder NAME (skips any directory called
    # that, at any depth -- e.g. "_scratch") or an ABSOLUTE path (skips that
    # directory and everything under it). Dot-prefixed directories are
    # always skipped. Default: nothing extra.
    "git_scan_exclude": [],
    # ── Built-in browser (Playwright MCP, src/builtin_mcp.py) ──
    # "persistent" keeps cookies/logins in <DATA_DIR>/browser-profile between
    # runs; "isolated" starts every server from a blank in-memory profile.
    "browser_profile": "persistent",
    # Chrome DevTools endpoint of a browser the USER already runs, e.g.
    # "http://127.0.0.1:9222" (start Chrome with --remote-debugging-port=9222).
    # When set, the built-in server attaches to that browser instead of
    # launching its own (headless/profile settings do not apply).
    "browser_cdp_endpoint": "",
    "browser_headless": True,
    # `--caps vision` adds the 6 mouse_*_xy tools, which only make sense with
    # a vision model looking at screenshots; off by default to save schema tokens.
    "browser_vision_caps": False,
    # Budget for the accessibility snapshot text returned to the model by
    # browser_snapshot / browser_navigate (truncated at a line boundary).
    "browser_snapshot_max_chars": 12000,
    # Mark (with `*`) the elements that are new since the previous snapshot of
    # the same page, so the model sees what an action made appear.
    "browser_snapshot_mark_new": False,
    # Serve a long snapshot in windows of browser_snapshot_max_chars (page_window
    # fetches the next one) instead of cutting it at that size.
    "browser_snapshot_paging": False,
    # browser_evaluate / browser_run_code_unsafe run model-written JavaScript
    # inside the page; opt-in only. Off → not offered AND denied at dispatch.
    "browser_allow_code_execution": False,
    # After every browser action, capture a viewport frame for the Browser
    # panel in the UI (never sent to the model).
    "browser_live_view": True,
    # Optional second built-in browser MCP server (src/builtin_mcp.py,
    # npm package `chrome-devtools-mcp`): performance traces (Core Web
    # Vitals), network/console inspection and page audits that the
    # Playwright-based builtin_browser does not expose. Off by default —
    # downloads its own npm package on first use. Its launch flags are
    # derived from the browser_* settings above (headless / profile / CDP
    # endpoint), same as builtin_browser.
    "browser_devtools_mcp": False,
    "task_endpoint_id": "",
    "task_model": "",
    "default_endpoint_id": "",
    "default_model": "",
    # DGX Spark cluster through Prometheus's Hoard (src/sparks.py): where it
    # answers, whether the Sparks become the chat default while a recipe
    # serves, which recipe is preferred, and the bookkeeping of the switch
    # (endpoint per recipe, the local default to give back, what was applied).
    "sparks_enabled": True,
    "sparks_url": "http://127.0.0.1:5205",
    "sparks_default_backend": True,
    "sparks_recipe": "",
    "sparks_first_token_timeout_s": 300.0,
    "sparks_endpoints": {},
    "sparks_local_default": {},
    "sparks_applied_default": {},
    # Serving Sparks endpoints that are not chat models (decision, embedding, rerank), by kind; written by sparks.sync().
    "sparks_aux_endpoints": {},
    # The model server behind the queue that stands in front of it (endpoint id -> url), for when only the queue is down.
    "sparks_direct_urls": {},
    # Optional prose style used only for normal document writing/editing.
    # Email replies use email_writing_style instead because greetings,
    # signatures, and mailbox identity rules are medium-specific.
    "document_writing_style": "",
    # Legacy ordered fallback chain for the default chat model. Values remain
    # stored for compatibility and rollback reference, but model routing no
    # longer reads this key.
    "default_model_fallbacks": [],
    # When True, non-admin users inherit the global default model/endpoint when
    # they have no personal defaults. When False, users only use their personal
    # defaults. Default is False.
    "share_defaults_with_users": False,
    "utility_endpoint_id": "",
    "utility_model": "",
    # Ordered fallback chain for the Utility model (summarization, naming,
    # tidy actions, etc.).
    "utility_model_fallbacks": [],
    "teacher_model": "",
    "teacher_enabled": False,
    "teacher_tier2_enabled": False,
    # The advisor (src/advisor.py): a second model reads the whole session at
    # three moments the loop decides in code and writes a short "do X, not Y,
    # because Z" note. Off by default. The model falls back to teacher_model.
    "advisor_enabled": False,
    "advisor_model": "",
    "advisor_max_uses": 3,
    "advisor_max_tokens": 1024,
    "advisor_context_tokens": 16000,
    # Skills: minimum self-reported confidence for an auto-written (LLM-authored)
    # DRAFT skill to be injected into the agent prompt. Published skills always
    # qualify. Keeps low-confidence auto-skills out of context until they're
    # vetted/published. 0 disables the gate.
    "skill_autosave_min_confidence": 0.85,
    # Max relevant skills injected into the prompt for one request. The skills
    # library can grow beyond this; cleanup/retirement is an explicit review flow.
    "skill_max_injected": 3,
    # Job D — explicit progressive disclosure token budgets
    # (src/skills_runtime/disclosure.py). Level 0 is the always-injected
    # index (name + one-line description + when-to-use trigger, used for
    # candidate selection); level 1 is the procedure body, pulled only for
    # the skills actually selected as relevant to this turn. Level 2
    # (referenced files, `manage_skills view_ref`) has no budget here — it
    # is read one file at a time, already the cheapest possible unit.
    "skill_list_budget_tokens": 400,
    "skill_body_budget_tokens": 1500,
    # Skill sleep pass on a schedule (src/skills_runtime/sleep_schedule.py): once
    # per local day, from `skills_sleep_pass_hour` (0-23) and for up to 3 hours
    # after it (catch-up for a machine that was asleep), propose revisions for
    # the skills whose recent use shows failures. It only PROPOSES - every
    # proposal still needs approval - and waits while you work or while a model
    # would have to be loaded. Off by default.
    "skills_sleep_pass_enabled": False,
    "skills_sleep_pass_hour": 3,
    # Reminders
    "reminder_channel": "browser",   # "browser" | "email" | "ntfy" | "webhook"
    "reminder_llm_synthesis": False,
    "reminder_llm_persona": "",
    "reminder_ntfy_topic": "Reminders",
    "reminder_email_to": "",
    # Generic outbound webhook channel: pick any saved Integration as the
    # target and supply a JSON payload template. Use {{title}} and {{message}}
    # as placeholders — they are JSON-escaped before substitution, so the
    # rendered string is always valid JSON. Works with Discord, Slack, Teams,
    # ntfy (JSON mode), or any service that accepts a POST with a JSON body.
    "reminder_webhook_integration_id": "",
    "reminder_webhook_payload_template": "",
    # Email triage scanner rules. Running/paused state and schedule live in
    # Tasks via the built-in `check_email_urgency` task.
    "urgent_email_prompt": (
        "Flag as urgent: explicit deadlines, time-sensitive requests, "
        "work-blocking issues, messages from people I report to, or anything "
        "where a delayed reply costs money/trust. Someone waiting outside, "
        "at the door, locked out, or unable to get in is urgent now. "
        "Newsletters, marketing, automated digests, and FYI-only updates are "
        "NOT urgent."
    ),
    # SEC-04/MOD-05 (QA-29): the shared "does this leave the machine" gate
    # every auxiliary (reranker, custom embedding lane, compaction
    # summarizer, ChromaDB) asks before an outbound call — see
    # src/privacy_policy.py for the three values and what each blocks.
    # A project row's own "privacy_profile" field overrides this globally-set
    # default (src.privacy_policy.get_privacy_profile).
    "privacy_profile": "local_preferred",
    # TOOL-03: per-server MCP degradation-threshold overrides, keyed by
    # server_id -> {error_window_s, error_threshold, latency_threshold_s,
    # latency_samples} (any subset). Read by
    # src/mcp_manager.py::degraded_threshold_for, written by
    # PUT /api/mcp/servers/{server_id}/degraded-threshold
    # (routes/mcp/mcp_routes.py). Empty for every server nobody has
    # configured — McpManager's own class defaults apply then.
    "mcp_degraded_thresholds": {},
    # A19: bound on how many `tools/list` pages (src/mcp_manager.py::
    # _discover_tools_paginated) an MCP server's `nextCursor` chain is
    # followed for during discovery/reconnect, so a server whose cursor
    # never terminates cannot hang a connect forever. A server that hits
    # the cap has its listing marked truncated (`discovery_truncated` in
    # the connection status) rather than silently served partial.
    "mcp_discovery_max_pages": 20,
    # OBJ-4 (Lote 82): global default for how the agent itself behaves
    # inside a git repository it is working in -- does it use a separate
    # branch, commit what it changed, push. A per-repo override lives in
    # DATA_DIR/git_repo_policies.json (src/agent_git_policy.py), not here.
    # Named "git_agent_policy" rather than "agent_git_policy" so it falls
    # outside src/agent_settings_schema.py's agent_*/browser_*/desktop_*
    # parity check -- see src/agent_git_policy.py's module docstring for why
    # this compound value is edited through its own dedicated route instead.
    "git_agent_policy": {
        "use_branch": False,
        "branch_prefix": "faustus/",
        "commit": False,
        "commit_message_prefix": "faustus: ",
        "push": False,
        "push_set_upstream": True,
    },
    # Keyboard shortcuts (action: key combination)
    "keybinds": {
        "search": "ctrl+k",
        "toggle_sidebar": "ctrl+b",
        "new_session": "ctrl+alt+n",
        "star_session": "ctrl+alt+s",
        "delete_session": "ctrl+alt+d",
        "admin_panel": "ctrl+shift+u",
        "cancel": "escape",
    },
    # A22 — corporate OIDC login (core/oidc.py, routes/auth_routes.py
    # /api/auth/oidc/*). Empty issuer/client_id means "not configured", the
    # OIDC login route then answers 400 instead of trying an empty URL.
    "oidc_issuer": "",
    "oidc_client_id": "",
    # `secret_storage`-encrypted (`enc:` prefix) at rest by whatever admin UI
    # sets it; read back through `src.secret_storage.decrypt`, which passes a
    # plaintext value through unchanged, so an operator who pastes the secret
    # in unencrypted still works.
    "oidc_client_secret": "",
    # Empty -> derived from the incoming request's own origin
    # (scheme+host[:port], honouring X-Forwarded-Proto same as
    # routes/auth_routes.py::_secure_cookie). Set explicitly when the
    # externally-reachable origin differs (reverse proxy, custom domain).
    "oidc_redirect_uri": "",
    "oidc_scopes": "openid email profile",
    # Allow-list for who may sign in via OIDC at all. Both empty -> nobody is
    # admitted (fail closed: forgetting to configure this must not mean "open
    # to anyone who can reach the IdP"). Domains support a single leading
    # wildcard segment (e.g. "*.example.com").
    "oidc_allowed_emails": [],
    "oidc_allowed_domains": [],
    # Who gets the admin role on the local account OIDC provisions/links.
    # `oidc_admin_group` names a claim value looked for in the id_token's
    # `groups` (or `roles`) claim; re-evaluated on every login, so a group or
    # allow-list change takes effect the next time that person signs in.
    "oidc_admin_emails": [],
    "oidc_admin_group": "",
    "oidc_discovery_cache_seconds": 3600,
    "oidc_jwks_cache_seconds": 3600,
    # A23 — machine credentials (src/service_identity.py) layered on the
    # `ody_` API tokens. How long a cached "not revoked yet" answer may stay
    # valid after a revoke() before every checker is guaranteed to see it.
    # 0 (default): no cache at all — the on-disk service-identity store is
    # read fresh on every check, so revocation is visible on the very next
    # request that consults it.
    "token_revocation_bound_seconds": 0,
    # Harness evolution (src/harness_evolution/): after a CandidatePatch
    # passes validation (A26) and evaluation on source + held-out tasks
    # (A27), promotion runs this many canary rounds before the new
    # HarnessRevision is trusted — bounded so a bad candidate is caught
    # cheaply rather than adopted on one lucky pass.
    "harness_evolution_canary_runs": 5,
    # Reach (R1, src/reach/): "eyes on the internet" channels (web, youtube,
    # github, reddit, x, hackernews, rss, arxiv, wikipedia). Per-channel
    # credentials live at "reach_<channel>_token", secret_storage-encrypted
    # (`enc:` prefix) at rest same as oidc_client_secret above; read back
    # through src.reach.credentials.get_token, never logged or returned by
    # reach_doctor/reach_read/reach_search.
    "reach_github_token": "",
    "reach_reddit_token": "",
    "reach_x_token": "",
    # Jina Reader (r.jina.ai) is an optional external extraction service.
    # Disabled by default: prefer the shared fetcher and local browser.
    "reach_jina_enabled": False,
    "reach_jina_api_key": "",
    # Self-hosted Nitter instance for X search when no browser session is
    # available (src/reach/x.py). Empty -> X search only works through an
    # active browser session; reach_doctor reports "unavailable" honestly
    # instead of pretending a public search API exists.
    "reach_nitter_base": "",
    # R2 (Reach wave): auto-index the code graph in the background when a
    # code turn resolves a workspace whose graph is missing/stale, so
    # code_graph_search/trace/architecture answer from a warm index on the
    # first ask instead of the agent having to call code_graph_index itself.
    "agent_code_graph_auto_index": True,
    # Code graph+ (`src/code_graph/communities.py`): an optional one-sentence
    # model summary per community, on top of the always-computed deterministic
    # `purpose`. Off by default -- deterministic first, per the wave's own
    # rule. Even when on, a summary is only attempted when the utility model
    # is already resident and idle (`src.brain.extract.background_llm_gate`,
    # the same residency check `brain_wiki_summaries` uses), on explicit
    # request (`summarize=true`) or a maintenance pass, never inside a chat
    # turn waiting on a model load.
    "code_graph_community_summaries": False,
    # Architecture drift check (`src/code_graph/drift.py` + `src/drift_check.py`):
    # take a snapshot of a bound workspace's code graph before this turn's
    # first edit and compare against it after the last one. On by default and
    # never blocking -- a workspace too small to be worth it, or any failure
    # along the way, silently skips (see `src.drift_check.DriftCheckState`).
    "code_graph_drift_check": True,
    # Shadow mode + confidence-tiered autonomy for the post-external-context
    # approval gate (`src/approval_autonomy.py`). "off" (default) leaves
    # every approval-requiring action exactly as it always behaved. "shadow"
    # logs what the confidence model would have decided, next to what the
    # user actually clicked, without changing anything. "active" auto-
    # approves a tool family only once its shadow history has earned it —
    # see that module's own docstring for the full promotion contract.
    "approval_autonomy": "off",
    # Web Push (src/push.py, lot P-A): whether the notification bus
    # (src/notifications.py) fans events out as browser/OS push
    # notifications in addition to the in-app WS/polling paths. On by
    # default — a subscription only exists if the user explicitly granted
    # notification permission and registered one from the PWA, so this flag
    # is a kill switch, not a consent gate.
    "push_enabled": True,
    # RFC 8292 VAPID `sub` claim contact (a push service may use this to
    # reach the server operator about a misbehaving sender). Empty ->
    # "mailto:faustus@localhost" (src/push.py:_vapid_contact).
    "push_contact": "",
    # PII sanitising before RAG indexing (src/pii_redaction.py): when True,
    # chunk TEXT that gets embedded/indexed has emails, phone numbers, IBANs,
    # credit-card-like numbers, Spanish DNI/NIE and IPv4 addresses replaced
    # with placeholders ([EMAIL], [PHONE], ...) before it reaches the
    # embedding model or the vector store. The original uploaded file on
    # disk is never modified. Default OFF: existing indexes keep their
    # current chunk text until re-indexed with the flag on.
    "rag_pii_redaction": False,
    # Lifecycle hooks (src/lifecycle_hooks.py, lot H): user-configurable
    # automation attached to points in the agent's turn (session_start,
    # turn_start, pre_tool, post_tool, turn_end, pre_compact) — run a shell
    # command and feed its output to the model, inject a fixed note, or warn
    # on a pattern match. Hooks augment only: they never deny/block a tool
    # call and never require approval. Empty list = no effect.
    "lifecycle_hooks": [],
    # Master on/off switch for the lifecycle hooks runtime above.
    "lifecycle_hooks_enabled": True,
    # Per-hook default timeout (seconds) for action="command", when a hook
    # does not set its own `timeout_s`. Hard-capped at 120s regardless.
    "lifecycle_hooks_command_timeout_seconds": 20,
    # Wall-clock cap (seconds) for ALL hooks of one lifecycle event combined —
    # protects a turn from stalling behind a chain of slow/misbehaving hooks.
    "lifecycle_hooks_total_timeout_seconds": 45,
    # Observations (src/observations/): after each useful tool call the small model
    # writes ONE structured note (what changed or was learned, which files) into
    # DATA_DIR/observations.db, searchable in three steps (search, timeline,
    # details). The work runs on a background thread, only when the model is
    # already loaded and nobody is waiting; the turn never waits for it.
    "agent_observations_enabled": True,
    # At the end of a turn, one compact progress summary (request, investigated,
    # learned, completed, next steps) built from that turn's observations.
    "agent_observations_summaries": True,
    # Opt-in: inject a measured timeline of recent observations when a chat starts.
    "agent_observations_inject_session_start": False,
    # Character budget of that session-start block.
    "agent_observations_inject_max_chars": 6000,
    # Opt-in: when read_file opens a file, add the titles of the latest observations about it.
    "agent_observations_file_context": False,
    # Pending tool calls kept for the background worker; beyond it the oldest is dropped.
    "agent_observations_queue_max": 100,
    # Most observations one turn may queue (a runaway loop cannot flood the model).
    "agent_observations_max_per_turn": 40,
    # Model that writes the observations; empty = the utility model.
    "agent_observations_model": "",
    # Observations older than this many days are deleted. 0 = keep them all.
    "agent_observations_retention_days": 90,
    # Hedged first token (src/model_hedge.py): a streamed request with no
    # first token after agent_hedge_delay_s is sent again to the hedge target
    # and the stream that answers first wins; the other is closed.
    "agent_hedge_enabled": True,
    "agent_hedge_delay_s": 20.0,
    # auto | same_model | fallback | reissue | off | <endpoint_id> | <endpoint_id>::<model>
    # (auto ends in reissue: the same request re-sent to the same server)
    "agent_hedge_target": "auto",
    # JSON object {model: seconds} overriding the delay per model.
    "agent_hedge_delay_overrides": "{}",
    # Re-sent requests (reissue) allowed per agent run, 0-5; and per model.
    "agent_hedge_reissue_max": 1,
    "agent_hedge_reissue_overrides": "{}",
    # Lot I: instincts (src/instincts.py) -- small learned per-project
    # behaviours mined from real sessions in the background. Master switch:
    # when False, render_block/injection is skipped entirely (read at call
    # time inside a try/except, so an unavailable settings store just means
    # the feature is off, never a broken turn).
    "instincts_enabled": True,
    # Sub-switch for the background extraction pass specifically (the model
    # call after a turn) -- lets an admin keep reading/injecting existing
    # instincts while turning off further learning.
    "instincts_extract_enabled": True,
    # Minimum decayed (effective_confidence) an instinct needs to be
    # injected into the prompt via render_block.
    "instincts_inject_threshold": 0.7,
    # Max instincts injected into one turn's prompt block.
    "instincts_inject_max": 6,
    # Max instincts a single background extraction pass may create/update
    # from one turn.
    "instincts_extract_max_per_turn": 3,
    # promote(): an instinct id must be seen as scope="project" in at least
    # this many DISTINCT projects before it is eligible to merge into one
    # scope="global" record.
    "instincts_promote_min_projects": 2,
    # promote(): the mean effective_confidence across those project-scoped
    # copies must be at least this high, too.
    "instincts_promote_min_confidence": 0.8,
    # Hybrid skill selector (src/skills_runtime/selector.py, lot S):
    # "hybrid" ranks with semantic + lexical + trigger lanes and an
    # outcome prior; "lexical" calls straight through to the old
    # SkillsManager.get_relevant_skills Jaccard scoring, unchanged.
    "skill_selector_mode": "hybrid",
    # Combined-score cutoff below which a skill isn't surfaced at all —
    # calibrated so a clearly off-topic query returns nothing while an
    # on-topic one still surfaces its best match.
    "skill_selector_threshold": 0.22,
    # Per-lane weights for the hybrid selector's combined score
    # (semantic*cos + lexical*jaccard + trigger*overlap), before the
    # outcome-prior multiplier is applied. Must be non-negative; the
    # selector renormalizes lexical+trigger on its own when the semantic
    # lane is unavailable, so these don't need to sum to 1 by hand.
    "skill_selector_weights": {"semantic": 0.55, "lexical": 0.3, "trigger": 0.15},
    # Project rules (src/project_rules.py, lot C): whether the per-project
    # `.faustus/rules/` folder and the bundled `config/rules/` library are
    # injected into the agent's system prompt at all. Off skips the whole
    # feature and reproduces pre-lot-C behaviour exactly.
    "project_rules_enabled": True,
    # Character budget (estimated in tokens) for the combined project +
    # library rules block appended to the system prompt. Rules that do not
    # fit are summarised as a one-line "more rules available" pointer rather
    # than dropped silently. See `project_rules.block`.
    "project_rules_budget_tokens": 1200,
    # Whether the bundled rule library (config/rules/**) contributes to the
    # block at all. Off leaves only the workspace's own `.faustus/rules/`
    # (and the other RULE_DIR_NAMES) in the prompt.
    "project_rules_library_enabled": True,
    # Which Karpathy code-discipline rule (config/rules/common/karpathy-*)
    # is injected, if any. The two variants are alternatives: "original"
    # (four principles, rule 1 reworded for unattended work) or "positive"
    # (~120 words, no negations, tuned for small models). Default "original"
    # per the Galton A/B/C measurement (task #322): without pressure B and C
    # trim over-long lines equally and raise written tests from 7% to 42-45%,
    # but under "keep it minimal" only B holds up. "off" disables the rule.
    "project_rules_karpathy_variant": "original",
    # Shared model lease (src/model_lease.py, lot L): several instances of
    # this app on one PC, one local Ollama — whether instances publish/read
    # each other's residency (pins, default, activity, VRAM reservations) so
    # they share one loaded model instead of fighting over it. Off makes
    # every instance behave exactly as if it were alone on the machine.
    "model_lease_enabled": True,
    # Whether an instance whose own default is NOT resident may adopt a
    # sibling's resident default instead of loading a second copy of its own.
    "model_lease_adopt_resident": True,
    # How often (seconds) a running instance refreshes its own lease file.
    "model_lease_heartbeat_seconds": 10,
    # A sibling's lease is ignored once its heartbeat is older than this
    # (seconds) — it is treated as dead, not just quiet.
    "model_lease_stale_seconds": 45,
    # Handoff lanes (src/handoff_lanes.py): an explicit, inspectable policy
    # of which agent may delegate to which, with which tools. A list of
    # lane dicts, `src.handoff_lanes.validate()` is the schema. Empty by
    # default -- adding lanes has no effect until the mode below leaves "off".
    "agent_handoff_lanes": [],
    # off (default, byte-for-byte unchanged behaviour) | shadow (evaluate and
    # log every delegation, never block) | enforce (refuse an uncovered
    # delegation; narrow a covered one to its lane's tools).
    "agent_handoff_lanes_mode": "off",
    # Night shift (src/night_shift.py): an unattended queue of dispatch jobs
    # run overnight under a budget, with a morning report. Defaults for a
    # shift that does not state its own ceiling.
    # Test users (src/test_users/): folders with checkouts of the family apps,
    # separated like PATH, besides the ones brought from the Hub; and whether
    # the night turn sends visitors.
    "test_users_apps_dir": "",
    "test_users_night": True,
    "night_shift_default_max_minutes": 120,
    "night_shift_default_max_tasks": 8,
    # The night turn (src/night): what was left half done, finished between these two local times and shown in the morning to keep or discard.
    # It gives way to the person, stops when the budget is spent (0 = no limit of its own) and only uses models on the person's own machines
    # unless hosted ones are allowed. An empty model is the background-tasks one.
    "night_shift_enabled": True,
    "night_shift_start": "01:30",
    "night_shift_end": "07:30",
    "night_shift_max_pieces": 3,
    "night_shift_max_tokens": 2_000_000,
    "night_shift_hosted_models": False,
    "night_shift_model": "",
    # One suggestion a day that joins two things and offers the piece they ask for.
    "night_shift_suggestions": True,
    # Lot D: fix memory (src/fix_memory.py) -- the agent grows smarter with
    # every solved issue. Master switch: when False, recording and recall are
    # both skipped, same posture as instincts_enabled.
    "fix_memory_enabled": True,
    # Character budget (estimated in tokens) for the "Past fixes in this
    # project" block a coding-task turn may inject into the prompt.
    "fix_memory_prompt_budget_tokens": 600,
    # Whether a coding-task turn automatically recalls and injects past
    # fixes, vs. only ever being available through the `recall_fixes` tool.
    "fix_memory_auto_recall": True,
    # Harness refinement (src/harness_refinement/): after a task that shows a real
    # problem (a correction, a repeated request, a failed-and-repeated tool call),
    # the global model may propose one small edit to the project instructions, a
    # skill, a memory entry or a sub-agent spec. Runs in the background, after
    # the reply, and never loads a model on its own. Off by default.
    "harness_refinement_enabled": False,
    # With the probe on (the default), each proposal is first tried: the task is
    # repeated read-only with the harness as it is (k times) and with each
    # candidate edit (once), and only an edit that measurably helps is kept.
    # Off: the old behaviour, one untested proposal waiting for approval.
    "harness_refinement_probe": True,
    # The edit that wins the probe is applied by itself (undo by id stays). Off:
    # it waits as a pending proposal for your approval.
    "harness_refinement_auto_apply": True,
    # Repeats of the task under the unmodified harness per probe (1-3).
    "harness_refinement_probe_k": 2,
    # Autonomous bug hunter (src/bug_hunt.py): "" = the resolved utility
    # endpoint's own model, generating and triaging the edge-case tests.
    "bug_hunt_model": "",
    # Upper bound on generated test cases per target.
    "bug_hunt_max_cases": 12,
    # Timeout (seconds) for one isolated pytest run of a generated suite.
    "bug_hunt_timeout_seconds": 120,
    # Lot T: per-turn reasoning mode (src/think_mode.py). The composer's
    # default for a chat with no pick of its own: auto | fast | think | deep.
    "think_mode_default": "auto",
    # `reasoning_budget` (tokens) for the "think" and "deep" modes. Reaches
    # llama-server / self-hosted OpenAI-compatible engines only; Ollama's
    # native API has no budget, so there deep is just thinking on.
    "think_mode_budget_think": 4096,
    # Auto on a short question with no sign of work: think at effort "low"
    # with this reasoning budget instead of not thinking (src/think_mode.py).
    "think_mode_budget_light": 1024,
    # Agent turns: reasoning budget (tokens) for rounds after the first that
    # follow clean tool results (src/round_reasoning.py). A round after a tool
    # failure, a refusal or a harness note keeps the full budget. 0 = off.
    "agent_followup_reasoning_budget": 0,
    # Same rounds, thinking itself: "off" runs them without thinking (the
    # first round, a round after trouble or a harness note, and a mode the
    # person chose still think); "full" thinks on every round; "auto" thinks
    # on them when the route keeps the turn's earlier reasoning in the prompt
    # (measured on the server, src/turn_reasoning.py) and not otherwise.
    "agent_followup_thinking": "auto",
    # The tool index's own embedder ("" = the app-wide default model).
    "tool_index_embed_model": "jinaai/jina-embeddings-v2-base-es",
    # Foreground calls to the llama-server and model already holding the
    # local model slot share its parallel slots (src/llm_core.py).
    "local_model_shared_slots": True,
    "think_mode_budget_deep": 16384,
    # Thinking inertia (src/thinking_inertia.py): a fast turn that still reasoned
    # more than this many tokens leaked; the next fast turn of that model gets a
    # reasoning budget of think_leak_cap_tokens. Reported in the Auto calibration.
    "think_leak_threshold_tokens": 64,
    "think_leak_cap_tokens": 128,
    # How hard each mode asks the model to think (src/mode_effort.py):
    # auto | off | low | medium | high | max. "auto" = the mode's own default
    # (research and the teacher: max; a council member: high; reading one
    # research page: off).
    "mode_effort_research": "auto",
    "mode_effort_research_reading": "auto",
    "mode_effort_council": "auto",
    "mode_effort_teacher": "auto",
    "mode_effort_advisor": "auto",
    "mode_effort_consult": "auto",
    "mode_effort_tournament": "auto",
    "mode_effort_bug_hunt": "auto",
    "mode_effort_ci_analysis": "auto",
    # A "deep" turn multiplies the local thinking watchdog
    # (agent_local_think_budget_seconds) by this factor.
    "think_mode_deep_watchdog_factor": 2.0,
    # Swarm map (src/swarm/, docs/recipes/swarm.md): how many items one run
    # sends at once. llama-server reports its own slots (/slots); Ollama
    # cannot be asked, so this states the OLLAMA_NUM_PARALLEL the Ollama
    # server was started with; a remote API gets swarm_api_parallel. All are
    # capped by swarm_max_parallel, and one run takes at most
    # swarm_max_items items.
    "swarm_ollama_parallel": 1,
    "swarm_api_parallel": 8,
    "swarm_max_parallel": 16,
    "swarm_max_items": 200,
    # Research podcast (src/research_podcast.py): a finished Deep Research
    # report as a two-voice dialogue spoken by local Piper voices.
    # Target length of the episode, in minutes (sizes the script).
    "research_podcast_minutes": 6,
    # Installed Piper voice names for host A / host B; "" = pick two
    # installed voices of the report's language.
    "research_podcast_voice_a": "",
    "research_podcast_voice_b": "",
    # "mp3" (needs ffmpeg; falls back to WAV without it) or "wav".
    "research_podcast_format": "mp3",
}


def without_retired_settings(settings: dict) -> dict:
    """Return a shallow copy suitable for generic settings interfaces."""
    if not isinstance(settings, dict):
        return {}
    return {
        key: value
        for key, value in settings.items()
        if key not in RETIRED_SETTING_KEYS
    }

DEFAULT_FEATURES = {
    "web_search": True,
    "web_fetch": True,
    "deep_research": False,
    "memory": True,
    "document_editor": True,
    "rag": True,
    "sensitive_filter": True,
    "gallery": True,
}


# ── Settings (data/settings.json) ──
#
# B-012, the two things this section has to get right:
#
#   1. Nothing hands out the cache's own objects. `load_settings()` used to
#      return the cached dict itself, so a caller that mutated it changed what
#      every other reader saw — with nothing on disk to explain it.
#   2. Read-modify-write is one operation. Atomic writes prevent a truncated
#      file; they do nothing about two writers who each read the same document
#      and each write the whole thing back. `update_settings()` holds a
#      cross-process lock for the whole cycle and checks a revision inside it.


def _read_raw() -> Optional[dict]:
    """The saved document with its revision, or None when unavailable."""
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            raise ValueError("settings must be an object")
        return saved
    except (OSError, ValueError):
        return None


#: Defaults that changed after installs had already written the old value
#: to disk. `save_settings` writes the whole merged document, so a default a
#: user never touched ends up saved and a later, better default never
#: reaches them. A saved value equal to the OLD default reads as the new one.
#: key -> (old default, new default).
DEFAULT_BUMPS: dict = {
    # 26-09: a folder-bound agent turn alone picks 30-33 tools; 28 made most
    # follow-up turns start a new set and re-read the whole prompt.
    "agent_sticky_toolset_max": (28, 48),
}


def _merge(saved: dict) -> tuple[dict, int]:
    """(settings merged with defaults, revision). The revision never leaks."""
    raw_revision = saved.get(REVISION_KEY)
    revision = int(raw_revision) if isinstance(raw_revision, int) and raw_revision >= 0 else 0
    merged = {**DEFAULT_SETTINGS,
              **{k: v for k, v in saved.items() if k != REVISION_KEY}}
    for key, (old_default, new_default) in DEFAULT_BUMPS.items():
        if key in saved and saved[key] == old_default:
            merged[key] = new_default
    return merged, revision


def _current() -> tuple[dict, int]:
    """The cached (settings, revision). The dict is the CACHE'S — never
    returned to a caller without copying first."""
    global _settings_cache, _settings_cache_path
    with _WRITE_LOCK:
        now = time.monotonic()
        if (_settings_cache and (now - _settings_cache[0]) < _CACHE_TTL
                and _settings_cache_path == str(SETTINGS_FILE)):
            return _settings_cache[1], _settings_cache[2]
        saved = _read_raw()
        # A readable settings document may use the owner's installation
        # default. A read failure cannot establish permission for full access.
        if saved is None:
            saved = {"tool_approval_mode": "ask"}
        merged, revision = _merge(saved)
        _settings_cache = (now, merged, revision)
        _settings_cache_path = str(SETTINGS_FILE)
        return merged, revision


def _snapshot(merged: dict) -> dict:
    """A copy the caller owns, without paying for a full deepcopy.

    Settings values are JSON: scalars, lists and dicts. Scalars are immutable
    and can be shared; only the containers need copying, and copying only
    those costs about a third of `copy.deepcopy` on this document — which
    matters, because `get_setting` runs on every chat and every preprocess.
    """
    return {key: (copy.deepcopy(value) if isinstance(value, (dict, list, set)) else value)
            for key, value in merged.items()}


def load_settings() -> dict:
    """Settings merged with defaults, as a copy the caller owns.

    Nested containers are copied too: handing out the cache's inner list by
    reference has exactly the same problem as handing out the dict (B-012).
    Mutating the result changes nothing for anybody else and nothing on disk —
    use `update_settings()` for that.
    """
    return _snapshot(_current()[0])


#: The function above as defined, to tell it from a test's or a caller's double.
_LOAD_SETTINGS = load_settings


def settings_revision() -> int:
    """The revision a writer should hand back to `update_settings`."""
    return _current()[1]


def _type_matches(value: Any, default: Any) -> bool:
    """Whether `value` is the shape this key has always had.

    None always passes: clearing a setting is a legitimate edit, and plenty of
    keys already treat "" and None alike. A default of None tells us nothing
    about the type, so anything passes there too.
    """
    if value is None or default is None:
        return True
    if isinstance(default, bool):          # before int: bool IS an int
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return isinstance(value, type(default))


#: string settings that only accept a fixed set of values
TTS_API_FORMATS = ("mp3", "wav")

_ENUM_SETTINGS = {
    "tts_api_format": TTS_API_FORMATS,
    "brain_backend": ("local", "shadow", "mopple"),
    "rag_backend": ("local", "shadow", "mopple"),
    "memory_backend": ("local", "shadow", "mopple"),
    "context_backend": ("local", "shadow", "mopple"),
}


def _validate_patch(patch: Mapping[str, Any]) -> dict:
    """Per-key validation, so a write cannot invent a key or change its type."""
    checked = {}
    for key, value in patch.items():
        name = str(key)
        if name == REVISION_KEY:
            raise SettingsError(f"{REVISION_KEY} is managed by the store, not by callers")
        if name not in DEFAULT_SETTINGS:
            raise SettingsError(f"unknown setting {name!r}")
        if name in _ENUM_SETTINGS and value is not None and value not in _ENUM_SETTINGS[name]:
            raise SettingsError(f"{name} must be one of {', '.join(_ENUM_SETTINGS[name])}")
        if not _type_matches(value, DEFAULT_SETTINGS[name]):
            raise SettingsError(
                f"{name} expects {type(DEFAULT_SETTINGS[name]).__name__}, "
                f"got {type(value).__name__}"
            )
        checked[name] = value
    return checked


def _settings_lock(path: str):
    from core.file_lock import FileLock
    return FileLock(str(path) + ".lock")


def _read_raw_from(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        return saved if isinstance(saved, dict) else {}
    except (FileNotFoundError, PermissionError, json.JSONDecodeError, ValueError):
        return {}


def _write_document(document: dict, revision: int, path: str) -> None:
    """Write the document with `revision` stamped in. Caller holds the locks."""
    from core.atomic_io import atomic_write_json
    payload = {k: v for k, v in document.items() if k != REVISION_KEY}
    payload[REVISION_KEY] = int(revision)
    atomic_write_json(path, payload, indent=2)
    if str(path) == str(SETTINGS_FILE):
        _invalidate_caches()


def update_settings(patch: Mapping[str, Any],
                    expected_revision: Optional[int] = None) -> dict:
    """Apply `patch` transactionally. The write path new code should use.

    The whole read-modify-write happens under one cross-process lock, so a
    second process cannot start its own cycle in the middle of this one. If
    `expected_revision` is given it is checked against DISK inside that lock:
    a writer working from a stale copy gets `SettingsConflict` instead of
    quietly erasing somebody's change.

    Returns ``{"settings": <merged>, "revision": <new revision>}``.
    Raises `SettingsError` for an unknown key or a wrong-typed value, and
    `core.file_lock.LockTimeout` if another writer never let go.
    """
    checked = _validate_patch(dict(patch or {}))
    with _WRITE_LOCK, _settings_lock(SETTINGS_FILE):
        saved = _read_raw() or {}
        _, revision = _merge(saved)
        if expected_revision is not None and int(expected_revision) != revision:
            raise SettingsConflict(int(expected_revision), revision)
        document = {k: v for k, v in saved.items() if k != REVISION_KEY}
        document.update(checked)
        new_revision = revision + 1
        _write_document(document, new_revision, SETTINGS_FILE)
    merged, _ = _merge({**document, REVISION_KEY: new_revision})
    return {"settings": merged, "revision": new_revision}


def save_settings(settings: dict, path: Optional[str] = None):
    """Persist a WHOLE settings document (the legacy full-document write).

    Kept because a couple of dozen call sites still read-modify-write with it.
    It now runs under the same locks and bumps the same revision, so it can no
    longer interleave with `update_settings` — but it carries no expected
    revision, so it is still a blind write and the last writer wins. New code
    should use `update_settings`.

    `path` exists for the modules that keep their own handle on the settings
    file (`routes/email_helpers.py`, `routes/contacts/contacts_routes.py`) and
    whose tests point that handle somewhere disposable. In production it is the
    same file, and the lock is per-path, so they still serialise against
    everybody else.
    """
    target = str(path or SETTINGS_FILE)
    with _WRITE_LOCK, _settings_lock(target):
        raw = _read_raw_from(target)
        _, revision = _merge(raw)
        # A default the file never held stays out of it: writing the whole
        # merged document froze every default at its value of that day.
        document = {k: v for k, v in dict(settings or {}).items()
                    if k in raw or k not in DEFAULT_SETTINGS or v != DEFAULT_SETTINGS[k]}
        _write_document(document, revision + 1, target)


def get_setting(key: str, default: Any = None) -> Any:
    """Read a single setting value.

    Deliberately goes through `load_settings()` rather than the cache: that
    function is the read seam the whole codebase (and a good number of tests)
    monkeypatches, and a reader that quietly bypassed it would answer from the
    real settings while everything else answered from the double.

    While nobody has replaced that function, only the value asked for is
    copied: a turn reads settings hundreds of times and the document has over
    a thousand keys.
    """
    if load_settings is not _LOAD_SETTINGS:
        return load_settings().get(key, default)
    merged = _current()[0]
    if key not in merged:
        return default
    value = merged[key]
    return copy.deepcopy(value) if isinstance(value, (dict, list, set)) else value


def is_setting_overridden(key: str) -> bool:
    """True if ``key`` is explicitly present in the saved settings file.

    ``load_settings`` merges DEFAULT_SETTINGS with the saved file, so a value
    equal to its default is indistinguishable from "never set" via get_setting.
    Callers that must distinguish an explicit user choice from a default read
    the raw saved file via this. (Note: a materialized default is also "present",
    so value-sensitive callers should compare against the default — see
    ``context_budget.budget_is_explicit``.)
    """
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        return isinstance(saved, dict) and key in saved
    except (FileNotFoundError, json.JSONDecodeError):
        return False


# Per-user settings (user prefs override the global admin default). Used for
# keys that a user is allowed to choose individually — currently the vision
# model + image-generation model. The owner argument is the authed username
# resolved by FastAPI deps; an empty/None owner falls through to the global.
_PER_USER_KEYS = {
    "vision_model", "vision_enabled", "vision_model_fallbacks", "vision_endpoint_id",
    "image_model", "image_gen_enabled", "image_quality", "image_execution_backend",
    # Default chat endpoint / model — without per-user resolution every new
    # account inherited whatever the most-recent admin picked, which then
    # got injected into the chat composer on first open.
    "default_endpoint_id", "default_model",
    "utility_endpoint_id", "utility_model", "utility_model_fallbacks",
    "research_endpoint_id", "research_model",
    "rerank_endpoint_id", "rerank_model", "agent_tool_rerank",
}


def get_user_setting(key: str, owner: str = "", default: Any = None) -> Any:
    """Resolve `key` from the caller's per-user prefs first, falling back to
    the global setting. Only the small whitelist in `_PER_USER_KEYS` is
    eligible — for any other key this is equivalent to `get_setting(key)`.

    Falls back gracefully if the prefs module can't be imported (cycle/early
    boot) — admin-global settings keep working.
    """
    if owner and key in _PER_USER_KEYS:
        try:
            from routes.prefs_routes import _load_for_user
            prefs = _load_for_user(owner) or {}
            if key in prefs and prefs[key] not in (None, ""):
                return prefs[key]
        except Exception:
            pass
    return get_setting(key, default)


# ── Features (data/features.json) ──

def load_features() -> dict:
    """Load feature flags merged with defaults, as a copy the caller owns."""
    global _features_cache
    now = time.monotonic()
    if _features_cache and (now - _features_cache[0]) < _CACHE_TTL:
        return copy.deepcopy(_features_cache[1])
    try:
        with open(FEATURES_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            raise ValueError("features must be an object")
        merged = {**DEFAULT_FEATURES, **saved}
    except (FileNotFoundError, PermissionError, json.JSONDecodeError, ValueError):
        merged = dict(DEFAULT_FEATURES)
    _features_cache = (now, merged)
    return copy.deepcopy(merged)


def save_features(features: dict):
    """Persist feature flags to disk (atomic)."""
    from core.atomic_io import atomic_write_json
    atomic_write_json(FEATURES_FILE, features, indent=2)
    _invalidate_caches()
