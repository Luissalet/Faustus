"""System usage API — what `ollama ps` + `nvidia-smi` + a RAM/CPU gauge show,
as one JSON document the chat UI can poll while a local model generates.

GET /api/system/usage
{
  "ts": 1725000000.0,
  "ollama": {"reachable": true, "base": "http://127.0.0.1:11434",
             "models": [{"name", "size", "size_vram", "gpu_pct", "cpu_pct",
                         "context_length", "expires_at", "parameter_size",
                         "quantization",
                         "gpus": [1] | [0, 1] | [],        # the card(s) it sits on
                         "placement": "single|split|cpu|unknown",
                         "per_gpu": [{"index", "bytes"|null}]}]},
  "external_runners": [{"model", "endpoint_name", "engine": "llama.cpp",
                         "context_length", "footprint_bytes", "footprint_measured",
                         "generating", "unloadable": false}],  # src/runner_providers.py —
                        # self-hosted OpenAI-compatible runners (llama.cpp's llama-server)
                        # holding a model, which `ollama.*` above never sees
  "resident": {"models": [{"model", "engine", "loaded_by", "loaded_by_kind", "endpoint", "port",
                           "pid", "bytes", "measured", "weights_bytes",
                           "gpus": [{"index", "bytes"|null}], "context_length", "generating"}],
               "others": [{"pid", "name", "hint", "loaded_by", "bytes", "gpus"}]},
               # src/model_residency.py: every model in memory, who loaded it,
               # what it holds and where; other processes holding >= 256 MB
  "gpu": [{"index", "name", "util", "mem_used", "mem_total", "temp",
           "power", "power_limit",              # MiB / °C / W, from nvidia-smi
           "uuid", "bus_id", "mem_free",
           "models": [{"name", "bytes"|null}],  # loaded models resident on THIS card
           "runner_pids": [15948]}],
  "orphans": [{"pid", "name", "started", "gpus", "bytes", "blob"}],  # runners no server owns
  "gpu_pool": {"count": 2, "mem_used", "mem_total", "mem_free",   # sums (MiB)
               "util": max, "util_avg", "power": sum, "power_limit": sum,
               "temp": max, "names": [...]},   # {} when no GPU
  "gpu_mem": {"supported": true,               # Windows WDDM counters
              "ollama": {"shared": 0, "dedicated": 7.6e9, "spilling": false}},
  "sysmem_fallback": {"exposed": false, "manual_only": true, "steps": [...]},
  "cpu": {"percent": 12.5, "count": 32},
  "ram": {"used": 40.1e9, "total": 137.0e9, "percent": 29.3},
  "process": {"pid": 1234, "rss_bytes": 3.1e8, "vms_bytes": 1.2e9,   # PERF-04:
              "num_threads": 41, "num_fds": 62},   # (or num_handles on Windows)
              # Faustus's OWN footprint, not the machine's — a leak here does
              # not show up in "cpu"/"ram" until it has already caused one.
  "errors": ["nvidia-smi: not found"],       # non-fatal collection problems
  "health": {"score": 62, "grade": "C", "collected": true,   # src/health.py
             "components": [{"name", "label", "value", "weight", "state", "why"}],
             "missing": ["gpu", "vram"]}     # a signal with NO source scores 0
}

The `health` block is built only from what this document really carries (plus
the disk headroom where Faustus writes and how the last hour's dispatched jobs
ended, both read without a subprocess). A component nothing reported counts as
**zero**, not as "fine": a machine nothing has been collected from is not a
healthy machine, it is an unknown one, and the panel says "no data source yet"
instead of drawing a plausible zero. `agent_health_score` off removes the key
and the answer is byte-identical to what it was.

`gpu` is each card's own VRAM; `gpu_mem` is the part nvidia-smi cannot see —
system RAM the driver paged GPU allocations into over PCIe. Ollama filling
that up is a ~20x slowdown with every other gauge still reading green, so the
widget calls it out. See src/gpu_shared_memory.py for why. With two cards
Ollama 0.33 places each model on the card with the most free memory and
splits one that fits no single card; `gpu_pool` is the sum the fit
arithmetic works against and src/gpu_placement.py says where each model
went.

Everything is best-effort: a missing nvidia-smi or an unreachable Ollama just
leaves that section empty. Results are cached for ~1s so several browser tabs
polling at once do not fork nvidia-smi per request.

``GET /api/system/usage`` also answers in robot mode (``?robot=1`` /
``?format=toon``, src/robot_envelope.py), carrying the LEAN projection of this
document (src/robot_projection.py): one flat, scalar-only row per card, per
loaded model and per orphaned runner — which is the tabular shape TOON
collapses to one header plus one line per row — with the pool sums, the CPU
and the RAM as folded scalar keys beside them — plus the `health` block as a
fourth table (`name`, `state`, `weight`, `value` per component) with the score,
the grade, `reporting` of `of` and `missing` folded beside it, so a coordinator
in robot mode can see that a component said `no_data` rather than reading an
absent reading as a measured zero. The per-card model list, the per-model
`per_gpu` split, the card UUIDs, each component's `label` and `why` prose and
the driver-panel prose stay in the full answer. A call without those query
parameters answers as it always did.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Request

from src import gpu_placement, nvidia_drs, vram_fit
from src import gpu_shared_memory
from src import health
from src import model_residency
from src import runner_providers
from src import robot_envelope as robot
from src import robot_projection as lean
from core.middleware import require_admin
from src.auth_helpers import require_user
from src.hoard_link._process import run_hidden

logger = logging.getLogger(__name__)

_CACHE_TTL = 1.0

#: How old a served-stale reading may get before a caller waits for a fresh
#: one instead. Serving stale numbers is what keeps the widget from blocking
#: the interface; serving them FOREVER, when every refresh behind it keeps
#: failing, would put a gauge on screen that quietly stopped being about now.
#: Generous on purpose -- well past the slowest collection measured (12.9 s
#: with a turn running) -- so the fast path stays the normal one.
_CACHE_MAX_STALE = 30.0
#: Held while a background refresh is in flight, so a burst of polls starts
#: exactly one of them instead of one each.
_refreshing = asyncio.Lock()
_cache: Dict[str, Any] = {"ts": 0.0, "data": None}
_cache_lock = asyncio.Lock()

# The driver policy changes when a human opens the Control Panel, not on a
# timer — reading it on every poll would be silly.
_POLICY_TTL = 300.0
_policy_cache: Dict[str, Any] = {"ts": 0.0, "data": None}


def _ollama_base() -> str:
    base = os.getenv("OLLAMA_BASE_URL") or os.getenv("OLLAMA_HOST") or ""
    base = base.strip()
    if not base:
        host = (os.getenv("LLM_HOST") or "127.0.0.1").strip() or "127.0.0.1"
        base = f"http://{host}:11434"
    if not base.startswith("http"):
        base = "http://" + base
    return base.rstrip("/")


async def _collect_ollama(client: httpx.AsyncClient) -> Dict[str, Any]:
    base = _ollama_base()
    out: Dict[str, Any] = {"reachable": False, "base": base, "models": []}
    try:
        r = await client.get(f"{base}/api/ps", timeout=2.5)
        if r.status_code != 200:
            out["error"] = f"HTTP {r.status_code}"
            return out
        data = r.json()
        out["reachable"] = True
        for m in data.get("models") or []:
            size = int(m.get("size") or 0)
            vram = int(m.get("size_vram") or 0)
            gpu_pct = round(100.0 * vram / size) if size else 0
            details = m.get("details") or {}
            out["models"].append({
                "name": m.get("name") or m.get("model"),
                "size": size,
                "size_vram": vram,
                "gpu_pct": gpu_pct,
                "cpu_pct": max(0, 100 - gpu_pct) if size else 0,
                "context_length": m.get("context_length"),
                "expires_at": m.get("expires_at"),
                "parameter_size": details.get("parameter_size"),
                "quantization": details.get("quantization_level"),
                "family": details.get("family"),
            })
    except (httpx.HTTPError, ValueError) as e:
        out["error"] = str(e)[:200]
    return out


_NVSMI_FIELDS = [
    "index", "name", "utilization.gpu", "memory.used", "memory.total",
    "temperature.gpu", "power.draw", "power.limit",
    # Appended, so the columns above keep their positions: the uuid / bus id
    # are what nvidia-smi's compute-apps listing names a card by.
    "uuid", "pci.bus_id", "memory.free",
]


def _num(v: str) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_gpu_query(stdout: str) -> List[Dict[str, Any]]:
    """Rows of ``--query-gpu=<_NVSMI_FIELDS>`` → one dict per card (MiB,
    °C, W), with empty ``models`` / ``runner_pids`` for the placement pass
    to fill in."""
    gpus: List[Dict[str, Any]] = []
    for line in (stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < len(_NVSMI_FIELDS):
            continue
        mem_total = _num(parts[4])
        mem_used = _num(parts[3])
        mem_free = _num(parts[10])
        if mem_free is None and mem_total is not None and mem_used is not None:
            mem_free = max(0.0, mem_total - mem_used)
        gpus.append({
            "index": int(_num(parts[0]) or 0),
            "name": parts[1],
            "util": _num(parts[2]),
            "mem_used": mem_used,
            "mem_total": mem_total,
            "temp": _num(parts[5]),
            "power": _num(parts[6]),
            "power_limit": _num(parts[7]),
            "uuid": parts[8],
            "bus_id": parts[9],
            "mem_free": mem_free,
            "models": [],
            "runner_pids": [],
        })
    return gpus


def _collect_gpu() -> tuple[List[Dict[str, Any]], Optional[str]]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        # Standard Windows install location when PATH does not include it.
        for cand in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.exists(cand):
                exe = cand
                break
    if not exe:
        return [], "nvidia-smi: not found"
    try:
        proc = run_hidden(
            [exe, f"--query-gpu={','.join(_NVSMI_FIELDS)}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return [], f"nvidia-smi: {e}"
    if proc.returncode != 0:
        return [], f"nvidia-smi exit {proc.returncode}: {(proc.stderr or '').strip()[:200]}"
    return parse_gpu_query(proc.stdout or ""), None


def gpu_pool(gpus: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The cards as one: memory and power summed, utilisation and temperature
    at their maximum (the pill's busy dot and the hot-card warning care about
    the worst card, not the average — though the average is there too).
    ``{}`` without a GPU."""
    if not gpus:
        return {}

    def _sum(key: str) -> Optional[float]:
        vals = [g.get(key) for g in gpus if g.get(key) is not None]
        return float(sum(vals)) if vals else None

    def _max(key: str) -> Optional[float]:
        vals = [g.get(key) for g in gpus if g.get(key) is not None]
        return float(max(vals)) if vals else None

    utils = [g.get("util") for g in gpus if g.get("util") is not None]
    mem_total = _sum("mem_total")
    mem_used = _sum("mem_used")
    mem_free = _sum("mem_free")
    if mem_free is None and mem_total is not None and mem_used is not None:
        mem_free = max(0.0, mem_total - mem_used)
    return {
        "count": len(gpus),
        "mem_used": mem_used,
        "mem_total": mem_total,
        "mem_free": mem_free,
        "util": _max("util"),
        "util_avg": round(sum(utils) / len(utils), 1) if utils else None,
        "power": _sum("power"),
        "power_limit": _sum("power_limit"),
        "temp": _max("temp"),
        "names": [str(g.get("name") or "") for g in gpus],
        "name": gpu_shared_memory.pool_name([str(g.get("name") or "") for g in gpus]),
    }


