"""
builtin_mcp.py

Auto-registration of built-in MCP servers on startup.
Each server runs as a stdio subprocess managed by McpManager.

Those subprocesses are not isolated from the app: `mcp_servers/*.py` import
src.memory, src.rag_manager, the email stack. stdout there is the JSON-RPC
stream, so each server raises `src/stdio_guard.py` around its session and a
stray print() from any of that code lands on stderr instead of corrupting the
protocol (setting `agent_mcp_stdio_guard`). Nothing in THIS module writes to a
server's stdout — it only spawns them.
"""

import asyncio
import glob
import json
import logging
import os
import shutil
import subprocess
import sys

from core.platform_compat import IS_WINDOWS, which_tool
from src.runtime_paths import get_app_root
from src.process_hidden import run_hidden, create_subprocess_exec_hidden

logger = logging.getLogger(__name__)


def _find_npx() -> str:
    """Find the npx binary, checking common locations if not on PATH.

    On Windows the shim is `npx.cmd`, which `which_tool` resolves via PATHEXT.
    A Node installed beside Faustus is put on PATH first, because `npx` needs
    `node` there to run at all.
    """
    from src import node_runtime
    node_runtime.ensure_on_path()
    npx = which_tool("npx")
    if npx:
        return npx
    if IS_WINDOWS:
        # Minimal-PATH fallbacks: npm's global bin lives under %APPDATA%\npm,
        # and node's installer dir carries npx.cmd alongside node.exe.
        appdata = os.environ.get("APPDATA", os.path.expanduser("~"))
        for candidate in (
            os.path.join(appdata, "npm", "npx.cmd"),
            r"C:\Program Files\nodejs\npx.cmd",
        ):
            if os.path.isfile(candidate):
                return candidate
        node = which_tool("node")
        if node:
            cand = os.path.join(os.path.dirname(node), "npx.cmd")
            if os.path.isfile(cand):
                return cand
        return "npx.cmd"  # fallback, will fail with a clear error
    # Common POSIX locations when PATH is minimal (e.g. systemd)
    for candidate in [
        os.path.expanduser("~/.npm-global/bin/npx"),
        os.path.expanduser("~/.local/bin/npx"),
        "/usr/local/bin/npx",
        "/usr/bin/npx",
    ]:
        if os.path.isfile(candidate):
            return candidate
    # Try to find node and use npx from same dir
    node = shutil.which("node")
    if node:
        npx_candidate = os.path.join(os.path.dirname(node), "npx")
        if os.path.isfile(npx_candidate):
            return npx_candidate
    return "npx"  # fallback, will fail with a clear error

