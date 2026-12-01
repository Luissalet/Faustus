"""Shared test configuration - ensure project root is on sys.path and stub heavy deps."""
import sys
import os
import types
import importlib.util
import pytest

# No test may download models or weights. A fresh checkout has no embedding
# cache, and the tool index then fetched a 640 MB model from the public hub in
# the middle of a run. Offline, the libraries use only what is already cached
# and the tool index falls back to its lexical floor. Set before any import of
# the hub client, which reads it once. FAUSTUS_TEST_ALLOW_DOWNLOADS=1 opts out.
if os.environ.get("FAUSTUS_TEST_ALLOW_DOWNLOADS") != "1":
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"


@pytest.fixture(autouse=True)
def no_live_hoard_services(monkeypatch):
    """Migration tests must not fetch through the user's running family."""
    from src.hoard_link import fam_web, _famsvc
    monkeypatch.setattr(fam_web, "fetch", lambda *a, **k: {"ok": False, "error": "hub unreachable"})
    monkeypatch.setattr(_famsvc, "call_tool", lambda *a, **k: {
        "ok": False, "kind": "hub_down", "error": "hub unreachable"})


@pytest.fixture(autouse=True)
def desktop_app_seen_open(monkeypatch):
    """On Windows the desktop tools are offered only while the desktop app runs
    (src/host_tools.py). Tests must not depend on whether this machine has it
    open: they see it open unless a test patches the probe itself."""
    from src import host_tools
    monkeypatch.setattr(host_tools, "_app_process_running", lambda: True)
    monkeypatch.setattr(host_tools, "_app_cache", [0.0, False])


_CHROMA_EXPORTED = bool(os.environ.get("CHROMADB_HOST") or os.environ.get("CHROMADB_PORT"))


@pytest.fixture(autouse=True)
def no_live_chroma(monkeypatch):
    """Tests never reach the ChromaDB the running instance uses (localhost:8100).

    Each worker has its own temporary data folder, so the tool index named a new
    collection after it on the running ChromaDB and embedded the whole tool
    catalogue into it: about 45 s of CPU per worker (eight at once on a full
    run, enough to hit the 120 s timeout and kill the worker) and one
    abandoned collection per worker per run on the user's server. Without a
    reachable ChromaDB the index uses its in-memory lane and the cached vectors
    the session copies into its data folder (below). A ChromaDB the caller
    exported (CHROMADB_HOST/PORT) is used as given; a test that wants one
    brings its own (a fake client, a PersistentClient, a socket on another
    port)."""
    if _CHROMA_EXPORTED:
        return
    from src import chroma_client
    real = chroma_client._port_open

    def port_open(host, port, timeout=None):
        if str(host).lower() in ("localhost", "127.0.0.1", "::1") and int(port) == 8100:
            return False
        return real(host, port, timeout)

    monkeypatch.setattr(chroma_client, "_port_open", port_open)
    # Each test starts without a cached client and leaves none behind: a test
    # that connected a fake client at localhost:8100 used to leave it in the
    # singleton, and later health checks asked the real server behind it.
    monkeypatch.setattr(chroma_client, "_client", None)
    monkeypatch.setattr(chroma_client, "_client_addr", None)


@pytest.fixture(autouse=True)
def no_live_browser_lanes(monkeypatch):
    """Browser reads take a lane at the family Hub (#265): tests never reach the running one (a test opts in with its own stub)."""
    monkeypatch.setenv("FAUSTUS_BROWSER_LANES", "0")