def _merge_placement(ollama: Dict[str, Any], gpus: List[Dict[str, Any]], report: Dict[str, Any]) -> None:
    """Write src/gpu_placement's answer onto the ollama rows and the cards."""
    models = (report or {}).get("models") or {}
    for m in ollama.get("models") or []:
        info = models.get(m.get("name")) or {}
        m["gpus"] = list(info.get("gpus") or [])
        m["placement"] = info.get("placement") or ("cpu" if not int(m.get("size_vram") or 0) else "unknown")
        m["per_gpu"] = [dict(p) for p in (info.get("per_gpu") or [])]
        if info.get("pid") is not None:
            m["pid"] = info.get("pid")
    per_gpu = (report or {}).get("gpus") or {}
    for g in gpus:
        slot = per_gpu.get(g.get("index")) or {}
        g["models"] = [dict(x) for x in (slot.get("models") or [])]
        g["runner_pids"] = list(slot.get("runner_pids") or [])


def _collect_host() -> Dict[str, Any]:
    out: Dict[str, Any] = {"cpu": {}, "ram": {}}
    try:
        import psutil
        out["cpu"] = {"percent": psutil.cpu_percent(interval=None), "count": psutil.cpu_count()}
        vm = psutil.virtual_memory()
        out["ram"] = {"used": int(vm.used), "total": int(vm.total), "percent": vm.percent}
    except Exception as e:  # psutil missing or failing
        out["error"] = f"psutil: {e}"
    return out