# Server definitions: id -> (script path relative to project root, display name)
#
# bash / python / filesystem / web_search were folded into native in-process
# execution (src/tool_execution.py:_direct_fallback). Those trivial subprocess
# wrappers are gone.
#
# image_gen / memory / rag / email still run as stdio MCP servers — each
# carries hundreds of LOC of unique IMAP / HTTP / manager logic not worth
# duplicating into the native path right now.
_BUILTIN_SERVERS = {
    # Existing browser tabs through the product's extension. This transport
    # never launches a browser or falls back to an isolated profile.
    "browser_session": ("src/browser_relay/server.py", "Built-in: Browser session"),
    "conversation_objective": ("mcp_servers/conversation_objective_server.py", "Built-in: Conversation objective"),
    "project_workspace": ("mcp_servers/project_workspace_server.py", "Built-in: Project workspace"),
    "groups": ("mcp_servers/groups_server.py", "Built-in: Persistent working groups"),
    "thread_agents": ("mcp_servers/thread_agents_server.py", "Built-in: Thread agents and worktrees"),
    # Delivery walkthrough (WALKTHROUGH.md): `task_walkthrough` records a captioned journey
    # through a finished app with Prospero and returns the MP4 address.
    "task_walkthrough": ("mcp_servers/task_walkthrough_server.py", "Built-in: Delivery walkthrough"),
    "sparks": ("mcp_servers/sparks_server.py", "Built-in: Global Sparks models"),
    "council": ("mcp_servers/council_server.py", "Built-in: Model councils"),
    "channel_connections": ("mcp_servers/channel_connections_server.py", "Built-in: Native channels"),
    "image_gen":  ("mcp_servers/image_gen_server.py",  "Built-in: Image Generation"),
    "memory":     ("mcp_servers/memory_server.py",     "Built-in: Memory"),
    "rag":        ("mcp_servers/rag_server.py",        "Built-in: RAG"),
    "email":      ("mcp_servers/email_server.py",      "Built-in: Email"),
    # The context engine: compile a packet and read its manifest, explain why a
    # source was or was not in it, and reach the stores the compiler draws from.
    # Owner-scoped through ODYSSEUS_MCP_CONTEXT_OWNER, like the memory server.
    "context":    ("mcp_servers/context_engine_server.py", "Built-in: Context Engine"),
    # The second brain: markdown vault search/read/write, typed entities, the
    # note graph and cross-entity timeline. Owner-scoped through
    # ODYSSEUS_MCP_BRAIN_OWNER, like the memory and context servers.
    "brain":      ("mcp_servers/brain_server.py", "Built-in: Brain"),
    # The code graph: symbol search/tracing/impact/architecture, module
    # communities and execution flows over `src.context_engine.code_index`'s
    # resolved graph. Not owner-scoped -- a code graph is per workspace, and
    # every tool takes its `root` explicitly (or the active workspace).
    "code_graph": ("mcp_servers/code_graph_server.py", "Built-in: Code graph"),
    # Prior art (GIT-08): reuse/adapt/write, with every repository name
    # checked live against the GitHub API before it reaches the user. Owns
    # no owner-scoped data (its only outbound calls are read-only GETs to
    # api.github.com), so unlike brain/context/memory it needs no owner env.
    "prior_art":  ("mcp_servers/prior_art_server.py", "Built-in: Prior art"),
    # Page pruning (src/research_prune.py): url/html/text + a question -> the
    # blocks worth reading, with scores. No owner-scoped data, no writes.
    "research_prune": ("mcp_servers/research_prune_server.py", "Built-in: Page pruning"),
    # Source authority (src/source_authority.py): what kind of site each cited URL
    # is and whether it is an official one. Host-only, read-only, no owner data.
    "source_authority": ("mcp_servers/source_authority_server.py", "Built-in: Source authority"),
    # Calibrated thresholds for typed decisions (src/decision_calibration.py).
    "decision_calibration": ("mcp_servers/decision_calibration_server.py", "Built-in: Decision calibration"),
    # Typed 3D scenes rendered headless with Blender (src/blender_scene): probe,
    # schema, validate, run, smoke. Writes only inside its own scenes folder
    # (BLENDER_SCENES_DIR/mcp); no owner-scoped data.
    "blender_scene": ("mcp_servers/blender_scene_server.py", "Built-in: Blender scenes"),
    "unity": ("mcp_servers/unity_server.py", "Built-in: Unity editor"),
    "godot": ("mcp_servers/godot_server.py", "Built-in: local scenes and debugging"),
    # Execution: process handles (start/read/write_stdin/stop/list) and the
    # sandbox probe (src/process_manager.py, src/sandbox_probe.py). The server
    # process holds its own handles in its own store; it is not owner-scoped.
    "execution": ("mcp_servers/execution_server.py", "Built-in: Execution"),
    # Harness diagnostics (src/history_projection.py, src/resource_claims.py,
    # src/bench/harness_pair.py): what the history projector would repair, what
    # a set of tool calls would claim, and the paired bench reports. Read-only,
    # no owner-scoped data.
    "harness": ("mcp_servers/harness_server.py", "Built-in: Harness diagnostics"),
    # Chat bridges (src/chat_bridges): `telegram_status`, read-only. Reads the
    # poller's snapshot, the settings and the chat mapping; never the token,
    # never writes, never talks to Telegram. Not owner-scoped.
    "chat_bridges": ("mcp_servers/chat_bridges_server.py", "Built-in: Chat bridges"),
    # Spotify (src/spotify.py): playback, devices, queue, search, playlists,
    # albums and the saved library with the owner's own PKCE login; without a
    # login every tool says how to connect the account.
    "spotify": ("mcp_servers/spotify_server.py", "Built-in: Spotify"),
    # How agents are set up here: named delegation routes, importing Claude
    # Code / Codex CLI / Cursor setups, and the conversations MCP client config.
    # A thin client of the app's own routes.
    "agent_setup": ("mcp_servers/agent_setup_server.py", "Built-in: Agent setup"),
    # GitHub (src/github_ops.py): labels (list / dry-run sync plan), release
    # notes and the release-ready checklist, on gh + local git. Read-only: the
    # label sync is a remote write behind policy + approval, which lives in the
    # agent tool and the Studio command, not here. Not owner-scoped.
    "github": ("mcp_servers/github_server.py", "Built-in: GitHub"),
    # Live public data with no keys (src/public_data): earthquakes, tropical cyclones,
    # aircraft near a point / identity / track, wind, satellite passes. Read-only GETs,
    # cached on disk with stale fallback (hoard_link.livefeed). Not owner-scoped.
    "public_data": ("mcp_servers/public_data_server.py", "Built-in: Public data"),
    "instruction_portability": ("mcp_servers/instruction_portability/server.py", "Built-in: Instruction portability"),
    # How a feature of a website is built, with evidence (src/web_explain): a fresh headless
    # browser records requests with initiators, DOM changes and JS coverage of the user's
    # actions, mapped to original modules through published source maps. Read-only; only
    # screenshots are written (DATA_DIR/web_explain). Not owner-scoped.
    "web_explain": ("mcp_servers/web_explain_server.py", "Built-in: Web feature explainer"),
    # Search everything at once (src/unified_search.py, the same as GET /api/search/all and Ctrl+K): chats, brain,
    # notes, documents, gallery, skills, board, projects and settings in one ranked list. Read-only; owner-scoped
    # through ODYSSEUS_MCP_SEARCH_OWNER or the call's `owner`.
    "unified_search": ("mcp_servers/unified_search_server.py", "Built-in: Search everything"),
    "connected_research": ("mcp_servers/connected_research_server.py", "Built-in: Connected-data research"),
    # A long text or stored tool result in five levels of detail (src/text_fold.py, the same as /api/fold): read it
    # level by level, section by section, instead of whole. Levels 3-5 use the global language model on demand.
    "text_fold": ("mcp_servers/text_fold_server.py", "Built-in: Fold long text by detail level"),
    # Streaming voice sessions over a chat (services/voice_stream.py through /api/voice): capabilities without
    # loading models, utterance replay or text into the ordinary turn, transcripts and spoken audio as events,
    # interrupt (speech only) and an explicit cancel of the turn. Not owner-scoped: the chat's owner runs the turn.
    "voice": ("mcp_servers/voice_server.py", "Built-in: Voice sessions"),
    "personal_assistants": ("mcp_servers/assistants_server.py", "Built-in: Personal assistants"),
    # Recipes learned from finished work, derived results with selective rebuild and the
    # decision/effect map (src/derivation_ops.py): the same three tools as the chat.
    # Owner-scoped through ODYSSEUS_MCP_DERIVATIONS_OWNER; runs nothing itself.
    "derivations": ("mcp_servers/derivations_server.py", "Built-in: Recipes and derivations"),
    # What was solved three times the same way and now runs without a model (src/procedures): the chat's `procedures_*`
    # tools and `page_fields`, over the running Faustus.
    "procedures": ("mcp_servers/procedures_server.py", "Built-in: Procedures"),
    # The small model that chooses the tools of a request (src/tool_router.py): ask it, see which one answers, change it.
    # Over the running Faustus, which has the connected apps.
    "tool_router": ("mcp_servers/tool_router_server.py", "Built-in: Tool router"),
    # A task the person shows once to Baird, rehearsed with another case and kept as a procedure (src/teach_mode/lessons.py).
    "teach": ("mcp_servers/teach_server.py", "Built-in: Teach a task"),
    # Reproducible delivery packages (src/delivery_package.py), the scope comparator (src/scope_compare.py) and the
    # commission office (src/commission_office.py): the same `delivery_package`, `scope_compare` and
    # `commission_office` tools as the chat. Owner-scoped through ODYSSEUS_MCP_DELIVERY_OWNER; reads the named files
    # and writes under DATA_DIR.
    "delivery": ("mcp_servers/delivery_server.py", "Built-in: Delivery, scope changes and commissions"),
    # App Dock (src/app_dock.py): the same three tools as the chat, over the running Faustus.
    "app_dock": ("mcp_servers/app_dock_server.py", "Built-in: App Dock"),
    # Skills the connected apps carry (src/connector_skills.py): which each connector brings and the text of one.
    "connector_skills": ("mcp_servers/connector_skills_server.py", "Built-in: Connector skills"),
    # Modern web guidance (src/web_guidance.py): the vendored Chrome-team guides, searched and read from disk.
    # The chat has the same operations as the native `web_guidance` tool. Read-only, not owner-scoped.
    "web_guidance": ("mcp_servers/web_guidance_server.py", "Built-in: Modern web guidance"),
    "data_boundary": ("mcp_servers/data_boundary_server.py", "Built-in: Data destinations"),
    "approval_inbox": ("mcp_servers/approval_inbox_server.py", "Built-in: Approval inbox"),
    "dojo": ("mcp_servers/dojo_server.py", "Built-in: Dojo"),
    # Test users (src/test_users/): somebody new, one errand, a throwaway copy of an app.
    "test_users": ("mcp_servers/test_users_server.py", "Built-in: Test users"),
    "quick_question": ("mcp_servers/quick_question_server.py", "Built-in: Quick question"),
    # Pizarra / Hoja (src/pizarra.py, src/hoja.py): the same tools as the chat, over the running Faustus.
    "pizarra": ("mcp_servers/pizarra_server.py", "Built-in: Pizarra whiteboard"),
    "sheet": ("mcp_servers/sheet_server.py", "Built-in: Hoja spreadsheet"),
    # Annotations and guided review (src/annotations.py): the chat's four tools plus adding and composing notes.
    "annotations": ("mcp_servers/annotations_server.py", "Built-in: Annotations and code review"),
    # User panels (src/panels.py) and Loop Cards (src/loop_card.py): the same tools as the chat.
    "panels": ("mcp_servers/panels_server.py", "Built-in: User panels"),
    "loop_cards": ("mcp_servers/loop_cards_server.py", "Built-in: Loop cards"),
    # Draft with an elephant, review with goldfish (src/goldfish.py): the same `goldfish_review` tool as the chat.
    # Owner-scoped through ODYSSEUS_MCP_GOLDFISH_OWNER.
    "goldfish": ("mcp_servers/goldfish_server.py", "Built-in: Goldfish reviews"),
}