@pytest.fixture(autouse=True)
def no_live_turn_receipts(monkeypatch):
    """Saving a reply posts a receipt to the family Hub (#268): tests never reach the running one."""
    from src import turn_receipt
    monkeypatch.setattr(turn_receipt, "_send", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def isolated_detached_ledger(monkeypatch, tmp_path):
    """The detached-process ledger lives under BASE_DIR/data/runtime, outside the
    ODYSSEUS_DATA_DIR redirection, and server_runtime spares the processes it lists on
    shutdown: a faked spawn must never write the running checkout's ledger (#1113)."""
    from src import process_launch
    ledger = str(tmp_path / "runtime" / "detached.json")
    monkeypatch.setattr(process_launch, "detached_ledger_path", lambda: ledger)


@pytest.fixture(autouse=True)
def isolated_agent_mailbox(monkeypatch, tmp_path):
    """The agent mailbox (#235) keeps its own database and mirrors to the Hub: tests get a private
    database and never reach the running Hub."""
    from src import agent_mailbox
    monkeypatch.setattr(agent_mailbox, "_send", lambda *a, **k: False)
    monkeypatch.setattr(agent_mailbox, "_db_override", str(tmp_path / "agent_mailbox.sqlite3"))
    agent_mailbox._URGENT.clear()
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _hermetic_dotenv():
    """Keep the checkout's own .env out of the test process.

    app.py calls ``load_dotenv()`` at import, which finds the developer's .env
    beside it and writes every key into os.environ for the rest of the worker.
    A .env with AUTH_ENABLED=false turned auth off for every later test in that
    worker: owner-scope and 401/403 tests passed alone and failed under xdist as
    soon as an earlier test on the same worker had imported app. A discovery
    call (no path, no stream) and a call naming the checkout's .env are no-ops
    here; any other path or a stream (a test's own .env, setup.py with a
    patched BASE_DIR) still loads.
    """
    try:
        import dotenv
        import dotenv.main
    except ImportError:
        return
    real = dotenv.main.load_dotenv
    if getattr(real, "_faustus_hermetic", False):
        return
    checkout_env = os.path.normcase(os.path.abspath(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")))

    def load_dotenv(dotenv_path=None, stream=None, *args, **kwargs):
        if dotenv_path is None and stream is None:
            return False
        if dotenv_path is not None and stream is None:
            try:
                if os.path.normcase(os.path.abspath(os.fspath(dotenv_path))) == checkout_env:
                    return False
            except TypeError:
                pass
        return real(dotenv_path, stream, *args, **kwargs)

    load_dotenv._faustus_hermetic = True
    dotenv.load_dotenv = load_dotenv
    dotenv.main.load_dotenv = load_dotenv


_hermetic_dotenv()

# Importing core.database below runs init_db() at import time, and its default
# (sqlite:///./data/app.db) can't be opened in a clean worktree because SQLite
# won't create the missing ./data parent dir - pytest then dies during
# collection, before any test module loads. Default to an in-memory DB for the
# test session so collection is deterministic and writes no repo-local
# artifacts. An explicit DATABASE_URL (a real test/CI database) is preserved.
# This only unblocks collection/import-time init; it does not provide a shared
# file-backed DB across processes - tests needing that must set DATABASE_URL.
#
# Whatever the caller exported, the session never works on the checkout's own
# data/ folder or backups/ folder: that is where the Faustus the person uses
# runs from, and a test that migrated its app.db left a copy in
# backups/pre-migration. An exported name that points there is dropped, so the
# session falls back to a throwaway database and data folder of its own.
_CHECKOUT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _inside(path, folder):
    try:
        path = os.path.normcase(os.path.realpath(os.path.join(_CHECKOUT_ROOT, path)))
        folder = os.path.normcase(os.path.realpath(folder))
        return os.path.commonpath([path, folder]) == folder
    except ValueError:  # another drive
        return False


for _name, _folder in (("ODYSSEUS_DATA_DIR", "data"), ("ODYSSEUS_BACKUP_DIR", "backups"),
                       ("FAUSTUS_BACKUP_DIR", "backups")):
    if os.environ.get(_name) and _inside(os.environ[_name], os.path.join(_CHECKOUT_ROOT, _folder)):
        del os.environ[_name]
try:
    from tests._checkout_guard import sqlite_url_files as _sqlite_url_files
    # Any SQLite URL the application accepts (any driver, `file:` URIs, relative
    # paths), resolved the way core/database.py reads it.
    if any(_inside(_file, os.path.join(_CHECKOUT_ROOT, "data"))
           for _file in _sqlite_url_files(os.environ.get("DATABASE_URL", ""), _CHECKOUT_ROOT)):
        del os.environ["DATABASE_URL"]
except ImportError:  # no SQLAlchemy: core.database is stubbed below and opens nothing
    pass
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

# Everything else under DATA_DIR (run logs, traces, checkpoints, scorecards,
# audit logs, stores) went to the checkout's own data/ folder, where an
# instance running from the same checkout reads it as its own: a full run
# left test run logs, test questions, test checkpoints and test records
# there. The session gets a data folder of its own (one per xdist worker)
# unless the caller chose one. Set before anything under src/ is imported,
# because src.constants reads it once.
if "ODYSSEUS_DATA_DIR" not in os.environ:
    # Embedding models are downloaded into DATA_DIR/fastembed_cache: keep
    # using the checkout's cache instead of fetching them again per session.
    os.environ.setdefault("FASTEMBED_CACHE_PATH", os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "fastembed_cache"))
    import atexit as _atexit
    import shutil as _shutil
    import tempfile as _tempfile
    _TEST_DATA_DIR = _tempfile.mkdtemp(prefix="faustus-test-data-")
    os.environ["ODYSSEUS_DATA_DIR"] = _TEST_DATA_DIR
    _atexit.register(_shutil.rmtree, _TEST_DATA_DIR, True)
    # The tool index embeds every tool description once and keeps the
    # vectors in DATA_DIR/tool_index_cache.json. A fresh data folder made
    # every session embed all of them again: minutes per session, and
    # parallel workers doing it at once ran a small machine out of memory.
    # Start from a copy of the checkout's cache (read, never written back).
    _cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "data", "tool_index_cache.json")
    if os.path.isfile(_cache):
        try:
            _shutil.copy2(_cache, os.path.join(_TEST_DATA_DIR, "tool_index_cache.json"))
        except OSError:
            pass


@pytest.fixture(autouse=True)
def isolated_changeset_receipts(tmp_path_factory):
    """New completion hooks must never write test receipts to the real app.

    Allocate lazily: most tests don't use evidence history at all.
    """
    from src import changeset_store
    allocated = []
    def path():
        if not allocated:
            allocated.append(tmp_path_factory.mktemp("receipts") / "receipts.sqlite3")
        return allocated[0]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(changeset_store, "default_path", path)
        yield


@pytest.fixture(autouse=True)
def clean_dead_host_cooldown():
    """`llm_core` remembers which hosts stopped answering, in module-level
    dicts that outlive a test.

    That memory is the point in production -- it is what stops a turn paying
    a full timeout per round for an engine that is not there. In a test run
    it is cross-contamination: one test pointing at an unreachable endpoint
    cools that host, and a later test that expects a probe silently gets the
    cooldown path instead. It was always possible through `llm_call`; it
    became common once the keep-alive ping and the context-length probe
    started feeding the same table, and it showed as two route tests that
    pass alone and fail in the suite.
    """
    from src import git_repo_list, llm_core, probe_backoff
    llm_core._dead_hosts.clear()
    llm_core._host_fails.clear()
    probe_backoff.clear()
    # The repo list's status cache (src/git_repo_list.py) would serve one
    # test's tmp repo state to the next test that reuses the path.
    git_repo_list.clear_cache()
    yield
    llm_core._dead_hosts.clear()
    llm_core._host_fails.clear()
    probe_backoff.clear()


@pytest.fixture(autouse=True)
def isolated_period_budget(tmp_path_factory):
    """The period ledger, the failure breaker and the provider cooldowns are
    process-wide state (a SQLite ledger plus module dicts). Each test gets an
    empty ledger of its own and a closed breaker with no cooldowns, so a test
    that books spend or opens the breaker cannot change the next one."""
    from src import period_budget, unattended_breaker
    period_budget.set_db_path(str(tmp_path_factory.mktemp("period") / "period_budget.sqlite3"))
    period_budget.reset_for_tests()
    yield
    period_budget.reset_for_tests()
    period_budget.set_db_path(None)


@pytest.fixture(autouse=True)
def clean_bash_probe_cache():
    """`find_bash` probes once and keeps the answer in a module global.

    Right again in production -- the probe walks a handful of install paths
    and the answer does not change while the process lives. In a test run it
    is cross-contamination: any test that fakes `which` (the stray-tmux test
    fakes it for every name) poisons the cache with a path that does not
    exist, and the next test that really runs a command spawns it and dies
    with WinError 2. It shows as a test that passes alone and fails in the
    suite -- and it crosses files, so the file it fails in is innocent.
    """
    from core import platform_compat
    platform_compat._BASH_PROBED = False
    platform_compat._BASH_CACHE = None
    yield
    platform_compat._BASH_PROBED = False
    platform_compat._BASH_CACHE = None


@pytest.fixture(autouse=True)
def isolated_settings_file(tmp_path_factory, monkeypatch):
    """No test may write into the checkout's real data/settings.json.

    `src/settings.py`'s `SETTINGS_FILE` was never isolated here, so any test
    that reaches the real `set_setting`/`save_settings` -- directly, or
    through a helper that writes as a side effect (`src.safe_mode.quarantine`,
    `src.extension_manifest.record_install_or_update`, the `manage_settings`
    agent tool, ...) -- wrote into the actual checkout's `data/settings.json`.
    A stray `disabled_tools` entry left there then broke unrelated tests
    depending on run order (`tests/test_browser_mcp_reconnect.py`'s
    fake-server tests read that same real setting through
    `src.mcp_manager.builtin_browser_policy_disabled`) -- not reproducible
    from any single test in isolation, hence isolating every test by default
    here rather than chasing one "guilty" test file.
    """
    from src import settings as settings_mod
    path = tmp_path_factory.mktemp("settings") / "settings.json"
    monkeypatch.setattr(settings_mod, "SETTINGS_FILE", str(path))
    settings_mod._invalidate_caches()
    monkeypatch.setitem(settings_mod.DEFAULT_SETTINGS, "tool_approval_mode", "ask")
    settings_mod._invalidate_caches()
    yield
    settings_mod._invalidate_caches()


@pytest.fixture(autouse=True)
def isolated_run_logs(tmp_path_factory, monkeypatch):
    """Agent-run replay logs live in `DATA_DIR/runs`. Tests that drove
    detached runs wrote thirty `sess-a.jsonl`/`live1.jsonl`-style logs into
    the checkout's own data folder, where the instance running from it
    listed and pruned them as real runs. Each test gets its own folder."""
    import os as _os
    from src import agent_runs, constants
    runs = tmp_path_factory.mktemp("runs")
    real_data_dir = constants.DATA_DIR

    def _isolated_runs_dir() -> str:
        # A test that points DATA_DIR somewhere of its own keeps the real
        # layout (readers such as the cost report join DATA_DIR/runs too).
        if constants.DATA_DIR != real_data_dir:
            return _os.path.join(constants.DATA_DIR, "runs")
        return str(runs)

    monkeypatch.setattr(agent_runs, "_runs_dir", _isolated_runs_dir)
    yield


@pytest.fixture(autouse=True)
def isolated_question_store(tmp_path_factory, monkeypatch):
    """Open questions (`ask_user` cards) live in `DATA_DIR/questions.sqlite3`.
    A test that drove the agent loop to an `ask_user` card left a real,
    unanswerable question in the checkout's store, and the instance running
    from that checkout showed it in its notification tray."""
    from src import question_store
    path = tmp_path_factory.mktemp("questions") / "questions.sqlite3"
    monkeypatch.setattr(question_store, "default_path", lambda: path)
    yield


@pytest.fixture(autouse=True)
def isolated_managed_objectives(tmp_path_factory):
    from services import objective_locations
    allocated = []
    def path():
        if not allocated:
            allocated.append(tmp_path_factory.mktemp('managed-objectives'))
        return str(allocated[0])
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(objective_locations, 'managed_root', path)
        yield

@pytest.fixture(autouse=True)
def isolated_kv_rate_history(tmp_path_factory, monkeypatch):
    """`vram_fit.remember_kv_rate` persists accumulated KV-cache-rate
    observations (`KV_HISTORY`) to `DATA_DIR/kv_rate_history.json` so a slow,
    occasional session survives a restart instead of losing every point it
    built up. Several existing tests (`test_vram_admission.py`,
    `test_l66_hw01_concurrent_admit.py`) call `remember_kv_rate` directly and
    never isolate `DATA_DIR`; without this they would write into the real
    checkout's data dir on every run, and leak points between tests besides.
    Point the file at a scratch path and start each test with clean
    in-memory tables. `.clear()`, not reassignment: `routes/model_routes.py`
    aliases `_KV_RATES = vram_fit.KV_RATES` at import time, and swapping in a
    new dict object here would leave that alias pointing at the old one."""
    from src import vram_fit
    path = tmp_path_factory.mktemp("kv_history") / "kv_rate_history.json"
    monkeypatch.setattr(vram_fit, "_kv_history_path", lambda: str(path))
    monkeypatch.setattr(vram_fit, "_kv_history_loaded", True)
    vram_fit.KV_HISTORY.clear()
    vram_fit.KV_RATES.clear()
    yield
    vram_fit.KV_HISTORY.clear()
    vram_fit.KV_RATES.clear()


@pytest.fixture(autouse=True)
def isolated_local_speed_cache(tmp_path_factory, monkeypatch):
    """`llm_core.remember_local_speed` persists learned decode-speed figures
    to `DATA_DIR/local_speed.json` (CMP-08 follow-up: `local_latency` falls
    back to this when no live measurement exists yet this process). Same
    shape as `isolated_kv_rate_history` above and for the same reason: point
    the file at a scratch path, and start each test with a clean in-memory
    table and the "already loaded from disk" flag pre-set, so no test run
    writes into the real checkout's data dir or leaks a fake tps figure
    between tests. A test that wants to exercise the disk-hydration path
    itself resets `_LOCAL_SPEED_LOADED_FROM_DISK` back to False locally."""
    from src import llm_core
    path = tmp_path_factory.mktemp("local_speed") / "local_speed.json"
    monkeypatch.setattr(llm_core, "_local_speed_path", lambda: str(path))
    monkeypatch.setattr(llm_core, "_LOCAL_SPEED_LOADED_FROM_DISK", True)
    monkeypatch.setattr(llm_core, "_LOCAL_SPEED_LAST_PERSIST", 0.0)
    llm_core._LOCAL_SPEED.clear()
    yield
    llm_core._LOCAL_SPEED.clear()


@pytest.fixture(autouse=True)
def fresh_ports_cache():
    """`process_center._ports_by_pid_cached()` keeps one process-wide, ~2.5s
    cached scan (PENDIENTES §101). Without a reset, a test that populates it
    could feed a stale or fake scan to the next test that runs within that
    window — cross-contamination the same shape as `clean_dead_host_cooldown`
    above."""
    import sys as _sys
    pc = _sys.modules.get("src.process_center")
    if pc is not None:
        pc._PORTS_CACHE.update({"at": 0.0, "value": None})
    yield
    if pc is not None:
        pc._PORTS_CACHE.update({"at": 0.0, "value": None})


@pytest.fixture(autouse=True)
def fresh_session_toolsets():
    """The agent loop remembers each chat's last tool set; tests reuse session
    ids freely, so each starts without that memory."""
    import sys as _sys
    loop = _sys.modules.get("src.agent_loop")
    if loop is not None and hasattr(loop, "_SESSION_TOOLSETS"):
        loop._SESSION_TOOLSETS.clear()
        # Never read sets another test (or worker) saved to disk.
        loop._SESSION_TOOLSETS_LOADED = True
    yield

@pytest.fixture(autouse=True)
def fresh_local_model_slot(monkeypatch):
    """Every test gets its own local-model slot, and the servers it names
    have one generation pipe unless the test says otherwise: the real
    llama-server on a developer machine (four slots on 8081) must not decide
    whether two calls share it, and a test that leaves the process-wide lock
    held must not break the next one's event loop."""
    import sys as _sys
    core = _sys.modules.get("src.llm_core")
    if core is not None and hasattr(core, "_LOCAL_MODEL_LOCK"):
        import asyncio as _asyncio
        monkeypatch.setattr(core, "_LOCAL_MODEL_LOCK", _asyncio.Lock())
        monkeypatch.setattr(core, "_LOCAL_MODEL_CURRENT", {})
        monkeypatch.setattr(core, "_LOCAL_MODEL_WAITING_FOREGROUND", 0)
        if hasattr(core, "_LOCAL_MODEL_SHARED"):
            monkeypatch.setattr(core, "_LOCAL_MODEL_SHARED", {"host": "", "model": "", "count": 0})

            async def _one_slot(url):
                return 1
            monkeypatch.setattr(core, "_server_slots", _one_slot)
    yield


# Child processes the tests spawn (node for the JS contract tests, python for
# scripts) must speak UTF-8 regardless of the host code page: on Windows the
# default is cp1252, and every test that pipes an arrow or an accent through a
# subprocess used to die with a UnicodeEncode/DecodeError.
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
os.environ.setdefault("PYTHONUTF8", "1")

# On Windows `bash` on PATH is usually the WSL launcher in System32, which
# fails with "execvpe(/bin/bash) failed" when no distro is installed. Tests
# that exercise shell snippets need a real POSIX shell: put Git for Windows'
# bash first when it is installed (bash -n, pipes, `||` chains all work there).
if os.name == "nt":
    # usr\bin (the real MSYS bash + coreutils) before bin\bash.exe: the latter
    # is a launcher that puts Git's own usr\bin in front of PATH again, which
    # would shadow the fake `cat`/`python3` shims some tests prepend to PATH.
    _git_bash_dirs = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "usr", "bin"),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Git", "usr", "bin"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Git", "bin"),
    ]
    _git_bash_exe = ""
    for _d in _git_bash_dirs:
        if _d and os.path.isfile(os.path.join(_d, "bash.exe")):
            os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")
            _git_bash_exe = os.path.join(_d, "bash.exe")
            break
    # PATH order is not enough for `subprocess.run(["bash", ...])`: CreateProcess
    # searches System32 (the WSL stub) BEFORE the PATH directories. Resolve a
    # bare `bash` argv[0] to Git Bash for the test session so shell-snippet
    # tests run the same POSIX shell they run on Linux/macOS.
    if _git_bash_exe:
        import subprocess as _subprocess

        _orig_popen_init = _subprocess.Popen.__init__

        def _popen_init(self, args, *a, **kw):
            try:
                if (isinstance(args, (list, tuple)) and args and isinstance(args[0], str)
                        and args[0].lower() in ("bash", "bash.exe") and not kw.get("shell")):
                    args = [_git_bash_exe, *list(args[1:])]
            except Exception:
                pass
            return _orig_popen_init(self, args, *a, **kw)

        _subprocess.Popen.__init__ = _popen_init