def _collect_process() -> Dict[str, Any]:
    """PERF-04: Faustus's OWN process footprint, not the whole machine's.

    `_collect_host()` answers "is the box under pressure"; this answers "is
    FAUSTUF ITSELF the reason" — a leaked file descriptor, a thread that never
    joins, an RSS that only grows turn over turn are all invisible in the
    system-wide CPU/RAM gauge until they have already taken the box down.

    `num_fds()` (POSIX) and `num_handles()` (Windows) are mutually exclusive
    on psutil.Process — probed via `hasattr` rather than a platform check so
    this reads correctly under Wine/other odd combinations too. Whichever is
    unavailable is simply absent from the dict, not reported as zero.
    """
    out: Dict[str, Any] = {}
    try:
        import psutil
        p = psutil.Process()
        with p.oneshot():
            mem = p.memory_info()
            out["pid"] = p.pid
            out["rss_bytes"] = int(mem.rss)
            out["vms_bytes"] = int(getattr(mem, "vms", 0) or 0)
            out["num_threads"] = int(p.num_threads())
            if hasattr(p, "num_fds"):
                out["num_fds"] = int(p.num_fds())
            elif hasattr(p, "num_handles"):
                out["num_handles"] = int(p.num_handles())
    except Exception as e:  # psutil missing or failing — never break the gauges
        out["error"] = f"psutil: {e}"
    return out