# Built-in servers whose every tool is a 1:1 twin of a native agent tool
# (same module underneath). They stay connected -- the MCP panel shows them
# and any MCP client can use them -- but the agent's own tool retrieval skips
# their tools: indexing both put two copies of each answer in the top-k and
# pushed other relevant tools out of the turn (seen live: `code_graph_*` next
# to `mcp__code_graph__code_graph_*` for one question).
NATIVE_TWIN_SERVERS = frozenset({"app_dock", "web_guidance","pizarra", "sheet", "panels", "loop_cards", "goldfish", "delivery", "derivations", "procedures", "teach", "code_graph", "prior_art", "research_prune", "execution", "blender_scene", "unity", "godot", "github"})

# Single tools of other built-in servers that copy a native tool of the same name and accept nothing the native one
# does not (checked against the live schemas by tests/test_native_twin_tools.py). Same treatment as the servers above:
# connected and usable by any MCP client, not offered to the agent next to the native tool. Copies that can do more
# stay offered: email send_email (cc, bcc), reply_to_email (reply_all), read_email (message_id) and memory
# manage_memory (kind, lease_days).
NATIVE_TWIN_TOOLS: dict[str, frozenset[str]] = {
    "project_workspace": frozenset({"project_workspace"}),
    "email": frozenset({"list_email_accounts", "list_emails", "scan_email_unsubscribes", "unsubscribe_email",
                        "archive_email", "delete_email", "mark_email_read", "bulk_email"}),
    "context": frozenset({"context_recall"}),
    "harness": frozenset({"doc_lint"}),
    "image_gen": frozenset({"generate_image"}),
    "annotations": frozenset({"annotate_open", "annotations_list", "review_open", "review_guide"}),
}

# Parameters a listed copy needs only because it runs outside a chat session: the native tool takes the same value
# from the session (the active project), so they do not make the copy do more.
NATIVE_TWIN_SESSION_PARAMS: dict[str, frozenset[str]] = {
    "project_workspace": frozenset({"project_id"}),
    "annotations": frozenset({"session"}),
}


_SKILL_SHELF_TOOLS = frozenset({"skills_list", "skill_read", "skills_refresh", "skills_library", "skills_assign"})


def is_native_twin(qualified_name: str) -> bool:
    """True for `mcp__<server>__<tool>` that only mirrors a native tool: every tool of a NATIVE_TWIN_SERVERS server,
    or one listed in NATIVE_TWIN_TOOLS. The agent's tool index skips these and the footprint counts them as hidden."""
    name = str(qualified_name or "")
    if not name.startswith("mcp__"):
        return False
    server, _, tool = name[5:].partition("__")
    # The five shelf tools every family app carries (skills_list, skill_read, ...) are not retrieved
    # by meaning: forty near-identical copies would fill the top-k. A turn with an app in play gets
    # that app's skill_read (src/connector_skills.py).
    if tool in _SKILL_SHELF_TOOLS:
        return True
    return server in NATIVE_TWIN_SERVERS or tool in NATIVE_TWIN_TOOLS.get(server, frozenset())

# NPX-based built-in servers (run via npx, not Python).
#
# The browser's base args carry only the package; headless / profile /
# vision caps / CDP endpoint are derived from settings.json by
# `_browser_mcp_args` so the server can be reconfigured without editing code.
_BUILTIN_NPX_SERVERS = {
    "builtin_browser": {
        "name": "Built-in: Browser",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
    },
    # Optional second browser MCP, off by default (browser_devtools_mcp
    # setting). Gives the agent performance traces (Core Web Vitals),
    # network/console inspection and page audits that builtin_browser
    # (Playwright) does not expose. Launch flags are derived from the same
    # browser_* settings by `_devtools_mcp_args`, just like the Playwright
    # server's own args are derived by `_browser_mcp_args`.
    "builtin_devtools": {
        "name": "Built-in: Browser DevTools",
        "command": "npx",
        "args": ["-y", "chrome-devtools-mcp@latest"],
    },
}