# Pre-import real heavy modules BEFORE any test file's module-level stubs can
# replace them with MagicMock. Some test files (e.g. test_llm_core_sanitize_*)
# stub sqlalchemy/core.database at module scope with `if mod not in sys.modules`,
# which fires during collection. If the real module hasn't been imported yet,
# the stub wins and contaminates every subsequent test that needs the real ORM.
try:
    import sqlalchemy  # noqa: F401
    import sqlalchemy.orm  # noqa: F401
    import core.database  # noqa: F401
    import src.database
except ImportError:
    pass  # not installed - the stubs below will handle it

def _has_module(mod_name: str) -> bool:
    try:
        return importlib.util.find_spec(mod_name) is not None
    except (ImportError, ValueError):
        return False


# Stub optional dependencies only when they are not installed. Do not replace
# real FastAPI/Starlette/Pydantic modules: route tests import their subpackages.
for mod_name in [
    "sqlalchemy", "sqlalchemy.orm", "sqlalchemy.types", "sqlalchemy.ext", "sqlalchemy.ext.declarative",
    "sqlalchemy.ext.hybrid", "sqlalchemy.sql", "sqlalchemy.sql.expression",
    "sqlalchemy.sql.sqltypes", "bcrypt", "pyotp",
    "httpx", "fastapi", "fastapi.responses", "fastapi.routing",
    "starlette", "starlette.responses", "starlette.middleware", "starlette.middleware.base",
    "pydantic",
]:
    if mod_name not in sys.modules and not _has_module(mod_name):
        sys.modules[mod_name] = MagicMock()