def _disk_reading() -> Optional[Dict[str, Any]]:
    """Headroom where Faustus writes (DATA_DIR): one statvfs, no subprocess.
    None when the path cannot be measured — that is a missing source, not a
    full disk."""
    try:
        from src.constants import DATA_DIR
        usage = shutil.disk_usage(DATA_DIR)
    except Exception:  # noqa: BLE001 - no DATA_DIR, no filesystem answer
        return None
    total = int(getattr(usage, "total", 0) or 0)
    free = int(getattr(usage, "free", 0) or 0)
    if total <= 0:
        return None
    pct = 100.0 * free / total
    gb = free / (1024 ** 3)
    if gb < 2 or pct < 5:
        state = "bad"
    elif pct < 15:
        state = "warn"
    else:
        state = "ok"
    return health.reading(state, f"{gb:.1f} GB free of {total / (1024 ** 3):.0f} GB where Faustus writes",
                          f"{gb:.1f} GB free ({pct:.0f}%)")


def _dispatch_reading() -> Optional[Dict[str, Any]]:
    """How the dispatched jobs of the last hour ended, from what src/dispatch.py
    already holds in memory. A process that has run none says `no_data` — no
    job is not the same as no problem."""
    try:
        from src import dispatch
        counts = dispatch.recent_counts(3600.0)
    except Exception as e:  # noqa: BLE001
        logger.debug("health: dispatch counts unavailable: %s", e)
        return None
    if not counts.get("jobs"):
        return None
    if counts.get("failed"):
        state, note = "bad", f"{counts['failed']} of {counts['jobs']} failed in the last hour"
    elif counts.get("partial"):
        state, note = "warn", f"{counts['partial']} of {counts['jobs']} came back partial in the last hour"
    else:
        state, note = "ok", f"{counts['jobs']} job(s) in the last hour, none failed"
    return health.reading(state, note, f"{counts['jobs']} job(s), {counts.get('failed', 0)} failed")