BROWSER_SERVER_ID = "builtin_browser"
DEVTOOLS_SERVER_ID = "builtin_devtools"

# Defaults mirrored from src/settings.py DEFAULT_SETTINGS so this module keeps
# working when settings cannot be loaded (isolated test loads, early startup).
BROWSER_SETTING_DEFAULTS = {
    "browser_profile": "persistent",
    "browser_cdp_endpoint": "",
    "browser_headless": True,
    "browser_vision_caps": False,
    "browser_devtools_mcp": False,
}

# Flags that only make sense when Playwright LAUNCHES a browser; dropped when
# attaching to the user's own Chrome over CDP.
_LAUNCH_ONLY_FLAGS = ("--headless", "--isolated", "--no-sandbox", "--sandbox")
_LAUNCH_ONLY_VALUED_FLAGS = ("--user-data-dir", "--executable-path")

# Same idea for `chrome-devtools-mcp`, whose CLI uses its own flag spelling
# (camelCase, no --user-data-dir / --no-sandbox equivalents documented):
# https://www.npmjs.com/package/chrome-devtools-mcp — --headless, --isolated,
# --browserUrl <CDP endpoint>, --executablePath, --channel.
_DEVTOOLS_LAUNCH_ONLY_FLAGS = ("--headless", "--isolated")
_DEVTOOLS_LAUNCH_ONLY_VALUED_FLAGS = ("--executablePath", "--channel")

# Global flag to disable MCP if there are compatibility issues
MCP_DISABLED = os.environ.get("ODYSSEUS_DISABLE_MCP", "").lower() in ("1", "true", "yes")
BROWSER_MCP_REQUIRE_CACHE = os.environ.get("ODYSSEUS_BROWSER_MCP_REQUIRE_CACHE", "").lower() in ("1", "true", "yes")


# Strong references to the fire-and-forget startup tasks scheduled below.
# asyncio only keeps weak references to tasks created via create_task, so
# without this the GC can collect a task mid-execution and the server
# registration silently never runs. Mirrors _spawn_bg in routes/chat_helpers.py.
_BG_TASKS: set[asyncio.Task] = set()


def _spawn_bg(coro) -> asyncio.Task:
    """Schedule a background task and hold a strong reference until it finishes."""
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task

def _find_browser_executable() -> str:
    """Find a browser binary for the built-in Playwright MCP server.

    Docker images ship Debian's `chromium`; desktop installs may already have
    Chrome/Chromium in a conventional location. If nothing is found, return an
    empty string and let Playwright MCP use its own default browser/channel.
    """
    configured = os.environ.get("ODYSSEUS_BROWSER_EXECUTABLE", "").strip()
    if configured:
        return configured
    for name in ("google-chrome", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    for candidate in (
        "/opt/google/chrome/chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ):
        if os.path.isfile(candidate):
            return candidate
    return _playwright_chromium()


def _playwright_chromium() -> str:
    """The newest Chromium that Playwright has already downloaded here, or "". Without it the server looks for the
    installed Chrome, which some machines (Linux on ARM) cannot have."""
    folders = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""), os.path.join(os.path.expanduser("~"), ".cache", "ms-playwright")]
    found = [path for folder in folders if folder
             for path in glob.glob(os.path.join(glob.escape(folder), "chromium-*", "chrome-linux*", "chrome"))
             if os.access(path, os.X_OK)]

    def build(path: str) -> int:
        number = os.path.basename(os.path.dirname(os.path.dirname(path))).rpartition("-")[2]
        return int(number) if number.isdigit() else 0
    return max(found, key=build, default="")


def _browser_settings(settings=None) -> dict:
    """Effective browser settings: module defaults ← settings.json ← `settings`.

    `settings` (a mapping) lets callers and tests pin values explicitly; when
    it is None the saved settings are consulted, and any failure to read them
    falls back to the defaults so the server still starts.
    """
    effective = dict(BROWSER_SETTING_DEFAULTS)
    saved = settings
    if saved is None:
        try:
            from src.settings import load_settings
            saved = load_settings()
        except Exception:
            saved = {}
    for key in effective:
        try:
            value = saved.get(key)
        except AttributeError:
            value = None
        if value is not None:
            effective[key] = value
    return effective


def _truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _browser_profile_dir() -> str:
    """On-disk profile used when browser_profile == "persistent"."""
    configured = os.environ.get("ODYSSEUS_BROWSER_PROFILE_DIR", "").strip()
    if configured:
        return configured
    try:
        from src.constants import DATA_DIR
        data_dir = DATA_DIR
    except Exception:
        data_dir = os.path.join(get_app_root(), "data")
    return os.path.join(data_dir, "browser-profile")


def _strip_flag(args: list[str], flag: str, valued: bool = False) -> list[str]:
    out: list[str] = []
    skip = False
    for item in args:
        if skip:
            skip = False
            continue
        if item == flag:
            skip = valued
            continue
        if valued and item.startswith(flag + "="):
            continue
        out.append(item)
    return out


def _set_caps(args: list[str], want_vision: bool) -> list[str]:
    """Ensure/remove the `vision` entry of `--caps` (other caps are kept)."""
    caps: list[str] = []
    if "--caps" in args:
        idx = args.index("--caps")
        if idx + 1 < len(args):
            caps = [c.strip() for c in args[idx + 1].split(",") if c.strip()]
    out = _strip_flag(args, "--caps", valued=True)
    if want_vision and "vision" not in caps:
        caps.append("vision")
    if not want_vision and "vision" in caps:
        caps = [c for c in caps if c != "vision"]
    if caps:
        out.extend(["--caps", ",".join(caps)])
    return out


def _session_profile_dir(owner_id, task_id) -> str:
    """The WEB-03 per-owner/per-task profile directory for `(owner_id, task_id)`.

    Delegates entirely to `src.browser_sessions` (the WEB-03 authority for
    session lifecycle/policy -- see its module docstring) rather than
    re-deriving a profile path here: `open_session` is idempotent, so calling
    it again for an already-open session just returns the same directory
    instead of a second parallel notion of "the session's profile".
    """
    from src.browser_sessions import open_session
    return open_session(owner_id, task_id).profile_dir