if "src.database" not in sys.modules:
    _db = types.ModuleType("src.database")
    _db.SessionLocal = MagicMock()
    _db.ModelEndpoint = MagicMock()
    sys.modules["src.database"] = _db

# Pre-import core.models before test_agent_loop.py's module-level stubs
# run (it replaces sys.modules['core.models'] with a MagicMock during
# collection, which breaks session import in subsequent tests).
import core.models  # noqa: E402

def pytest_configure(config):
    """Register the dynamic taxonomy ``sub_*`` markers before collection.

    The stable ``area_*`` markers are declared in ``pyproject.toml``. The
    per-file ``sub_*`` markers are derived from the test filenames here so that
    unknown-mark warnings still surface genuine typos outside the taxonomy. This
    only registers marker names; it imports no production module.
    """
    import pathlib
    from tests import _checkout_guard
    from tests._taxonomy import discover_markers

    _checkout_guard.start()

    tests_dir = pathlib.Path(__file__).parent
    paths = list(tests_dir.rglob("test_*.py")) + list(tests_dir.rglob("*_test.py"))
    for marker_name in discover_markers(paths):
        if marker_name.startswith("sub_"):
            config.addinivalue_line("markers", f"{marker_name}: taxonomy sub-area marker")


def pytest_sessionfinish(session, exitstatus):
    """A run that added a copy to the checkout's backups/pre-migration or changed
    its data/app.db fails, whichever test did it (tests/_checkout_guard.py)."""
    from tests import _checkout_guard
    found = _checkout_guard.changes()
    if found:
        sys.stderr.write("\nTHE TEST RUN TOUCHED THE CHECKOUT'S OWN DATA:\n  " + "\n  ".join(found) + "\n")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_collection_modifyitems(config, items):
    """Tag each collected test with its taxonomy ``area_*`` and ``sub_*`` markers.

    Collection-time only: this adds markers and nothing else. It does not skip,
    reorder, or deselect tests, mutate fixtures or the environment, or import any
    production module. See ``tests/_taxonomy.py`` for the classification rules.
    """
    import pytest
    from tests._taxonomy import markers_for_path

    for item in items:
        path = getattr(item, "path", None) or item.fspath
        for marker_name in markers_for_path(path):
            item.add_marker(getattr(pytest.mark, marker_name))