def health_signals(data: Dict[str, Any]) -> Dict[str, Any]:
    """Readings from what THIS endpoint really collected — nothing invented.

    A section this machine has no source for is left out of the mapping
    entirely, so src/health.py records it as `no_data`, counts it as zero and
    lists it in `missing`: the panel then says "no data source yet" instead of
    drawing a plausible zero.
    """
    signals: Dict[str, Any] = {}

    ollama = data.get("ollama")
    if isinstance(ollama, dict) and ("reachable" in ollama or ollama.get("base")):
        if ollama.get("reachable"):
            loaded = len(ollama.get("models") or [])
            signals["ollama"] = health.reading("ok", f"answering at {ollama.get('base') or 'its base URL'}",
                                               f"reachable · {loaded} model(s) loaded")
        else:
            signals["ollama"] = health.reading("bad", f"unreachable: {ollama.get('error') or 'no answer'}",
                                               "unreachable")

    gpus = data.get("gpu") or []
    errors = [str(e) for e in (data.get("errors") or [])]
    smi_missing = any("not found" in e for e in errors if e.startswith("nvidia-smi"))
    if gpus:
        signals["gpu"] = health.reading("ok", f"nvidia-smi answered for {len(gpus)} card(s)",
                                        f"{len(gpus)} card(s)")
    elif not smi_missing and any(e.startswith("nvidia-smi") for e in errors):
        signals["gpu"] = health.reading("bad", "; ".join(e for e in errors if e.startswith("nvidia-smi"))[:200],
                                        "nvidia-smi failed")
    # nvidia-smi absent → no signal at all (a box with no NVIDIA card has no
    # GPU data source; it is not a card in trouble).

    pool = data.get("gpu_pool") or {}
    spilling = bool(((data.get("gpu_mem") or {}).get("ollama") or {}).get("spilling"))
    if pool.get("mem_total"):
        free = float(pool.get("mem_free") or max(0.0, float(pool["mem_total"]) - float(pool.get("mem_used") or 0)))
        pct = 100.0 * free / float(pool["mem_total"])
        if spilling:
            signals["vram"] = health.reading("bad", "weights are paging into system memory over PCIe",
                                             f"{pct:.0f}% free · SPILLING")
        else:
            state = "ok" if pct >= 15 else ("warn" if pct >= 5 else "bad")
            signals["vram"] = health.reading(state, f"{free / 1024:.1f} GB free across {int(pool.get('count') or len(gpus))} card(s)",
                                             f"{pct:.0f}% free")

    ram = data.get("ram") or {}
    if ram.get("total"):
        used_pct = float(ram.get("percent") or 0)
        state = "ok" if used_pct < 85 else ("warn" if used_pct < 95 else "bad")
        signals["host"] = health.reading(state, f"{used_pct:.0f}% of system RAM in use", f"{used_pct:.0f}% used")

    disk = _disk_reading()
    if disk:
        signals["disk"] = disk

    if gpus:
        # Orphan runners are found THROUGH the cards; with no nvidia-smi there
        # is no source for them, and an empty list would read as "none".
        orphans = data.get("orphans") or []
        if not orphans:
            signals["runners"] = health.reading("ok", "no runner is holding VRAM without a server", "none")
        else:
            state = "warn" if len(orphans) < 3 else "bad"
            signals["runners"] = health.reading(state, f"{len(orphans)} runner(s) no Ollama server owns",
                                                f"{len(orphans)} orphaned")

    dispatch_reading = _dispatch_reading()
    if dispatch_reading:
        signals["dispatch"] = dispatch_reading
    return signals


def _collect_policy() -> Dict[str, Any]:
    now = time.time()
    if _policy_cache["data"] is not None and now - _policy_cache["ts"] < _POLICY_TTL:
        return _policy_cache["data"]
    data = nvidia_drs.status()
    _policy_cache["ts"] = now
    _policy_cache["data"] = data
    return data


async def _refresh_usage() -> None:
    """Recollect in the background, leaving the stale reading readable.

    Never raises: this runs detached, and a failed refresh must leave the
    last good numbers in place rather than take a task down with it.
    """
    if _refreshing.locked():
        return
    async with _refreshing:
        try:
            await _collect_usage_uncached()
        except Exception as exc:  # noqa: BLE001
            logger.debug("system usage refresh failed: %s", exc)


async def collect_usage() -> Dict[str, Any]:
    """The widget's snapshot, never at the cost of making anyone wait.

    Gathering this probes every llama.cpp engine (/health, /models, /props,
    /slots each) and an engine that is busy generating answers those slowly.
    Measured while a turn was running: 8.4 s, then 9.4, 10.5, 11.6, 12.9 --
    climbing, because the collection takes longer than the 1 s cache lives, so
    every poll missed and then queued on the lock behind the one before it.
    The browser polls this on a timer, so the queue only grew.

    A stale reading is served immediately and a refresh runs behind it. Only
    the very first caller of a cold cache waits, and nobody ever queues: the
    numbers are a gauge, and a gauge that is two seconds out of date is worth
    far more than one that blocks the interface for twelve.

    Past `_CACHE_MAX_STALE` the caller waits instead. Serving stale numbers is
    what keeps the widget responsive; serving them with no ceiling, when the
    refreshes behind them keep failing, would leave a gauge on screen that
    quietly stopped being about now -- which is worse than a slow one.
    """
    now = time.time()
    cached = _cache["data"]
    if cached is not None and now - _cache["ts"] < _CACHE_TTL:
        return cached
    if cached is not None and now - _cache["ts"] < _CACHE_MAX_STALE:
        if not _refreshing.locked():
            asyncio.create_task(_refresh_usage())
        return cached
    async with _cache_lock:
        now = time.time()
        if _cache["data"] is not None and now - _cache["ts"] < _CACHE_TTL:
            return _cache["data"]
        return await _collect_usage_uncached()