def _browser_mcp_args(args: list[str], settings=None, *, owner_id=None, task_id=None) -> list[str]:
    """Return Playwright MCP args for the built-in browser.

    Settings (src/settings.py) decide headless / vision caps / profile /
    CDP endpoint; the legacy env overrides ODYSSEUS_BROWSER_EXECUTABLE,
    ODYSSEUS_BROWSER_ISOLATED and ODYSSEUS_BROWSER_NO_SANDBOX still win when
    they are set explicitly. Flags already present in `args` are respected.

    ``owner_id``/``task_id`` (WEB-03, lote 42): when BOTH are given (and the
    session isn't attaching over CDP or explicitly isolated), the launch uses
    `src.browser_sessions.open_session`'s per-(owner, task) profile directory
    instead of the single directory `_browser_profile_dir()` returns -- so a
    caller that knows which task is asking gets that task's own cookies/login
    state, isolated from every other owner and task. A caller that does not
    pass them (every call site today -- see the report) keeps getting the one
    shared persistent profile exactly as before: no capability lost, rule 3.
    """
    cfg = _browser_settings(settings)
    out = list(args or [])

    # Tool set: `--caps vision` adds the mouse_*_xy tools.
    out = _set_caps(out, _truthy(cfg.get("browser_vision_caps")))

    cdp = str(cfg.get("browser_cdp_endpoint") or "").strip()
    if cdp:
        # Attach to a browser the user already runs: launch-only flags would
        # be ignored at best and refuse to start at worst.
        for flag in _LAUNCH_ONLY_FLAGS:
            out = _strip_flag(out, flag)
        for flag in _LAUNCH_ONLY_VALUED_FLAGS:
            out = _strip_flag(out, flag, valued=True)
        if "--cdp-endpoint" not in out:
            out.extend(["--cdp-endpoint", cdp])
        return out

    if _truthy(cfg.get("browser_headless", True)):
        if "--headless" not in out:
            out.append("--headless")
    else:
        out = _strip_flag(out, "--headless")

    if "--executable-path" not in out:
        browser = _find_browser_executable()
        if browser:
            out.extend(["--executable-path", browser])

    # Profile: explicit env wins, else the setting. "persistent" pins the
    # profile under DATA_DIR so cookies and logins survive restarts.
    isolated_env = os.environ.get("ODYSSEUS_BROWSER_ISOLATED")
    if isolated_env is not None and isolated_env.strip() != "":
        isolated = _truthy(isolated_env)
    else:
        isolated = str(cfg.get("browser_profile") or "persistent").strip().lower() == "isolated"
    if "--isolated" not in out and "--user-data-dir" not in out:
        if isolated:
            out.append("--isolated")
        elif owner_id and task_id:
            out.extend(["--user-data-dir", _session_profile_dir(owner_id, task_id)])
        else:
            out.extend(["--user-data-dir", _browser_profile_dir()])

    if os.environ.get("ODYSSEUS_BROWSER_NO_SANDBOX", "1").lower() not in ("0", "false", "no"):
        if "--no-sandbox" not in out and "--sandbox" not in out:
            out.append("--no-sandbox")
    return out


def browser_launch_args(settings=None) -> list[str]:
    """The full argv (after `npx`) the built-in browser would start with now."""
    return _browser_mcp_args(_BUILTIN_NPX_SERVERS[BROWSER_SERVER_ID]["args"], settings)


def _devtools_mcp_args(args: list[str], settings=None) -> list[str]:
    """Return chrome-devtools-mcp args derived from the same browser_*
    settings that shape the Playwright server (`_browser_mcp_args`).

    No per-(owner, task) profile here: chrome-devtools-mcp is a debugging/
    performance tool, not a place agent web sessions run, so it only ever
    needs the one shared configuration.
    """
    cfg = _browser_settings(settings)
    out = list(args or [])

    cdp = str(cfg.get("browser_cdp_endpoint") or "").strip()
    if cdp:
        # Attach to the user's own Chrome: launch-only flags would be
        # ignored at best and refuse to start at worst.
        for flag in _DEVTOOLS_LAUNCH_ONLY_FLAGS:
            out = _strip_flag(out, flag)
        for flag in _DEVTOOLS_LAUNCH_ONLY_VALUED_FLAGS:
            out = _strip_flag(out, flag, valued=True)
        if "--browserUrl" not in out:
            out.extend(["--browserUrl", cdp])
        return out

    if _truthy(cfg.get("browser_headless", True)):
        if "--headless" not in out:
            out.append("--headless")
    else:
        out = _strip_flag(out, "--headless")

    isolated = str(cfg.get("browser_profile") or "persistent").strip().lower() == "isolated"
    if isolated:
        if "--isolated" not in out:
            out.append("--isolated")
    else:
        out = _strip_flag(out, "--isolated")

    if "--executablePath" not in out:
        browser = _find_browser_executable()
        if browser:
            out.extend(["--executablePath", browser])

    return out


def devtools_launch_args(settings=None) -> list[str]:
    """The full argv (after `npx`) the built-in DevTools server would start
    with now, regardless of whether `browser_devtools_mcp` is currently on."""
    return _devtools_mcp_args(_BUILTIN_NPX_SERVERS[DEVTOOLS_SERVER_ID]["args"], settings)


def _browser_env(base_dir: str) -> dict[str, str]:
    cache_home = os.environ.get(
        "ODYSSEUS_BROWSER_MCP_CACHE",
        os.path.join(base_dir, "data", "local", "playwright-mcp-cache"),
    )
    os.makedirs(cache_home, exist_ok=True)
    return {
        "XDG_CACHE_HOME": cache_home,
        "PLAYWRIGHT_BROWSERS_PATH": os.path.join(cache_home, "browsers"),
    }


def _npx_server_launch(server_id: str, *, owner_id=None, task_id=None) -> tuple[list[str], dict | None]:
    """(args, env) for one NPX built-in, with browser settings applied.

    ``owner_id``/``task_id`` pass straight through to `_browser_mcp_args`
    (see its docstring, WEB-03) -- ``None`` (the default, and every current
    caller) keeps the existing single shared profile.
    """
    cfg = _BUILTIN_NPX_SERVERS[server_id]
    base_dir = get_app_root()
    if server_id == BROWSER_SERVER_ID:
        args = _browser_mcp_args(cfg["args"], owner_id=owner_id, task_id=task_id)
        if "--user-data-dir" in args:
            try:
                os.makedirs(args[args.index("--user-data-dir") + 1], exist_ok=True)
            except (OSError, IndexError):
                pass
        return args, _browser_env(base_dir)
    if server_id == DEVTOOLS_SERVER_ID:
        return _devtools_mcp_args(cfg["args"]), None
    return list(cfg["args"]), None