_BROWSERS_PATH_AT_START = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")


def pytest_collection_finish(session):
    """Drop a Playwright browsers path that a test module set while it was being
    collected and that does not exist on this machine.

    tests/acceptance/test_a21_embed_two_sessions.py sets
    PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers (the container layout) at import.
    Every xdist worker collects every module, so on Windows every later
    Playwright launch in the run looked for chromium under \\opt\\pw-browsers
    and failed, although the browsers sit in the default per-user folder. A
    path the caller exported, or one that exists, is kept.
    """
    value = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if value and value != _BROWSERS_PATH_AT_START and not os.path.isdir(value):
        os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)


# The two switches that turn route-level auth off (src/auth_helpers.require_user,
# src/owner_identity.auth_disabled). Anything that leaves one of them set after
# its test makes every later owner-scope / 401 / 403 / admin-only test on that
# xdist worker pass the wrong way round or fail, far from the cause.
_AUTH_ENV_KEYS = ("AUTH_ENABLED", "LOCALHOST_BYPASS")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    item._faustus_auth_env = {key: os.environ.get(key) for key in _AUTH_ENV_KEYS}
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    """After every fixture of the test has been torn down (monkeypatch included),
    put the auth switches back as they were before the test and name the test
    that changed them, so the leak is fixed where it starts."""
    yield
    before = getattr(item, "_faustus_auth_env", None)
    if before is None:
        return
    leaked = {}
    for key, old in before.items():
        new = os.environ.get(key)
        if new == old:
            continue
        leaked[key] = new
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old
    if leaked:
        import warnings
        warnings.warn(f"{item.nodeid} left {leaked} in os.environ after its teardown; "
                      "restored so later tests keep auth on", RuntimeWarning)