async def _collect_usage_uncached() -> Dict[str, Any]:
    """Build the snapshot and store it. The slow part; see collect_usage.

    The timestamp is taken when the collection FINISHES, not when it started:
    stamping it with a reading from before an eight-second probe would make
    the cache look fresh for a second it had already spent.
    """
    errors: List[str] = []
    async with httpx.AsyncClient() as client:
        ollama_task = _collect_ollama(client)
        gpu_task = asyncio.to_thread(_collect_gpu)
        host_task = asyncio.to_thread(_collect_host)
        process_task = asyncio.to_thread(_collect_process)
        shared_task = asyncio.to_thread(gpu_shared_memory.collect)
        policy_task = asyncio.to_thread(_collect_policy)
        external_task = _collect_external_runners()
        ollama, (gpus, gpu_err), host, process, gpu_mem, policy, external_runners = await asyncio.gather(
            ollama_task, gpu_task, host_task, process_task, shared_task, policy_task, external_task
        )
    # Placement needs both answers (the loaded models and the cards), so
    # it runs after the gather; it is its own 2 s cache and never raises.
    report: Dict[str, Any] = {}
    if ollama.get("models") and gpus:
        report = await asyncio.to_thread(gpu_placement.report, ollama.get("base", ""), ollama["models"], gpus)
    _merge_placement(ollama, gpus, report)
    # The WDDM shared-memory counter (gpu_shared_memory) cannot tell a real
    # spill apart from the CUDA driver's own staging/pinned-buffer overhead.
    # Ollama's own /api/ps numbers, gathered above, are authoritative for
    # whether the weights actually fit -- reconcile the "PCIe spill" flag
    # against them before it reaches the badge.
    gpu_mem = gpu_shared_memory.reconcile_with_ollama(gpu_mem, ollama.get("models"))
    # Runners no Ollama server owns any more (a restart leaves them
    # behind) — they hold VRAM every other gauge files under "other".
    orphans: List[Dict[str, Any]] = []
    if gpus:
        orphans = await asyncio.to_thread(gpu_placement.orphan_runners, gpus)
    if gpu_err:
        errors.append(gpu_err)
    if ollama.get("error"):
        errors.append(f"ollama: {ollama['error']}")
    if host.get("error"):
        errors.append(host["error"])
    # Every model in memory with who loaded it, how much it holds and on
    # which cards, plus the other processes holding GPU memory
    # (src/model_residency.py). Additive; the fields above keep their shape.
    resident = await asyncio.to_thread(model_residency.snapshot, ollama, external_runners, gpus)
    now = time.time()
    data = {
        "ts": now,
        "resident": resident,
        "ollama": ollama,
        # Residency is not Ollama-only (src/runner_providers.py): a
        # self-hosted OpenAI-compatible runner (llama.cpp's llama-server)
        # holding a model shows up here even though `ollama.models` never
        # sees it. Additive field — `ollama` keeps its own shape.
        "external_runners": external_runners,
        "gpu": gpus,
        "gpu_pool": gpu_pool(gpus),
        "orphans": orphans,
        "gpu_mem": gpu_mem,
        "sysmem_fallback": policy,
        "cpu": host.get("cpu", {}),
        "ram": host.get("ram", {}),
        "process": process,
        "errors": errors,
    }
    # The honest health block (src/health.py): every signal above that this
    # box really has a source for, and a named zero for every one it does
    # not. Additive — with `agent_health_score` off the document is exactly
    # the one this endpoint has always answered.
    try:
        if health.enabled():
            data["health"] = health.score(health_signals(data))
    except Exception as e:  # noqa: BLE001 - a gauge never breaks the gauges
        logger.debug("health block unavailable: %s", e)
    _cache["ts"] = now
    _cache["data"] = data
    return data


async def _collect_external_runners() -> List[Dict[str, Any]]:
    """The self-hosted OpenAI-compatible runners (llama.cpp's llama-server)
    registered as model endpoints, with a model actually resident — the
    occupancy `_collect_ollama` above never sees since it only asks Ollama's
    own `/api/ps`. Best-effort: an endpoint that does not answer `/health` is
    just left out, same as an unreachable Ollama leaves `ollama.models` empty."""
    try:
        import asyncio as _asyncio
        return await _asyncio.to_thread(runner_providers.external_runner_snapshot)
    except Exception as e:  # noqa: BLE001
        logger.debug("system usage: external runner snapshot failed: %s", e)
        return []