async def connect_builtin_npx_server(mcp_manager, server_id: str, *, owner_id=None, task_id=None) -> bool:
    """Start (or restart after a crash) one NPX built-in and register it.

    Shared by startup, the crash-reconnect path in McpManager and
    `restart_builtin_browser`. Records the argv the server was launched with
    on the connection so a later settings change can be detected.

    ``owner_id``/``task_id`` (WEB-03): forwarded to `_npx_server_launch` so a
    future per-session launch (spawning a dedicated browser MCP process for
    one task, rather than reusing the single global one) has an entrypoint
    that already resolves the right profile directory. Today's one call site
    (`src/mcp_manager.py`'s startup/reconnect loop) does not pass them, so the
    global shared profile remains the fallback for every existing caller --
    see the report for the exact call-site change a per-session PROCESS still
    needs.
    """
    cfg = _BUILTIN_NPX_SERVERS.get(server_id)
    if not cfg:
        return False
    npx_path = _find_npx()
    # Only name the session when there is one: tests (and older overrides)
    # replace _npx_server_launch with a one-argument fake, and the global
    # profile path must stay byte-identical to what it was.
    if owner_id is not None or task_id is not None:
        args, env = _npx_server_launch(server_id, owner_id=owner_id, task_id=task_id)
    else:
        args, env = _npx_server_launch(server_id)
    logger.info(f"Starting NPX server: {cfg['name']} ({npx_path} {' '.join(args)})")
    ok = await mcp_manager.connect_server(
        server_id=server_id,
        name=cfg["name"],
        transport="stdio",
        command=npx_path,
        args=args,
        env=env,
    )
    setter = getattr(mcp_manager, "set_connection_meta", None)
    if callable(setter):
        setter(server_id, launch_args=list(args))
    else:  # pragma: no cover - minimal fakes
        conn = mcp_manager.get_all_statuses().get(server_id)
        if isinstance(conn, dict):
            conn["launch_args"] = list(args)
    if ok:
        logger.info(f"Built-in NPX server registered: {cfg['name']}")
    else:
        logger.warning(f"Built-in NPX server failed to connect: {cfg['name']}")
    return ok


async def restart_builtin_browser(mcp_manager) -> bool:
    """Stop the built-in browser server and start it again with the current
    settings (profile, headless, vision caps, CDP endpoint)."""
    try:
        await mcp_manager.disconnect_server(BROWSER_SERVER_ID)
    except Exception as e:  # pragma: no cover - best effort teardown
        logger.warning(f"Browser MCP teardown before restart failed: {e}")
    return await connect_builtin_npx_server(mcp_manager, BROWSER_SERVER_ID)


async def restart_builtin_devtools(mcp_manager, settings=None) -> bool:
    """(Re)apply the `browser_devtools_mcp` setting to the DevTools server.

    Unlike `restart_builtin_browser` (always-on, only its argv changes), the
    DevTools server does not exist at all until enabled, so this is also the
    start/stop hook the toggle uses: it always tears down whatever is
    running first, then reconnects only when the setting (or the `settings`
    override, for tests) is currently true. Returns whether the server is
    connected afterwards.
    """
    try:
        await mcp_manager.disconnect_server(DEVTOOLS_SERVER_ID)
    except Exception as e:  # pragma: no cover - best effort teardown
        logger.warning(f"DevTools MCP teardown before restart failed: {e}")
    cfg = _browser_settings(settings)
    if not _truthy(cfg.get("browser_devtools_mcp")):
        return False
    return await connect_builtin_npx_server(mcp_manager, DEVTOOLS_SERVER_ID)


def close_browser_session_for_task(owner_id, task_id, *, delete_profile: bool = True) -> bool:
    """Close the WEB-03 per-task browser session, if one was open.

    A thin delegate to `src.browser_sessions.close_session` (True iff a
    session for `(owner_id, task_id)` was actually open) -- the caller this
    lote could not reach is the point where an agent run ends (`src/agent_
    loop.py`, out of this lote's file scope beyond `_trim_route_request_
    messages`; see the report), so this is the hook that call needs, not a
    second close implementation.

    `delete_profile=False` closes the session bookkeeping (so a later
    `open_session` for the same task starts fresh) without deleting the
    per-task profile directory on disk -- `disconnect_session_browser` below
    uses that when only tearing down the live subprocess.
    """
    from src.browser_sessions import close_session
    return close_session(owner_id, task_id, delete_profile=delete_profile)


def session_browser_server_id(owner_id, task_id) -> str:
    """The `McpManager` connection id for one (owner, task)'s OWN browser MCP
    subprocess -- distinct from the single shared `BROWSER_SERVER_ID`, so
    `connect_session_browser` below can register more than one live browser
    connection on the same manager at once, each its own npx child process
    with its own `--user-data-dir` (`src.browser_sessions._profile_dir_for`).

    Hashed the same way `browser_sessions._safe_component` hashes a raw id
    into a profile directory segment: this id ends up in `McpManager`
    dictionaries and the MCP stderr log filename
    (`src.mcp_manager.stderr_log_path`), so it gets the same "no raw id, no
    path tricks" treatment rather than a second, weaker sanitiser."""
    from src.browser_sessions import _safe_component
    return f"{BROWSER_SERVER_ID}:{_safe_component(owner_id)}:{_safe_component(task_id)}"