@pytest.fixture(autouse=True)
def fresh_llama_slots():
    """`src.llama_slots` remembers each llama-server's slot count and which
    chat holds which slot; a test that mocked /slots must not make a later
    test's payload carry an `id_slot`."""
    from src import llama_slots
    llama_slots.reset()
    yield
    llama_slots.reset()


@pytest.fixture
def code_mode_host_runtime(monkeypatch):
    """Tests of the host runtime ask for it explicitly: the default Code Mode
    runtime is the confined (container) one."""
    from src.code_mode import confined
    real = confined.resolve_runtime
    monkeypatch.setattr(confined, "resolve_runtime",
                        lambda explicit=None, default=None: real(explicit or "host"))


def _container_test_image():
    """An image that can run real container tests here, or None.

    ``FAUSTUS_TEST_CONTAINER_IMAGE`` overrides; otherwise the sandbox image
    Faustus builds, then a plain Python image, whichever is already on the
    machine. Nothing is pulled: a machine without a reachable Docker daemon or
    without one of these images skips the container tests instead of failing.
    """
    import shutil
    import subprocess
    if shutil.which("docker") is None:
        return None
    candidates = [os.environ.get("FAUSTUS_TEST_CONTAINER_IMAGE"), "faustus-sandbox:1",
                  "python:3.12-slim"]
    try:
        if subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                          capture_output=True, timeout=20).returncode != 0:
            return None
        for image in filter(None, candidates):
            if subprocess.run(["docker", "image", "inspect", image],
                              capture_output=True, timeout=20).returncode == 0:
                return image
    except Exception:
        return None
    return None


@pytest.fixture(scope="session")
def container_test_image():
    image = _container_test_image()
    if image is None:
        pytest.skip("no reachable Docker daemon with a usable image (set "
                    "FAUSTUS_TEST_CONTAINER_IMAGE to one that has python3)")
    return image