async def _model_show(client: httpx.AsyncClient, model: str) -> Dict[str, Any]:
    r = await client.post(f"{_ollama_base()}/api/show", json={"model": model}, timeout=8)
    if r.status_code != 200:
        raise HTTPException(r.status_code, f"ollama /api/show: HTTP {r.status_code}")
    return r.json()


async def _file_size(client: httpx.AsyncClient, model: str) -> int:
    """Size of the model on disk — the weights, without the KV cache.

    Exact tag match only. Matching on the base name would happily hand back
    `qwen3.8:27b-q8_0`'s 28 GB when asked about `qwen3.8:27b-q4_K_M`, and the
    whole fit calculation is built on this number.
    """
    try:
        r = await client.get(f"{_ollama_base()}/api/tags", timeout=6)
        if r.status_code != 200:
            return 0
        short = model.split("/")[-1]
        wanted = {model, short}
        if ":" not in short:
            wanted.add(f"{short}:latest")
        for m in r.json().get("models") or []:
            if (m.get("name") or "") in wanted:
                return int(m.get("size") or 0)
    except (httpx.HTTPError, ValueError):
        pass
    return 0


async def collect_fit(model: str, target_ctx: Optional[int] = None) -> Dict[str, Any]:
    """Everything `vram_fit.plan` needs, gathered from the live system.

    Against the POOL: Ollama splits a model across the cards when it fits no
    single one, so the budget is every card's memory, less a CUDA context
    per card."""
    usage = await collect_usage()
    pool = usage.get("gpu_pool") or gpu_pool(usage.get("gpu") or [])
    if not pool or not pool.get("mem_total"):
        raise HTTPException(503, "no NVIDIA GPU visible to nvidia-smi")
    count = int(pool.get("count") or 1)
    async with httpx.AsyncClient() as client:
        show = await _model_show(client, model)
        file_size = await _file_size(client, model)
    info = show.get("model_info") or {}
    arch = str(info.get("general.architecture") or "")
    n_layers = int(info.get(f"{arch}.block_count") or 0)
    max_ctx = int(info.get(f"{arch}.context_length") or 0) or None

    loaded = None
    for m in (usage.get("ollama") or {}).get("models") or []:
        if m.get("name") in (model, model.split("/")[-1]):
            loaded = m
            break

    kv_per_token = None
    kv_source = "unknown"
    kv_note = ""
    if loaded and loaded.get("context_length"):
        kv_per_token = vram_fit.kv_bytes_per_token_measured(
            int(loaded.get("size") or 0), file_size, int(loaded["context_length"])
        )
        if kv_per_token:
            kv_source = "measured"
            kv_note = "measured from the loaded model (ollama ps minus the file on disk)"
    if kv_per_token is None:
        kv_per_token, kv_note = vram_fit.kv_bytes_per_token_estimated(info)
        kv_source = "estimated" if kv_per_token else "unknown"
    kv_reliable = kv_source == "measured" or (
        kv_source == "estimated" and "upper bound" not in kv_note
    )

    total_bytes = int((pool.get("mem_total") or 0) * 1024 * 1024)
    used_bytes = int((pool.get("mem_used") or 0) * 1024 * 1024)
    # What Ollama itself holds does not count as "someone else's". Take that
    # from `ollama ps` rather than the WDDM counter: the counter reports a
    # commitment that can outlive what is actually resident on the card.
    ours = sum(int(m.get("size_vram") or 0) for m in (usage.get("ollama") or {}).get("models") or [])
    others = max(0, used_bytes - ours)

    result = vram_fit.plan(
        vram_total_bytes=total_bytes,
        vram_used_by_others_bytes=others,
        file_size_bytes=file_size,
        n_layers=n_layers,
        kv_bytes_per_token=kv_per_token,
        kv_source=kv_source,
        kv_reliable=kv_reliable,
        current_ctx=int(loaded.get("context_length")) if loaded and loaded.get("context_length") else None,
        target_ctx=target_ctx,
        max_ctx=max_ctx,
        reserve_bytes=vram_fit.DEFAULT_RESERVE_BYTES * count,
    )
    result["model"] = model
    result["kv_note"] = kv_note
    result["loaded"] = bool(loaded)
    result["gpu_name"] = pool.get("name") or gpu_shared_memory.pool_name(pool.get("names") or [])
    result["gpu_count"] = count
    # Reclaim only this model for the preview, leaving other models resident.
    result["preview_budget_bytes"] = max(0, total_bytes - max(0, used_bytes - int((loaded or {}).get("size_vram") or 0)) - vram_fit.DEFAULT_RESERVE_BYTES * count)
    result["runtime_context"] = (loaded or {}).get("context_length")
    result["runtime_ram_bytes"] = max(0, int((loaded or {}).get("size") or 0) - int((loaded or {}).get("size_vram") or 0)) if loaded else None
    telemetry = ((usage.get("gpu_mem") or {}).get("ollama") or {})
    result["runtime_spilling"] = telemetry.get("spilling")
    return result