async def connect_session_browser(
    mcp_manager, owner_id, task_id, *,
    allow_downloads: bool = False, allow_logins: bool = False,
) -> "tuple[bool, str]":
    """WEB-03: connect a browser MCP subprocess isolated to ONE (owner,
    task) -- the acceptance case this lote closes ("a project must not see
    another project's authenticated session; closing a task must not delete
    the user's personal browser session").

    Before this, `_browser_mcp_args`/`_npx_server_launch` already computed a
    per-session `--user-data-dir` when given `owner_id`/`task_id` (lote 42),
    but every real caller connected under the single shared
    `BROWSER_SERVER_ID` -- so two sessions calling in "isolated" launch args
    would still collide on the SAME McpManager connection entry (last one to
    connect wins the live subprocess). This registers the connection under
    `session_browser_server_id(owner_id, task_id)` instead: a distinct
    dedicated child process and profile directory per session, able to
    coexist with the shared browser AND with every other session's browser
    on the same manager.

    Opens (or resumes) the session's `src.browser_sessions` bookkeeping
    first, so the profile directory `_npx_server_launch` resolves and the
    policy (`allow_downloads`/`allow_logins`) this session declared are the
    same object `disconnect_session_browser`/`src.browser_sessions.
    policy_allows` read later. Returns `(connected, server_id)` -- the
    caller (out of this lote's file scope; see the report for the exact
    integration point) needs the id to route that session's browser tool
    calls (`mcp__<server_id>__*`) and to disconnect the right connection.
    """
    from src.browser_sessions import open_session

    open_session(owner_id, task_id, allow_downloads=allow_downloads, allow_logins=allow_logins)
    server_id = session_browser_server_id(owner_id, task_id)
    cfg = _BUILTIN_NPX_SERVERS[BROWSER_SERVER_ID]
    npx_path = _find_npx()
    args, env = _npx_server_launch(BROWSER_SERVER_ID, owner_id=owner_id, task_id=task_id)
    logger.info(f"Starting session browser MCP for task {task_id!r}: {npx_path} {' '.join(args)}")
    ok = await mcp_manager.connect_server(
        server_id=server_id,
        name=f"{cfg['name']} (session)",
        transport="stdio",
        command=npx_path,
        args=args,
        env=env,
    )
    setter = getattr(mcp_manager, "set_connection_meta", None)
    if callable(setter):
        setter(server_id, launch_args=list(args), owner_id=str(owner_id or ""), task_id=str(task_id or ""))
    if ok:
        logger.info(f"Session browser MCP connected: {server_id}")
    else:
        logger.warning(f"Session browser MCP failed to connect: {server_id}")
    return ok, server_id


async def disconnect_session_browser(mcp_manager, owner_id, task_id, *, delete_profile: bool = True) -> bool:
    """WEB-03: tear down ONE session's browser MCP connection.

    Disconnects only `session_browser_server_id(owner_id, task_id)` -- never
    `BROWSER_SERVER_ID`, the single shared connection every other caller
    still uses -- and then closes the `src.browser_sessions` bookkeeping for
    that same key. `delete_profile` (default True, "a task ending cleans up
    after itself") removes that task's own per-session profile directory;
    it can never reach `_browser_profile_dir()`'s directory, which lives
    under a completely different, unrelated path this function never
    references -- the WEB-03 "closing a task does not delete the user's
    personal browser session" acceptance case, true by construction rather
    than by a check that could be skipped or forgotten.
    """
    server_id = session_browser_server_id(owner_id, task_id)
    try:
        await mcp_manager.disconnect_server(server_id)
    except Exception as e:  # noqa: BLE001 - best-effort teardown, mirrors restart_builtin_browser
        logger.warning(f"Session browser MCP teardown failed for {server_id}: {e}")
    return close_browser_session_for_task(owner_id, task_id, delete_profile=delete_profile)


def browser_launch_is_stale(mcp_manager) -> bool:
    """True when the running browser server was started with different argv
    than the current settings produce (i.e. a restart would apply them)."""
    conn = mcp_manager.get_all_statuses().get(BROWSER_SERVER_ID)
    if not isinstance(conn, dict) or conn.get("status") != "connected":
        return False
    launched = conn.get("launch_args")
    if launched is None:
        return False
    try:
        return list(launched) != browser_launch_args()
    except Exception:
        return False


def devtools_launch_is_stale(mcp_manager) -> bool:
    """True when the running DevTools server was started with different argv
    than the current settings produce, OR the setting was switched off while
    it is still connected (a restart would then disconnect it, not relaunch
    it — see `restart_builtin_devtools`)."""
    conn = mcp_manager.get_all_statuses().get(DEVTOOLS_SERVER_ID)
    if not isinstance(conn, dict) or conn.get("status") != "connected":
        return False
    if not _truthy(_browser_settings().get("browser_devtools_mcp")):
        return True
    launched = conn.get("launch_args")
    if launched is None:
        return False
    try:
        return list(launched) != devtools_launch_args()
    except Exception:
        return False


def builtin_python_env(base_dir: str) -> dict[str, str]:
    """Environment for built-in Python MCP subprocesses.

    The app root must be importable so mcp_servers can import local modules, but
    replacing PYTHONPATH entirely hides site-packages in container/dev launches
    that rely on PYTHONPATH for their active environment.
    """
    existing = os.environ.get("PYTHONPATH", "")
    parts = [base_dir]
    for item in existing.split(os.pathsep):
        if item and item not in parts:
            parts.append(item)
    from src.constants import internal_api_base
    from core.middleware import INTERNAL_TOOL_TOKEN
    return {"PYTHONPATH": os.pathsep.join(parts),
            "FAUSTUS_INTERNAL_API_URL": internal_api_base(),
            "FAUSTUS_INTERNAL_TOOL_TOKEN": INTERNAL_TOOL_TOKEN,
            "FAUSTUS_CHANNELS_API_URL": internal_api_base(),
            "FAUSTUS_CHANNELS_INTERNAL_TOKEN": INTERNAL_TOOL_TOKEN}


async def register_builtin_servers(mcp_manager):
    """Connect all built-in MCP servers to the manager."""
    if MCP_DISABLED:
        logger.info("Built-in MCP servers disabled via ODYSSEUS_DISABLE_MCP")
        return

    base_dir = get_app_root()
    python = sys.executable

    async def _connect_python_server(server_id: str, script_path: str, name: str):
        try:
            ok = await mcp_manager.connect_server(
                server_id=server_id,
                name=name,
                transport="stdio",
                command=python,
                args=[script_path],
                env=builtin_python_env(base_dir),
            )
            if ok:
                logger.info(f"Built-in MCP server registered: {name}")
            else:
                logger.warning(f"Built-in MCP server failed to connect: {name}")
        except asyncio.CancelledError:
            logger.warning(f"Built-in MCP server {name} cancelled")
            raise
        except BaseException as e:
            logger.warning(f"Built-in MCP server {name} error: {type(e).__name__}: {e}")

    # FAUSTUS_BUILTIN_MCP narrows the built-in servers to a comma list of ids
    # ("none" = no built-in server, browser included). A headless agent in a
    # container starts only what the work needs: every server is a process
    # with its own interpreter and ~60 MB, and a small task container has
    # 2 GB in all.
    _only = os.environ.get("FAUSTUS_BUILTIN_MCP", "").strip().lower()
    _allowed = None if not _only else {s.strip() for s in _only.split(",") if s.strip() and s.strip() != "none"}
    for server_id, (script, name) in _BUILTIN_SERVERS.items():
        if _allowed is not None and server_id not in _allowed:
            continue
        script_path = os.path.join(base_dir, script)
        if not os.path.exists(script_path):
            logger.warning(f"Built-in MCP server script not found: {script_path}")
            continue
        _spawn_bg(_connect_python_server(server_id, script_path, name))

    # Register NPX-based servers in the background (they take longer to start)
    npx_path = _find_npx()
    logger.info(f"NPX binary resolved to: {npx_path}")

    async def _start_npx_servers():
        await asyncio.sleep(3)  # let Python servers finish first
        for server_id, cfg in _BUILTIN_NPX_SERVERS.items():
            if _allowed is not None and server_id not in _allowed:
                continue
            if server_id == DEVTOOLS_SERVER_ID and not _truthy(_browser_settings().get("browser_devtools_mcp")):
                # Off by default (settings.py DEFAULT_SETTINGS): unlike
                # builtin_browser this one does not start until an admin
                # opts in, so a fresh install never downloads its package.
                continue
            # Browser automation is a shipped built-in, so the default path
            # lets `npx -y` install @playwright/mcp on first start. Locked-down
            # installs can opt back into the old no-network startup behavior
            # with ODYSSEUS_BROWSER_MCP_REQUIRE_CACHE=1.
            pkg_spec = _npx_package_from_args(list(cfg["args"]))
            if BROWSER_MCP_REQUIRE_CACHE and pkg_spec and not await _is_npx_package_cached(npx_path, pkg_spec):
                logger.warning(
                    f"{cfg['name']} is not available.\n"
                    f"  Reason: npm package {pkg_spec!r} is not installed in the npx cache.\n"
                    f"  Impact: tools provided by this MCP server will be unavailable.\n"
                    f"  Fix:    {os.path.basename(npx_path)} -y {pkg_spec} --version\n"
                    f"          (run once, then restart Faustus)\n"
                    f"  Notes:  ODYSSEUS_BROWSER_MCP_REQUIRE_CACHE=1 is set, "
                    f"so Faustus will not install browser automation on startup."
                )
                continue

            try:
                await connect_builtin_npx_server(mcp_manager, server_id)
            except asyncio.CancelledError:
                raise
            except BaseException as e:
                logger.warning(f"Built-in NPX server {cfg['name']} error: {type(e).__name__}: {e}")

    _spawn_bg(_start_npx_servers())


def _npx_package_from_args(args):
    """Pick the package spec out of an npx args list shaped like
    ['-y', '<package@version>', ...flags]. Returns None if the
    convention doesn't match (we then skip the cache check and just
    try the connect)."""
    if not args:
        return None
    if "-y" in args:
        idx = args.index("-y") + 1
        if idx < len(args) and not args[idx].startswith("-"):
            return args[idx]
    # No -y prefix: first non-flag arg is the package
    for a in args:
        if not a.startswith("-"):
            return a
    return None


async def _is_npx_package_cached(npx_path, package_spec, timeout_s=5):
    """Probe whether an npx package is already in the local cache.

    First checks the local `_npx` cache for an installed package. If the
    package is not found there, falls back to `npx --no-install <pkg>
    --version` so older npm layouts still work without downloading.
    """
    if _is_package_in_npx_cache(package_spec):
        return True

    try:
        proc = await create_subprocess_exec_hidden(
            npx_path, "--no-install", package_spec, "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except NotImplementedError:
        try:
            result = run_hidden(
                [npx_path, "--no-install", package_spec, "--version"],
                capture_output=True,
                timeout=timeout_s,
            )
        except (subprocess.TimeoutExpired, OSError, ValueError):
            return False
        return result.returncode == 0 and bool(result.stdout.strip())
    except (OSError, ValueError):
        return False
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return False
    except asyncio.CancelledError:
        # The probe was cancelled (e.g. app shutdown). Reap the child so it
        # isn't orphaned, then propagate the cancellation.
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise
    return proc.returncode == 0 and bool(stdout.strip())


def _is_package_in_npx_cache(package_spec):
    """Return True when npm's `_npx` cache already contains package_spec."""
    package_name = _npx_package_name(package_spec)
    if not package_name:
        return False

    for cache_root in _npm_cache_roots():
        npx_root = os.path.join(cache_root, "_npx")
        if _npx_cache_contains_package(npx_root, package_name):
            return True
    return False


def _npx_package_name(package_spec):
    """Strip a version/range suffix from an npm package spec."""
    if not package_spec:
        return ""
    if package_spec.startswith("@"):
        parts = package_spec.split("@", 2)
        if len(parts) >= 3:
            return f"@{parts[1]}"
        return package_spec
    return package_spec.split("@", 1)[0]


def _npm_cache_roots():
    roots = []
    configured = os.environ.get("npm_config_cache")
    if configured:
        roots.append(os.path.expanduser(configured))
    roots.append(os.path.join(os.path.expanduser("~"), ".npm"))
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        roots.append(os.path.join(local_app_data, "npm-cache"))
    return list(dict.fromkeys(roots))


def _npx_cache_contains_package(npx_root, package_name):
    if not os.path.isdir(npx_root):
        return False
    package_path = os.path.join("node_modules", *package_name.split("/"), "package.json")
    try:
        entries = list(os.scandir(npx_root))
    except OSError:
        return False
    for entry in entries:
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        cached_name = _cached_package_name(os.path.join(entry.path, package_path))
        if is_dir and cached_name == package_name:
            return True
    return False


def _cached_package_name(package_json_path):
    try:
        with open(package_json_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    return str(data.get("name", "")).strip()