def setup_system_usage_routes() -> APIRouter:
    router = APIRouter(prefix="/api/system", tags=["system"])

    @router.get("/usage")
    async def usage(request: Request):
        async def payload():
            require_user(request)
            try:
                return await collect_usage()
            except Exception as e:
                logger.warning("usage collection failed: %s", e)
                raise HTTPException(500, "usage collection failed")
        # Robot mode (?robot=1 / ?format=toon): the same numbers as flat rows
        # in the standard envelope, for a coordinator deciding whether this
        # machine has room.
        async def compact():
            return lean.system_usage(await payload())
        if robot.wants(request):
            return await robot.reply(request, compact)
        return await payload()

    @router.post("/gpu/orphans/release")
    async def release_orphan_runner(request: Request):
        """Kill ONE orphaned model runner (`{"pid": N}`) — a llama-server the
        Ollama server no longer owns, still holding VRAM. The pid is re-checked
        against the live orphan list at call time: never an arbitrary process,
        never a runner Ollama still owns. Admin only; off-limits to app_api."""
        require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            pid = int((body or {}).get("pid"))
        except (TypeError, ValueError):
            raise HTTPException(422, "pid is required")
        result = await asyncio.to_thread(gpu_placement.release_orphan, pid)
        if not result.get("ok"):
            raise HTTPException(409, result.get("reason") or "could not release the runner")
        _cache["ts"] = 0.0
        _cache["data"] = None
        return result

    @router.get("/gpu/policy")
    async def gpu_policy(request: Request):
        """CUDA sysmem fallback: what the driver exposes, and how to change it."""
        require_user(request)
        return await asyncio.to_thread(nvidia_drs.status)

    @router.post("/gpu/policy/open")
    async def gpu_policy_open(request: Request):
        """Open the NVIDIA Control Panel on the machine running Faustus."""
        require_user(request)
        return await asyncio.to_thread(nvidia_drs.open_control_panel)

    @router.get("/vram-fit")
    async def vram_fit_route(request: Request, model: str, target_ctx: int = 0):
        """How to make `model` fit on the card instead of spilling."""
        require_user(request)
        if not model.strip():
            raise HTTPException(422, "model is required")
        try:
            return await collect_fit(model.strip(), target_ctx or None)
        except HTTPException:
            raise
        except httpx.HTTPError as e:
            raise HTTPException(502, f"ollama unreachable: {e}")
        except Exception as e:
            logger.warning("vram fit failed: %s", e)
            raise HTTPException(500, "vram fit failed")

    @router.get("/ollama/model/{model_name:path}")
    async def ollama_model_info(request: Request, model_name: str):
        """Model card from Ollama (`/api/show`): parameters, context window,
        capabilities (tools / thinking) — feeds the model-controls popover."""
        require_user(request)
        base = _ollama_base()
        try:
            async with httpx.AsyncClient() as client:
                r = await client.post(f"{base}/api/show", json={"model": model_name}, timeout=6)
            if r.status_code != 200:
                raise HTTPException(r.status_code, f"ollama /api/show: HTTP {r.status_code}")
            data = r.json()
        except httpx.HTTPError as e:
            raise HTTPException(502, f"ollama unreachable: {e}")
        info = data.get("model_info") or {}
        ctx = None
        for k, v in info.items():
            if k.endswith(".context_length"):
                ctx = v
                break
        params_raw = data.get("parameters") or ""
        params: Dict[str, str] = {}
        for line in params_raw.splitlines():
            bits = line.split(None, 1)
            if len(bits) == 2:
                params.setdefault(bits[0], bits[1].strip().strip('"'))
        details = data.get("details") or {}
        return {
            "name": model_name,
            "capabilities": data.get("capabilities") or [],
            "context_length": ctx,
            "parameters": params,
            "parameter_size": details.get("parameter_size"),
            "quantization": details.get("quantization_level"),
            "family": details.get("family"),
        }

    return router
