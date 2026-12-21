"""
workers_server.py — "Faustus workers" MCP server for an OUTSIDE coordinator.

Add it to Claude Desktop / Cowork / Claude Code and the expensive model can
hand mechanical work to Faustus's local workers (Ollama on this machine) and
read back a compact result — it never sees a tool transcript, so its own
tokens go to planning and review:

    {
      "mcpServers": {
        "faustus-workers": {
          "command": "E:/Development/IA/Faustus/venv/Scripts/python.exe",
          "args": ["E:/Development/IA/Faustus/mcp_servers/workers_server.py"],
          "env": {"FAUSTUS_URL": "http://127.0.0.1:7000",
                  "FAUSTUS_API_TOKEN": "ody_...",      # Settings → API tokens → profile "fable_workers"
                  "FAUSTUS_MCP_FORMAT": "toon"}        # toon (default) | text
        }
      }
    }

Tools: workers_guide (read first), dispatch_workers (start a job),
session_usage / turn_review / model_hedge (hedged first token settings and races) / probe_backoff (model
servers whose probes are paused after refused connections) / answer_versions / session_events (what a chat or a worker's chat used and what
its last turns did, with findings), run_report (effects that left the machine and whether they landed, a turn
replayed call by call, where a turn's time and tokens went, orphaned workers),
workers_wait (block until done, then the compact result), workers_wait_for
(block until ONE condition holds — a phase, a worker state, an event, a file
change — and return the moment it does), workers_status,
workers_events, workers_cancel, workers_list, workers_caches / workers_cache_clear (each
isolated worker's own pip/npm/uv/... caches, listed and emptied), slot_cache (the saved llama-server slots of pinned documents), workers_lint (what a task spec is missing, checked before it is sent), budget_period (spend against the period targets, GPU seconds, the failure breaker, provider cooldowns), stalled_requests (work stopped for failing the same way, checked or let through), models_fit (which local models
exist, how big each one is and whether it fits the card — read before naming a
`model`), objectives_list/objectives_apply,
guard_explain, memory_pack (what this machine has already learned), and
contracts_backends / contracts_validate_skill / contracts_plan_run (which
execution backends exist and whether each is actually up, whether a manifest
would be accepted, and where a run would land and under what isolation — all
three pure: nothing is installed and nothing runs), and
workflow_validate / workflow_start / workflow_advance / workflow_status /
workflow_resume (durable processes: `workflow_advance` is safe to call twice
because a node already claimed is read from its row rather than done again,
which is the point of the whole thing — an email does not go out a second
time after a restart).
It talks HTTP to the running
Faustus (routes/dispatch_routes.py) — nothing runs in this process, so a crash
here cannot take a worker with it. A dispatch carries an Idempotency-Key, so
the one retry after a connection error can never start a second job.

**Output format.** The tools whose answer is ROWS — `objectives_list`,
`guard_explain`, `workers_status` — ask the endpoint for `?format=toon` and
hand the coordinator that text as it comes: the standard envelope
(src/robot_envelope.py) carrying the lean projection of the payload
(src/robot_projection.py) in TOON, where a uniform array is one header line
plus one line per row instead of every key repeated per row. Measured end to
end against the plain JSON body of the same read: 0.39 for `workers_status`
and 0.41 for `objectives_list` (tests/test_robot_projection.py). The
projection is lossy by design — it drops what a coordinator does not act on,
such as the task instructions it sent itself — never summarised prose.
`guard_explain` has no projection: one classification of one command is
already scalars, so it travels as it stands.
``FAUSTUS_MCP_FORMAT=text`` goes back to the human wording below, which is
also the automatic fallback whenever an older Faustus (or a hiccup) does not
answer the robot-mode call. The tools whose answer is NOT rows keep their
human rendering in both modes: `memory_pack` returns a prose block of learned
rules (TOON would escape its newlines into one line), and `workers_events`
renders a deliberate tail — the last 80 of up to 400 events, clipped — which
passing the raw answer through would undo. Tool names and arguments never
change with the format.
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# stdout belongs to the JSON-RPC stream: one print() from the app code this
# server imports would corrupt it and kill the session. The guard
# (src/stdio_guard.py) sends stdout writes to stderr while the session runs.
try:
    from src.stdio_guard import guard as stdout_guard
except Exception:  # pragma: no cover - the server must start regardless
    from contextlib import nullcontext as stdout_guard

server = Server("faustus-workers")

BASE = (os.environ.get("FAUSTUS_URL") or "http://127.0.0.1:7000").rstrip("/")
TOKEN = (os.environ.get("FAUSTUS_API_TOKEN") or "").strip()
_TIMEOUT = 30.0
_MAX_WAIT = 600.0
DEFAULT_FORMAT = "toon"


def mcp_format() -> str:
    """"toon" (default — the compact envelope the endpoints render) or "text"
    (the human wording below). Read per call so the operator can flip it
    without rebuilding anything."""
    value = (os.environ.get("FAUSTUS_MCP_FORMAT") or DEFAULT_FORMAT).strip().lower()
    return "text" if value == "text" else "toon"


def _text_request(method: str, path: str, timeout: float = _TIMEOUT) -> str:
    """The endpoint's own body, decoded and unparsed — for the robot-mode reads
    whose TOON text is handed to the coordinator as it comes."""
    return _request(method, path, None, timeout, as_text=True)


def _toon(path: str, timeout: float = _TIMEOUT) -> Optional[str]:
    """The robot-mode answer of `path` as TOON text, or None when this Faustus
    does not do robot mode (or anything else went wrong) — the caller then
    renders the human form instead."""
    if mcp_format() != "toon":
        return None
    joiner = "&" if "?" in path else "?"
    try:
        text = _text_request("GET", f"{path}{joiner}format=toon", timeout)
    except Exception:  # noqa: BLE001 - the human rendering is the fallback
        return None
    text = (text or "").strip()
    # An older Faustus ignores the parameter and answers JSON: only a body that
    # actually starts with the envelope's first line is TOON.
    return text if text.startswith("ok: ") else None


class FaustusHTTPError(RuntimeError):
    """Faustus answered with an HTTP error; `code` and `body` (the parsed JSON
    answer, or {}) let a tool say what happened in its own words, e.g. a job
    refused with 429 `budget_paused` or 422 `needs_detail`."""

    def __init__(self, message: str, code: int = 0, body: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.body = body or {}


def _request(method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = _TIMEOUT,
             retries: int = 1, as_text: bool = False):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    idem = uuid.uuid4().hex if method == "POST" and path == "/api/dispatch" else None
    attempt = 0
    while True:
        req = urllib.request.Request(BASE + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "text/plain, application/json" if as_text else "application/json")
        if TOKEN:
            req.add_header("Authorization", f"Bearer {TOKEN}")
        if idem:
            req.add_header("Idempotency-Key", idem)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — the operator's own server
                raw = resp.read().decode("utf-8") or "{}"
            break
        except urllib.error.HTTPError as e:
            detail = ""
            full = ""
            try:
                full = e.read().decode("utf-8")[:20000]
                detail = full[:600]
            except Exception:
                pass
            hint = ""
            if e.code == 401:
                hint = (" — no FAUSTUS_API_TOKEN in this server's env" if not TOKEN
                        else " — the FAUSTUS_API_TOKEN is not accepted (revoked? another Faustus?)")
            elif e.code == 403:
                hint = " — the token needs the agents:dispatch scope (profile 'fable_workers') and an admin owner"
            parsed: Dict[str, Any] = {}
            try:
                value = json.loads(full) if full else {}
                parsed = value if isinstance(value, dict) else {}
            except (ValueError, TypeError):
                parsed = {}
            raise FaustusHTTPError(f"Faustus answered HTTP {e.code} for {method} {path}: {detail}{hint}",
                                   e.code, parsed)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            # one retry: a dispatch carries its Idempotency-Key, so a POST
            # that did go through returns the same job instead of a second one
            if attempt < retries and (method != "POST" or idem):
                attempt += 1
                continue
            reason = getattr(e, "reason", e)
            raise RuntimeError(f"Faustus is not reachable at {BASE}: {reason}")
    if as_text:
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f"Faustus returned non-JSON for {method} {path}")


#: What each proof verdict means to a coordinator deciding what to do next.
#: `unproved` is the one that must never be read as a failure: the work may
#: have happened and nothing here can show it.
_PROOF_ADVICE = {
    "proved": "the verification passed and every claimed file really changed",
    "partial": "something is unaccounted for — read the uncertainty below before reporting this as done",
    "unproved": "nothing ran that could show the work — NOT a failure and not a success; give it something to verify with",
    "contradicted": "the disk or the tests say otherwise — do not report this as done",
}


def render_proof(proof: Any) -> List[str]:
    """The proof packet (src/prove.py) as lines for a render: the verdict, the
    confidence and the heaviest named reason the confidence is not 1.

    A coordinator that only reads the rendered result used to see the proof
    solely if it happened to parse it out of the verdict string. The verdict
    word and the number are the answer to "may I report this as done?", so
    they are their own line here.
    """
    if not isinstance(proof, dict) or not proof.get("verdict"):
        return []
    verdict = str(proof.get("verdict"))
    line = f"proof: {verdict} (confidence {proof.get('confidence')})"
    advice = _PROOF_ADVICE.get(verdict)
    if advice:
        line += f" — {advice}"
    lines = [line]
    rows = proof.get("uncertainty")
    rows = rows if isinstance(rows, list) else []
    top = rows[0] if rows and isinstance(rows[0], dict) else None
    if top:
        lines.append(f"  why not certain: {top.get('kind')} — {str(top.get('detail') or '')[:300]}"
                     + (f" (+{len(rows) - 1} more)" if len(rows) > 1 else ""))
    return lines


def render(job: Dict[str, Any]) -> str:
    """The compact result as text the coordinator can read in one glance."""
    res = job.get("result") or {}
    status = str(job.get("status") or "")
    lines = [f"job {job.get('id')} · {status} · {job.get('title') or ''}".rstrip(" ·")]
    if job.get("verdict"):
        lines.append(f"verdict: {job['verdict']}")
    if job.get("error"):
        lines.append(f"error: {job['error']}")
    if job.get("workspace"):
        lines.append(f"workspace: {job['workspace']} · model: {job.get('model') or '?'} · {job.get('duration_s')} s")
    if job.get("chat_url"):
        lines.append(f"board: {BASE}{job['chat_url']}")
    lines.extend(render_spec_lint(job.get("spec_lint")))
    if status in ("interrupted", "cancelled", "cancelling"):
        lines.append("this job did not finish — read the changes below, then re-dispatch the remaining work as a narrower task")
    if job.get("phase") and status in _LIVE_STATUSES:
        lines.append(f"phase: {job['phase']}")
    prog = job.get("progress") or {}
    if prog and status in _LIVE_STATUSES:
        for name, p in prog.items():
            bits = [f"{name}: {p.get('last_event')}"]
            if p.get("round") is not None:
                bits.append(f"round {p['round']}")
            if p.get("last_tool") or p.get("tool"):
                bits.append(f"tool {p.get('last_tool') or p.get('tool')}")
            if p.get("elapsed_s") is not None:
                bits.append(f"{p['elapsed_s']} s")
            if p.get("stalled"):
                bits.append(f"STALLED ({p.get('stall_reason') or '?'})")
            if p.get("state"):
                # What the worker's OWN output says. It was reported, not
                # killed — the coordinator fixes the cause, it does not
                # re-dispatch the same task.
                bits.append(f"{str(p['state']).upper()}"
                            + (f" ({p['why']})" if p.get("why") else "") + " — reported, not killed")
            lines.append("  " + " · ".join(str(b) for b in bits))
    if status in _LIVE_STATUSES and job.get("wait_again"):
        lines.append(f"still running — call workers_wait again (up to {job.get('ceiling_s') or '?'} s more); do not re-dispatch")
    ch = res.get("changes")
    if isinstance(ch, dict):
        parts = [f"{k} " + ", ".join(ch.get(k) or []) for k in ("added", "modified", "deleted") if ch.get(k)]
        lines.append(f"changed on disk ({ch.get('source')}): " + ("; ".join(parts) if parts else "nothing")
                     + (" (list truncated)" if ch.get("truncated") else ""))
        git = ch.get("git") or {}
        if git.get("shortstat"):
            lines.append(f"  git now: {git['shortstat']}")
    if res.get("claimed_only"):
        lines.append("claimed but NOT changed: " + ", ".join(res["claimed_only"]))
    v = res.get("verification")
    if isinstance(v, dict):
        if v.get("ran"):
            state = "passed" if v.get("ok") else ("inconclusive" if v.get("inconclusive") else "FAILED")
            extra = f"{v.get('command')}" + (f", {v['attempts']} attempts" if v.get("attempts") else "")
            lines.append(f"verification: {state} — {v.get('summary')} ({extra})")
            for f in (v.get("failures") or [])[:8]:
                pre = " (pre-existing)" if f in (v.get("pre_existing") or []) else ""
                lines.append(f"  - {f}{pre}")
            if not v.get("ok") and v.get("output_tail"):
                lines.append("  output tail: " + str(v["output_tail"])[-600:].replace("\n", "\n    "))
        else:
            lines.append(f"verification: not run — {v.get('summary')}")
    lines.extend(render_proof(res.get("proof")))
    for w in res.get("workers") or []:
        head = (f"[{w.get('name')}] {w.get('status')}" + (f" ({w.get('stop_reason')})" if w.get("stop_reason") and w.get("stop_reason") != "complete" else "")
                + f" · {w.get('rounds')} rounds · {w.get('tool_calls')} tools ({w.get('failed_calls')} failed)"
                + f" · {w.get('input_tokens')}/{w.get('output_tokens')} tok")
        lines.append(head)
        if w.get("error"):
            lines.append(f"  error: {w['error']}")
        if w.get("files_changed"):
            lines.append("  claims: " + ", ".join(w["files_changed"][:20]))
        sc = w.get("static_checks")
        if isinstance(sc, dict) and sc.get("failed"):
            lines.append(f"  static checks: {json.dumps(sc['failed'])[:300]}")
        elif sc and not isinstance(sc, dict):
            lines.append(f"  static checks: {json.dumps(sc)[:300]}")
        if w.get("summary"):
            lines.append("  says: " + w["summary"])
    if res.get("lock_conflicts"):
        lines.append("lock conflicts: " + "; ".join(res["lock_conflicts"]))
    if res.get("dropped_tasks"):
        lines.append(f"NOTE: {res['dropped_tasks']} task(s) were not run (max 4 per job) — dispatch them again.")
    t = res.get("totals") or {}
    if t:
        lines.append(f"totals: {t.get('tool_calls')} tool calls, {t.get('rounds')} rounds, "
                     f"{t.get('input_tokens')}/{t.get('output_tokens')} local tokens, {t.get('errors')} errors")
    return "\n".join(lines)


_LIVE_STATUSES = ("queued", "running", "verifying", "cancelling")

#: States a worker is REPORTED in, never killed for (src/output_rules.py).
_BLOCKED_STATES = ("rate_limited", "waiting_for_input", "stuck")


def render_states(states: Any) -> List[str]:
    """What each worker's own output says about it, as lines for a render.

    A worker in a blocked state was left running on purpose: the fix is to
    remove the cause (the quota, the prompt, the disk), never to kill it.
    """
    lines: List[str] = []
    if not isinstance(states, dict):
        return lines
    for worker, st in states.items():
        if not isinstance(st, dict) or not st.get("state"):
            continue
        state = str(st.get("state"))
        bits = [f"state: {worker} is {state}"]
        if st.get("matched"):
            bits.append(f"matched {st['matched']!r}")
        if st.get("why"):
            bits.append(str(st["why"])[:200])
        if state in _BLOCKED_STATES:
            bits.append("reported, NOT killed — fix the cause, do not re-dispatch")
        lines.append("  " + " · ".join(bits))
    return lines


def render_wait_for(answer: Dict[str, Any]) -> str:
    """A conditional wait's answer: whether it held, and the job as it stands."""
    if not isinstance(answer, dict):
        return str(answer)
    if "met" not in answer:                    # an older Faustus: the plain job
        return render(answer)
    met = bool(answer.get("met"))
    head = (f"condition {answer.get('condition')!r}: {'MET' if met else 'not met'} "
            f"after {answer.get('waited_s')} s")
    if not met:
        head += " — a timeout is not an error: wait again, or read the status below"
    state = answer.get("state")
    return head + ("\n" + render(state) if isinstance(state, dict) else "")


def _resolve_project(ident: str) -> Dict[str, Any]:
    """Resolve a project by id, sidebar folder or name (case-insensitive)."""
    ident = (ident or "").strip()
    if not ident:
        raise RuntimeError("give the project id, its sidebar folder, or its name")
    rows = _request("GET", "/api/projects")
    if not isinstance(rows, list):
        rows = rows.get("projects") or []
    key = ident.casefold()
    for row in rows:
        if str(row.get("id") or "") == ident:
            return row
    for row in rows:
        if str(row.get("folder") or "").strip().casefold() == key \
                or str(row.get("name") or "").strip().casefold() == key:
            return row
    known = ", ".join(f"{r.get('name')} ({r.get('id')})" for r in rows) or "none"
    raise RuntimeError(f"no project matches '{ident}' — known projects: {known}")


def render_objectives(project: Dict[str, Any], data: Dict[str, Any]) -> str:
    """The objectives dashboard as text the coordinator can read in one glance."""
    objs = data.get("objectives") or []
    scores = data.get("scores") or {}
    lines = [f"project {project.get('name')} ({project.get('id')}) · {len(objs)} objective(s)"]
    for o in objs:
        oid = o.get("id")
        line = f"{oid} [{o.get('status')}] (P{o.get('priority')}) {o.get('title')}"
        deps = [d for d in o.get("deps") or []]
        if deps:
            line += " · deps: " + ", ".join(deps)
        s = scores.get(oid) or {}
        if s.get("score") is not None:
            line += f" · impact {s['score']}"
        if s.get("hint"):
            line += f" · HINT: {s['hint']}"
        lines.append(line)
    if not objs:
        lines.append("no objectives yet — objectives_apply with ADD deltas creates them")
    return "\n".join(lines)


def render_pack(data: Dict[str, Any]) -> str:
    """The learned-memory block exactly as a local worker would receive it."""
    block = str(data.get("pack") or "").strip()
    if not data.get("enabled", True):
        head = "learned memory: injection is OFF (Settings -> Agent -> Learned rules)"
    elif not block:
        return ("nothing learned yet for this scope — Faustus fills this store from turn "
                "outcomes, and the owner can add rules in the Brain page")
    else:
        head = f"learned memory · {data.get('chars')} of {data.get('budget')} chars"
    if data.get("fact_groups"):
        count = len(data["fact_groups"])
        head += f" · {count} memory group" + ("s" if count != 1 else "")
    if data.get("folded_count"):
        count = data["folded_count"]
        head += f" · {count} repeated fact" + ("s" if count != 1 else "") + " combined"
    if data.get("degraded"):
        head += " · semantic lane unavailable (lexical retrieval only)"
    return head + ("\n" + block if block else "")


def render_apply(result: Dict[str, Any]) -> str:
    lines = []
    applied = result.get("applied") or []
    conflicts = result.get("conflicts") or []
    lines.append(f"{len(applied)} delta(s) applied · {len(conflicts)} conflict(s)")
    for a in applied:
        lines.append(f"  {a.get('op')} {a.get('id')} · {json.dumps(a.get('fields') or {}, ensure_ascii=False)[:200]}")
    for c in conflicts:
        lines.append(f"  CONFLICT {c.get('op') or '?'} {c.get('id') or ''}: {c.get('reason')}")
    for o in (result.get("state") or {}).get("objectives") or []:
        if o.get("status") != "dropped":
            lines.append(f"{o.get('id')} [{o.get('status')}] (P{o.get('priority')}) {o.get('title')}")
    return "\n".join(lines)


def _gb(value: Any) -> str:
    try:
        n = float(value or 0)
    except (TypeError, ValueError):
        return "?"
    return f"{n / (1024 ** 3):.1f} GB" if n > 0 else "?"


def render_answer_versions(alts: Dict[str, Any], chars: int = 400) -> str:
    """Earlier answers by question position (GET /api/session/{id}/alternatives)."""
    if not alts:
        return "No earlier answers: nothing in this chat was regenerated or edited (or the versions expired)."
    lines: List[str] = []
    for key in sorted(alts, key=lambda k: int(k) if str(k).isdigit() else 0):
        items = [a for a in (alts.get(key) or []) if isinstance(a, dict)]
        if not items:
            continue
        lines.append(f"### Question at message {key}: {len(items)} earlier answer(s)")
        for i, a in enumerate(items, 1):
            when = ""
            try:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(a.get("created_at") or 0)))
            except (TypeError, ValueError, OverflowError):
                pass
            head = f"{i}. version `{a.get('id')}` · {a.get('reason') or 'edit'}" + (f" · {when}" if when else "") \
                + (f" · {a['model']}" if a.get("model") else "")
            if not a.get("same_question") and a.get("question"):
                head += f" · asked as: {str(a['question'])[:160]}"
            text = " ".join(str(a.get("answer") or "").split())
            lines += [head, f"   {text[:chars]}{'…' if len(text) > chars else ''}"]
    return "\n".join(lines)


def filter_session_events(raw: str, types: Any = None, last: Any = 200) -> str:
    """Keep the session line, the wanted event types and the newest `last`."""
    try:
        keep_n = max(1, min(int(last or 200), 2000))
    except (TypeError, ValueError):
        keep_n = 200
    wanted = {str(t) for t in types} if isinstance(types, list) and types else None
    head: List[str] = []
    rows: List[str] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            kind = json.loads(line).get("type")
        except (ValueError, AttributeError):
            continue
        if kind == "session":
            head.append(line)
        elif wanted is None or kind in wanted:
            rows.append(line)
    return "\n".join(head + rows[-keep_n:]) or "No events."


def render_session_usage(data: Dict[str, Any]) -> str:
    """One chat's usage (GET /api/session/{id}/usage) as a few lines."""
    tot = (data or {}).get("total") or {}
    if not tot.get("turns"):
        return "No turn with saved metrics in that chat."

    def line(label: str, b: Dict[str, Any]) -> str:
        parts = [f"{b.get('turns', 0)} turns"]
        for key, name in (("steps", "steps"), ("tool_calls", "tool calls"), ("input_tokens", "in"),
                          ("output_tokens", "out")):
            if b.get(key) is not None:
                parts.append(f"{b[key]} {name}")
        if b.get("cache_hit_percent") is not None:
            parts.append(f"{b['cache_hit_percent']} % prompt from cache")
        if b.get("time_s"):
            parts.append(f"{b['time_s']} s")
        if b.get("cost_usd"):
            parts.append(f"${b['cost_usd']}")
        return f"{label}: " + ", ".join(parts)

    out = [line("total", tot)]
    for model, b in ((data or {}).get("by_model") or {}).items():
        out.append(line(f"  {model}", b))
    ctx = (data or {}).get("context") or {}
    if ctx.get("context_length"):
        out.append(f"context (last turn): {ctx.get('request_context_tokens')} / {ctx.get('context_length')}")
    return "\n".join(out)


def render_slot_cache(data: Dict[str, Any]) -> str:
    """Saved llama-server slots of pinned documents (GET /api/engines/slot-cache)."""
    d = data or {}
    mb = (d.get("total_bytes") or 0) / (1024 * 1024)
    head = (f"slot cache {'on' if d.get('enabled') else 'OFF'} — {len(d.get('entries') or [])} saved "
            f"({mb:.1f} MB of {d.get('max_mb')} MB), prefix up to {d.get('max_tokens')} tokens, "
            f"folder {d.get('dir')}")
    out = [head]
    stats = d.get("stats") or {}
    out.append("turns: " + ", ".join(f"{stats.get(k, 0)} {k}" for k in ("restored", "saved", "warm", "miss", "off"))
               + f"; about {round((stats.get('prefill_saved_ms') or 0) / 1000, 1)} s of prefill saved")
    if d.get("unsupported_servers"):
        out.append("servers started without --slot-save-path: " + ", ".join(d["unsupported_servers"]))
    for row in (d.get("entries") or [])[:20]:
        size = (row.get("bytes") or 0) / (1024 * 1024)
        out.append(f"  {row.get('key')}  {size:.1f} MB  {row.get('tokens') or '?'} tokens  "
                   f"{row.get('sessions')} chat(s)  {row.get('model') or ''}")
    return "\n".join(out)


def render_memory_jobs(data: Dict[str, Any]) -> str:
    """Memory upkeep jobs (GET /api/memory-engine/jobs) as a few lines."""
    rows = (data or {}).get("jobs") or []
    if not rows:
        return "No memory upkeep job has run yet."
    out = []
    for row in rows:
        state = "idle"
        if row.get("held_by"):
            state = f"held by {row['held_by']}" + (" (lease expired)" if row.get("lease_expired") else "")
        elif row.get("backing_off"):
            state = f"backing off after {row.get('failures')} failure(s)"
        mark = row.get("watermark")
        last = f"last finished at {mark['completed_at']:.0f}" if mark else "never finished"
        out.append(f"{row.get('scope')}: {state}; fence {row.get('last_fence')}; {last}")
    return "\n".join(out)


def render_run_spend(data: Dict[str, Any]) -> str:
    """One run's spend per purpose (GET /api/runs/{id}/spend)."""
    rows = (data or {}).get("purposes") or []
    if not rows:
        return "No model spend recorded for that run."
    cost = data.get("consumed_cost")
    head = (f"total: {data.get('consumed_tokens', 0)} tokens, cost "
            f"{'unknown' if cost == 'unknown' else f'${cost}'}")
    if data.get("unknown_usage_calls"):
        head += f", {data['unknown_usage_calls']} call(s) never reported usage"
    out = [head]
    for row in rows:
        c = row.get("cost")
        cost_text = "unknown" if c == "unknown" else f"${c:.4f}"
        out.append(f"  {row.get('purpose')}: {row.get('consumed_tokens', 0)} tokens, "
                   f"{row.get('calls', 0)} call(s), {row.get('attempts', 0)} attempt(s), cost {cost_text}")
    return "\n".join(out)


def render_models_fit(data: Dict[str, Any]) -> str:
    """What this machine can actually run, and at what speed.

    The size is the point, not the verdict: "no room" with no number is
    something a coordinator cannot reason about, and a model whose weights do
    not fit still answers — with layers on the CPU or weights paging over
    PCIe, at a fraction of the speed (measured: 4 tok/s on a 27B-q8_0 in
    12 GB). That is a slow job, not a failed one, and nothing in the result
    ever says why. Two tags with one digest are named out loud too, because
    switching between them looks like a change and is a no-op.

    No card, no verdict — the sizes are still facts and still travel.
    """
    vram = data.get("vram") or {}
    models = data.get("models") or {}
    lines: List[str] = []
    if vram.get("supported"):
        count = int(vram.get("count") or 1)
        where = f"across {count} GPUs" if count > 1 else "on the card"
        lines.append(f"{vram.get('name') or 'GPU'} — {_gb(vram.get('budget_bytes'))} usable {where} "
                     f"of {_gb(vram.get('total_bytes'))}")
    else:
        lines.append("no VRAM reading on this machine "
                     f"({vram.get('reason') or 'no nvidia-smi'}): sizes below, no verdict")
    lines.append("sizes are the weights on disk; the KV cache grows on top with the context window")
    twins: Dict[str, List[str]] = {}
    for name, entry in models.items():
        digest = str((entry or {}).get("digest") or "")
        if digest:
            twins.setdefault(digest, []).append(str(name))
    for name in sorted(models):
        entry = models[name] or {}
        state = str(entry.get("state") or "")
        word = "NO ROOM" if state == "over" else (state or "-")
        note = " · splits across the cards" if entry.get("split") else ""
        same = [n for n in twins.get(str(entry.get("digest") or ""), []) if n != name]
        if same:
            note += f" · same weights as {', '.join(sorted(same))}"
        lines.append(f"  {word:<7} {_gb(entry.get('size_bytes')):>9}  {name}{note}")
    if not models:
        lines.append("  (no Ollama on this machine, or it did not answer)")
    return "\n".join(lines)


def render_backends(data: Dict[str, Any]) -> str:
    """One line per backend, intent and observation side by side. The `note`
    is printed because "unavailable — declared but not implemented" and
    "unavailable — the daemon is down" are different answers to the same
    question, and a coordinator acts differently on each."""
    lines = []
    for row in data.get("backends") or []:
        d, o = row.get("declared") or {}, row.get("observed") or {}
        flags = []
        if d.get("attended_only"):
            flags.append("attended-only")
        if not d.get("implemented"):
            flags.append("not built yet")
        lines.append(
            f"{d.get('id')} [{o.get('state')}] isolation={d.get('isolation')} "
            f"can={','.join(d.get('capabilities') or []) or '-'}"
            + (f" ({'; '.join(flags)})" if flags else "")
        )
        lines.append(f"    evidence: {o.get('evidence')}")
    docker = data.get("docker") or {}
    lines.append(f"docker CLI on PATH: {docker.get('cli_present')} — {docker.get('means')}")
    return "\n".join(lines) or "no backends declared"


def render_plan(data: Dict[str, Any]) -> str:
    """Where the run would go, under what spec, and — if nowhere — why. The
    spec line is the point: it is what the run would be *allowed* to do, and
    reading it before dispatching is cheaper than reading it in an audit."""
    if not data.get("ok"):
        err = data.get("error") or {}
        return f"REJECTED at {err.get('path')}: {err.get('message')}"
    d = data.get("decision") or {}
    skill = data.get("skill") or {}
    head = f"{skill.get('id')} {skill.get('version')}"
    if not d.get("ok"):
        lines = [f"{head}: WOULD NOT RUN ({d.get('reason')})", f"  {d.get('detail')}"]
    else:
        spec = d.get("spec") or {}
        limits = spec.get("limits") or {}
        lines = [
            f"{head}: would run on {d.get('backend')} ({spec.get('isolation')})",
            f"  network={spec.get('network')} secrets={spec.get('secret_names') or 'none'} "
            f"timeout={limits.get('seconds')}s attended={spec.get('attended_ack')}",
        ]
    cards = data.get("approvals") or []
    lines.append(f"  approval cards it will raise: {', '.join(cards) or 'none'}")
    for row in d.get("candidates") or []:
        if not row.get("ok"):
            lines.append(f"  no {row.get('backend')}: {row.get('reason')}")
    return "\n".join(lines)


def render_skills_audit(data: Dict[str, Any]) -> str:
    """Valid and runnable are different columns on purpose: a skill that
    declares no backend is correct and cannot run, and painting that red would
    teach the reader to ignore the audit."""
    totals = data.get("totals") or {}
    lines = [f"{totals.get('skills', 0)} skills · {totals.get('valid_manifest', 0)} with a "
             f"valid manifest · {totals.get('runnable_now', 0)} runnable right now"]
    for row in data.get("stored") or []:
        if not row.get("ok"):
            lines.append(f"  REJECTED {row.get('name')}: {row.get('error_path')}: "
                         f"{row.get('error')}")
            continue
        manifest = row.get("manifest") or {}
        perms = manifest.get("permissions") or {}
        mark = "run" if row.get("runnable") else "---"
        lines.append(f"  {mark} {manifest.get('id')} {manifest.get('version')} "
                     f"backends={perms.get('backends') or 'none'}")
        if row.get("why_not"):
            lines.append(f"        {row['why_not']}")
    local = data.get("workspace_skills") or []
    if local:
        lines.append(f"  workspace skills ({data.get('workspace_search')}):")
        for item in local:
            lines.append(f"    {item.get('name')} — {item.get('origin')} "
                         f"(distance {item.get('distance')})"
                         + (f" [{item['error']}]" if item.get("error") else ""))
    elif data.get("workspace_search"):
        lines.append(f"  no workspace skills — searched: {data['workspace_search']}")
    lines.append(f"  {data.get('note')}")
    return "\n".join(lines)


def render_changeset(data: Dict[str, Any]) -> str:
    """The report, with the doubts kept next to the verdict.

    The server already renders the readable form; this adds the two lists a
    coordinator has to see before repeating a summary — what was claimed and
    not seen, and what changed without being mentioned — because those are
    exactly the ones a confident sentence leaves out."""
    if not data.get("ok"):
        return (f"REFUSED at {data.get('field')}: {data.get('reason')}"
                if data.get("field") else f"Error: {data.get('reason') or data}")
    lines = [data.get("rendered") or ""]
    if data.get("job_verdict"):
        lines.append(f"  the job said: {data['job_verdict']}")
    for gap in data.get("gaps") or []:
        lines.append(f"  doubt · {gap.get('kind')}: {gap.get('detail')}")
    lines.append(f"  fingerprint {str(data.get('fingerprint'))[:16]}")
    return "\n".join(x for x in lines if x)


def render_media_recipes(data: Dict[str, Any], engine: Dict[str, Any]) -> str:
    """The recipes, and what the engines can actually do right now.

    The engine lines come first because they change the answer: a beautiful
    catalogue in front of a ComfyUI that is not running wastes the next three
    tool calls.

    There can be more than one engine — one per GPU is the usual reason — so
    each is listed with its card and its models. Which one a render lands on
    is not this tool's business (`media_render` decides and says why), but
    what is on each of them is, because a model that exists on only one engine
    is still a model this machine can use."""
    lines = []
    engines = engine.get("engines")
    if isinstance(engines, list) and len(engines) > 1:
        lines.append(f"engines: {engine.get('ready')} of "
                     f"{engine.get('configured')} ready")
        for one in engines:
            where = one.get("gpu") or one.get("url")
            vram = one.get("vram_gb")
            card = f"{where} ({vram} GB)" if vram else str(where)
            if one.get("ok"):
                have = one.get("checkpoints") or []
                queued = one.get("queued")
                busy = "idle" if not queued else f"{queued} queued"
                lines.append(f"  {one.get('url')} — {card} · {busy}")
                if have:
                    lines.append(f"      models: {', '.join(have[:8])}"
                                 + (f" (+{len(have) - 8} more)" if len(have) > 8 else ""))
            else:
                lines.append(f"  {one.get('url')} — NOT READY "
                             f"({one.get('reason')}): {one.get('detail')}")
    elif engine.get("ok"):
        lines.append(f"engine: ready — {engine.get('detail')}")
        have = engine.get("checkpoints") or []
        if have:
            lines.append(f"  models on it: {', '.join(have[:8])}"
                         + (f" (+{len(have) - 8} more)" if len(have) > 8 else ""))
    else:
        lines.append(f"engine: NOT READY ({engine.get('reason')}) — {engine.get('detail')}")

    for wf in data.get("workflows") or []:
        lines.append(f"{wf.get('id')} {wf.get('version')} — {wf.get('title')}")
        for spec in wf.get("inputs") or []:
            bits = [spec.get("type")]
            if spec.get("choices"):
                bits.append("one of " + "/".join(str(c) for c in spec["choices"]))
            if spec.get("required"):
                bits.append("REQUIRED")
            if spec.get("default") is not None:
                bits.append(f"default {spec['default']!r}")
            lines.append(f"    {spec.get('name')}: {' · '.join(str(b) for b in bits)}"
                         + (f" — {spec['title']}" if spec.get("title") else ""))
        for model in wf.get("models") or []:
            lines.append(f"    needs model {model.get('name')} "
                         f"[{model.get('license') or 'licence unstated'}]")
    for broken in data.get("broken") or []:
        lines.append(f"  BROKEN {broken.get('file')}: {broken.get('field')}: "
                     f"{broken.get('reason')}")
    if not data.get("workflows"):
        lines.append("no approved templates are installed")
    lines.append("a render can only use one of these; there is no way to send a "
                 "graph, on purpose")
    return "\n".join(lines)


def render_media_plan(data: Dict[str, Any]) -> str:
    if not data.get("ok"):
        head = f"WOULD NOT RUN ({data.get('reason')})"
        if data.get("field"):
            head += f" at {data['field']}"
        return f"{head}: {data.get('detail')}"
    lines = [f"{data.get('workflow')} {data.get('version')} would run:"]
    for key, value in sorted((data.get("values") or {}).items()):
        lines.append(f"  {key} = {value!r}")
    for model in data.get("models") or []:
        lines.append(f"  model {model.get('name')} "
                     f"[{model.get('license') or 'licence unstated'}]")
    chosen = data.get("engine") or {}
    if chosen.get("chosen_because"):
        where = chosen.get("gpu") or chosen.get("url") or ""
        lines.append(f"  would run on {where}: {chosen['chosen_because']}")
    lines.append("  nothing has been queued; call media_render to actually do it")
    return "\n".join(lines)


def render_media_run(data: Dict[str, Any]) -> str:
    if not data.get("ok"):
        detail = data.get("detail") or ""
        return (f"{data.get('run_id') or 'media run'}: {data.get('reason')}"
                + (f" — {detail}" if detail else ""))
    lines = [f"{data.get('run_id')} · {data.get('status')} "
             f"· {data.get('workflow') or ''} {data.get('version') or ''}".rstrip()]
    where = data.get("engine_gpu") or data.get("engine_url") or ""
    if data.get("chosen_because"):
        # Which card it landed on and why. On a one-engine machine this is
        # noise; on a two-GPU machine it is the difference between "it is
        # slow" and "it queued behind the other one".
        lines.append(f"  on {where}: {data['chosen_because']}" if where
                     else f"  {data['chosen_because']}")
    elif where:
        lines.append(f"  on {where}")
    if data.get("engine_job_id"):
        lines.append(f"  engine job {data['engine_job_id']}")
    if data.get("reason"):
        lines.append(f"  {data['reason']}")
    if data.get("engine_reachable") is False:
        lines.append("  the engine could not be reached, so what it is doing is "
                     "unknown rather than failed")
    for art in data.get("artifacts") or []:
        prov = art.get("provenance") or {}
        lines.append(f"  artifact {art.get('id')} ({art.get('kind')}, "
                     f"{art.get('byte_size')} bytes) seed={prov.get('seed')} "
                     f"model={prov.get('model')} [{prov.get('model_license')}]")
    if data.get("status") in ("queued", "running"):
        lines.append("  call media_status again in a while")
    return "\n".join(lines)


def render_workflow_validation(data: Dict[str, Any]) -> str:
    if not data.get("ok"):
        return f"REJECTED at {data.get('field')}: {data.get('reason')}"
    return (f"OK · {data.get('workflow')} {data.get('version')} · "
            f"{data.get('nodes')} nodes · starts with "
            f"{', '.join(data.get('roots') or []) or '-'} · "
            f"fingerprint {str(data.get('fingerprint'))[:16]}")


def render_workflow_run(data: Dict[str, Any]) -> str:
    """One pass, told as an outcome rather than a log.

    `paused` prints what would end the pause and `failed` prints what never
    ran because of it — the two questions a coordinator asks next. A node read
    from its claim instead of re-run is marked, because "it did not run again"
    is the behaviour this whole phase is for and it should be visible."""
    run_id = data.get("run_id")
    if not data.get("ok"):
        return f"{run_id}: {data.get('reason')}"
    status = data.get("status")
    lines = [f"{run_id} · {status} ({data.get('reason')})"]
    for step in data.get("ran") or []:
        mark = step.get("status")
        extra = ""
        if step.get("reason") == "already_attempted":
            extra = "  [read from its claim — not re-run]"
        elif step.get("reason"):
            extra = f"  {str(step['reason'])[:200]}"
        lines.append(f"  {step.get('node_id')}: {mark}{extra}")
    if status == "paused":
        waiting = data.get("waiting_on")
        if data.get("approval_id"):
            lines.append(f"  waiting on {waiting} → approval {data['approval_id']} "
                         f"(a person has to answer it)")
        else:
            lines.append(f"  waiting on {waiting} → until {data.get('wake_at')} "
                         f"(call advance again after that)")
    if data.get("never_reached"):
        lines.append(f"  never ran because of the failure: "
                     f"{', '.join(data['never_reached'])}")
    if data.get("not_taken"):
        lines.append(f"  branch not taken: {', '.join(data['not_taken'])}")
    if data.get("tolerated_failures"):
        lines.append(f"  failed but allowed to: {', '.join(data['tolerated_failures'])}")
    return "\n".join(lines)


def render_workflow_state(data: Dict[str, Any]) -> str:
    run = data.get("run") or {}
    lines = [f"{run.get('id')} · {run.get('workflow_id')} {run.get('workflow_version')} "
             f"· {run.get('status')}"]
    if run.get("reason"):
        lines.append(f"  {run['reason']}")
    for node_id, state in (data.get("nodes") or {}).items():
        line = f"  {node_id}: {state.get('status')} (attempt {state.get('attempt')})"
        if state.get("approval_id"):
            line += f" → approval {state['approval_id']}"
        if state.get("reason"):
            line += f" — {str(state['reason'])[:160]}"
        lines.append(line)
    if data.get("runnable_now"):
        lines.append(f"  could run now: {', '.join(data['runnable_now'])}")
    if data.get("blocked"):
        lines.append(f"  blocked: {', '.join(data['blocked'])}")
    return "\n".join(lines)


def render_validation(data: Dict[str, Any]) -> str:
    """A refusal names the field. A pass names what the manifest will cost:
    the approval cards, and every backend that cannot take it, with why."""
    if not data.get("ok"):
        err = data.get("error") or {}
        return f"REJECTED at {err.get('path')}: {err.get('message')}"
    approvals = data.get("approvals") or {}
    lines = [
        f"OK · fingerprint {str(data.get('fingerprint'))[:16]}",
        f"needs capabilities: {', '.join(data.get('required_capabilities') or []) or '-'}",
        f"approval cards: {', '.join(approvals.get('effective') or []) or 'none'}",
    ]
    implied = approvals.get("implied") or []
    if implied:
        lines.append(f"  …of which UNDECLARED but earned by the permissions asked for: {', '.join(implied)}")
    for row in data.get("candidates") or []:
        mark = "OK " if row.get("ok") else "no "
        detail = row.get("detail") or ""
        lines.append(f"  {mark}{row.get('backend')}: {row.get('reason')}"
                     + (f" — {detail[:120]}" if detail else ""))
    if not data.get("runnable"):
        lines.append(data.get("why_not") or "nothing can run it")
    return "\n".join(lines)


def render_spec_lint(lint: Any) -> List[str]:
    """What the spec lint found missing in a job that ran anyway (`warn`)."""
    if not isinstance(lint, dict) or not lint.get("needs_detail"):
        return []
    lines = [f"SPEC LINT ({lint.get('mode') or 'warn'}): the job ran, but its spec was missing detail "
             f"({', '.join(lint.get('codes') or [])}) - write the next one with:"]
    lines.extend("  - " + str(item) for item in (lint.get("needs_detail") or [])[:8])
    return lines


def render_lint(data: Dict[str, Any]) -> str:
    """The answer of POST /api/dispatch/lint (and of a job refused with 422 `needs_detail`)."""
    mode = data.get("mode") or "warn"
    if data.get("ok"):
        return f"spec lint ({mode}): every task names its files, a verify command and one outcome - ready to dispatch"
    lines = [f"spec lint ({mode}): NOT ready - " + ", ".join(data.get("codes") or [])]
    for row in data.get("tasks") or []:
        problems = row.get("problems") or []
        if not problems:
            lines.append(f"task {row.get('index')} ({row.get('name')}): ok")
            continue
        lines.append(f"task {row.get('index')} ({row.get('name')}):")
        for p in problems:
            lines.append(f"  - {p.get('message')} -> {p.get('fix')}")
    if mode == "enforce":
        lines.append("dispatch_spec_lint is `enforce`: a job like this is refused until the detail is added")
    return "\n".join(lines)


def render_paused(info: Dict[str, Any]) -> str:
    """A job refused with 429: the period budget or the failure breaker says wait."""
    head = "breaker_open" if info.get("status") == "breaker_open" else "budget_paused"
    lines = [f"{head}: {info.get('reason') or 'no reason given'}"]
    if info.get("pause_until_iso"):
        lines.append(f"pause_until: {info['pause_until_iso']}")
    if info.get("retry_after_s") is not None:
        lines.append(f"retry_after_s: {info['retry_after_s']}")
    lines.append("nothing was started and nothing was lost - dispatch it again after pause_until "
                 "(budget_period shows the windows), or do this job yourself")
    return "\n".join(lines)


def _money(metric: str, value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if metric == "usd":
        return f"${v:,.2f}" if v >= 1 else f"${v:,.4f}".rstrip("0").rstrip(".")
    if metric == "gpu_seconds":
        return f"{v:,.0f} s"
    return f"{v:,.0f}"


def _iso(ts: Any) -> str:
    try:
        return datetime.datetime.fromtimestamp(float(ts)).isoformat(timespec="minutes")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def render_worker_caches(data: Dict[str, Any]) -> str:
    rows = data.get("workers") or []
    head = (f"{len(rows)} worker cache folder(s), {(data.get('total_bytes') or 0) / (1024 * 1024):.1f} MB, "
            f"{data.get('active', 0)} running · base {data.get('base')}")
    if not rows:
        return head + "\nno worker has run a command yet"
    lines = [head]
    for r in rows:
        used = ", ".join(f"{k} {v / (1024 * 1024):.1f} MB" for k, v in (r.get("tools") or {}).items() if v)
        lines.append(
            f"- {r.get('name')} [{r.get('kind')}{', running' if r.get('active') else ''}] "
            f"session {r.get('session_id') or '-'} parent {r.get('parent_session_id') or '-'}"
            f"{' agent ' + r['agent'] if r.get('agent') else ''}: "
            f"{(r.get('bytes') or 0) / (1024 * 1024):.1f} MB{'+' if r.get('approximate') else ''}"
            f"{' (' + used + ')' if used else ''}"
            f"{', ' + str(r['cross_reads']) + ' cross read(s)' if r.get('cross_reads') else ''}\n  {r.get('root')}")
    return "\n".join(lines)


def render_stalled(data: Dict[str, Any]) -> str:
    """GET /api/stalled as a few lines."""
    items = data.get("items") or []
    if not items:
        return "nothing is stopped"
    lines = [f"{len(items)} stopped after {data.get('after')} equal failures in a row"]
    for i in items:
        when = "checked every minute" if i.get("checks_itself") else f"next try {_iso(i.get('retry_at'))}"
        lines.append(f"- [{i.get('id')}] {i.get('who')}: {i.get('reason')} ({i.get('failures')} failures, "
                     f"{i.get('avoided')} runs avoided, {when}). {i.get('fix')}")
    return "\n".join(lines)


def render_period_budget(data: Dict[str, Any]) -> str:
    """GET /api/budget/period as a few lines: spend against each target, the pace
    line, when a paused window resumes, the failure breaker and any cooldowns."""
    lines = [f"period budget ({data.get('window')}, resets {_iso(data.get('window_resets_at'))})"]
    if not data.get("enabled"):
        lines.append("no target set: nothing is paced (settings budget_period_targets, budget_gpu_daily_seconds)")
    rows = list(data.get("providers") or [])
    if data.get("gpu"):
        rows.append(data["gpu"])
    for row in rows:
        metric = row.get("metric")
        state = "ok"
        if row.get("paused"):
            state = "PAUSED" + (f" until {_iso(row['paused_until'])}" if row.get("paused_until") else "")
        pace = row.get("pace") or {}
        lines.append(f"- {row.get('provider')} {metric}/{row.get('window')}: {_money(metric, row.get('used'))} of "
                     f"{_money(metric, row.get('target')) if row.get('target') else 'no target'}"
                     + (f" (pace line {_money(metric, pace['allowed'])})" if pace.get("allowed") is not None else "")
                     + f" - {state}")
    for seen in data.get("hosted_seen") or []:
        lines.append(f"  spent on {seen.get('provider')}: {_money('usd', seen.get('usd'))}, {seen.get('tokens')} tokens"
                     + (f", {seen.get('unpriced_tokens')} unpriced" if seen.get("unpriced_tokens") else ""))
    if data.get("interactive_active"):
        lines.append("an interactive chat turn is live: unattended work waits for it")
    br = data.get("breaker") or {}
    if br.get("open"):
        lines.append(f"failure breaker OPEN after {br.get('consecutive_failures')} failures in a row, "
                     f"closes {_iso(br.get('pause_until'))} (or when the owner resets it in Faustus)")
    elif br.get("enabled"):
        lines.append(f"failure breaker closed ({br.get('consecutive_failures', 0)}/{br.get('threshold')} in a row)")
    for cd in data.get("cooldowns") or []:
        lines.append(f"cooldown: {cd.get('endpoint')} after HTTP {cd.get('status')}, "
                     f"{cd.get('remaining_s')} s left (retry-after honoured: {bool(cd.get('honoured_retry_after'))})")
    return "\n".join(lines)




TOOLS: List[Tool] = [
    Tool(name="shell_command", description="Run a literal shell command with no model call, using normal bash policy, sandbox and project directory. Saves output in the owned chat. Dangerous calls return an exact approval id; approval stays a human action in Studio.",
         inputSchema={"type": "object", "properties": {
             "command": {"type": "string"}, "session_id": {"type": "string"},
             "workspace": {"type": "string"}, "project_id": {"type": "string"},
             "autonomy_preset": {"type": "string", "enum": ["supervised", "read_only", "bounded_autonomous"]}},
             "required": ["command"]}),
    Tool(
        name="dispatch_workers",
        description=(
            "Hand mechanical work to Faustus's LOCAL workers (Ollama on this machine) and get back a compact "
            "result — never a transcript. Give 1–4 self-contained tasks (each an instruction, optionally files "
            "and a model), the workspace folder they are confined to (required), the command that proves the "
            "job is done (`verify`; Faustus runs it itself after the workers, auto-detects the test runner when "
            "omitted, and sends one fixer worker with the failure output when it fails), and whether the tasks "
            "may run in parallel. Returns the job id and the Faustus chat where the control board lives. Then "
            "call workers_wait (again, while it says wait_again)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array", "minItems": 1, "maxItems": 4,
                    "items": {"anyOf": [
                        {"type": "string"},
                        {"type": "object", "properties": {
                            "instruction": {"type": "string"},
                            "name": {"type": "string"},
                            "files": {"type": "array", "items": {"type": "string"}},
                            "model": {"type": "string"},
                        }, "required": ["instruction"]},
                    ]},
                    "description": "Self-contained tasks; say exactly what 'done' means (tests to pass, files to change).",
                },
                "workspace": {"type": "string", "description": "Absolute folder the workers are confined to (required)."},
                "context": {"type": "string", "description": "Shared context every worker gets (short)."},
                "verify": {"type": "string", "description": "Shell command run by Faustus in the workspace after the workers to prove the job ('pytest -q', 'npm test'…). 'auto' (default) detects the project's test runner; 'none' skips."},
                "verify_scope": {"type": "string", "enum": ["related", "all"], "default": "related",
                                 "description": "auto mode: the tests related to the changed files, or the whole suite."},
                "expected_output_contains": {"type": "string", "maxLength": 512,
                                             "description": "A short landmark you expect in the verification's output ('47 passed', 'OK'). Declare it NOW, with the plan: exit 0 is not evidence a suite ran — a collection that found nothing reports it too — so if the run exits 0 without this string Faustus records the job as failed instead of passed. Omit it and nothing is checked."},
                "fix_rounds": {"type": "integer", "minimum": 0, "maximum": 4, "default": 1,
                               "description": "When the verification fails: at MOST how many times one fixer worker gets the failure output before Faustus gives up (status `partial`). Faustus stops earlier on its own when the rounds stop changing anything (convergence). The server clamps values above its own cap (2 with the convergence detector off, 4 with it on)."},
                "parallel": {"type": "boolean", "default": True},
                "reviewer": {"type": "boolean", "default": False, "description": "Add a reviewer worker after the others."},
                "model": {"type": "string", "description": "Model on the dispatch endpoint (default: the configured worker model)."},
                "max_rounds": {"type": "integer", "minimum": 3, "maximum": 40},
                "timeout_s": {"type": "integer", "minimum": 60, "maximum": 7200},
            },
            "required": ["tasks", "workspace"],
        },
    ),
    Tool(
        name="workers_wait",
        **{"x-timeout-s": _MAX_WAIT + 15},
        description="Block until a dispatched job finishes (up to timeout_s, default 300) and return its compact result: verdict, what changed on disk, the verification Faustus ran, and each worker's status. If it answers `still running`, call it again — never re-dispatch the same task.",
        inputSchema={"type": "object", "properties": {
            "job_id": {"type": "string"},
            "timeout_s": {"type": "integer", "minimum": 5, "maximum": 600, "default": 300},
        }, "required": ["job_id"]},
    ),
    Tool(
        name="workers_wait_for",
        **{"x-timeout-s": _MAX_WAIT + 15},
        description=(
            "Block until ONE condition holds for a dispatched job and return the moment it does — "
            "not on a poll tick. `condition` is one of: `done` (same as workers_wait), "
            "`phase:<name>` (the job reaches a phase, e.g. `phase:verification`), "
            "`worker:<label>:<state>` (a worker's own output says rate_limited / waiting_for_input / "
            "stuck / auth_error / disk_full / oom / finished_ok / failed — `*` for any worker), "
            "`event:<text>` (any board event contains it), or `changed` (anything changed on disk). "
            "Answers {met, condition, waited_s, state}: `met: false` means the timeout ran out, which "
            "is NOT an error — wait again. A worker reported in a blocked state was never killed for "
            "it: read `why` and fix the cause instead of re-dispatching."
        ),
        inputSchema={"type": "object", "properties": {
            "job_id": {"type": "string"},
            "condition": {"type": "string", "default": "done",
                          "description": "done | changed | phase:<name> | worker:<label>:<state> | event:<text>"},
            "timeout_s": {"type": "integer", "minimum": 5, "maximum": 600, "default": 300},
        }, "required": ["job_id"]},
    ),
    Tool(
        name="workers_status",
        description="Current status of a dispatched job (progress per worker while it runs; the compact result when done).",
        inputSchema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    ),
    Tool(
        name="workers_events",
        description=("The control-board events of a job so far (last 400) — for diagnosing a stuck worker. "
                     "Names the state each worker's own output reports (rate limited, waiting for input, "
                     "stuck…) with the literal that proves it; such a worker is reported, never killed."),
        inputSchema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    ),
    Tool(
        name="workers_cancel",
        description="Stop a dispatched job.",
        inputSchema={"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]},
    ),
    Tool(
        name="workers_lint",
        description=(
            "Check a task spec BEFORE dispatching it, without starting anything: is a file named, is there an "
            "exact verify command, is there one outcome, are the vague verbs backed by criteria, does a public "
            "API touched carry a 'do not change' line? Takes the same `tasks` (and `verify`, `criteria`) as "
            "dispatch_workers and answers what is missing and how to fix it. With the setting dispatch_spec_lint "
            "= enforce a job that fails this is refused; in warn (default) it runs and the answer carries the lint."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "tasks": {"type": "array", "minItems": 1, "items": {"anyOf": [
                    {"type": "string"},
                    {"type": "object", "properties": {"instruction": {"type": "string"}, "name": {"type": "string"},
                                                      "files": {"type": "array", "items": {"type": "string"}},
                                                      "criteria": {"type": "array", "items": {"type": "string"}}},
                     "required": ["instruction"]}]}},
                "verify": {"type": "string", "description": "the exact command that proves the job is done"},
                "criteria": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["tasks"],
        },
    ),
    Tool(
        name="budget_period",
        description=(
            "The period budget: spend on each hosted provider against its target for the day or week (and the "
            "pace line it is held to), the local model's GPU-seconds for today, whether an interactive chat turn "
            "is live (unattended work waits for it), the failure breaker (paused after N unattended runs in a "
            "row failed) and any provider in cooldown after a 429. Read it when dispatch_workers answers "
            "budget_paused or breaker_open: it says when the pause ends. Read-only; the breaker closes by "
            "itself, or the owner resets it in Faustus."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="stalled_requests",
        description=(
            "Requests of apps, scheduled tasks and unattended jobs that Faustus stopped because they kept failing "
            "the same way: who asks, why it fails, what to do about it, how many runs were avoided and when it is "
            "tried again. action=list (default), try (check the cause now and let it run when it works; needs id), "
            "forget (start counting from zero; needs id). A job answered request_paused is one of these. "
            "Keywords: peticiones paradas, fallo repetido, no sirve, reintentar ahora, stuck, circuit breaker."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "try", "forget"]},
            "id": {"type": "string", "description": "id from the list"}}},
    ),
    Tool(
        name="workers_guide",
        description="How to use these workers well: what to dispatch, how to write a task, how to read a result. Read it once per session before the first dispatch.",
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="workers_caches",
        description=(
            "Each isolated worker's own package caches. Every delegated worker (dispatch_workers, "
            "delegate_agents, an agent definition's minions, swarm workers) and every fan-out candidate "
            "resolves pip, npm, uv, yarn, pnpm, poetry, go and nuget packages and its temp files through a "
            "folder of its own, so two workers never share a cache. Lists those folders: worker name, child "
            "session, parent session, whether it is running, total size and size per tool, and how many "
            "times it named another worker's folder. Filter with session_id, parent_session_id or kind "
            "(delegate | fanout). Read-only."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string", "description": "One worker's child session id."},
            "parent_session_id": {"type": "string", "description": "All workers of one parent chat."},
            "kind": {"type": "string", "enum": ["delegate", "fanout"]},
        }},
    ),
    Tool(
        name="design_canvas_history",
        description=(
            "Faustus design canvases (the seven-dimension designs filed before coding: requirements, entities, "
            "approach, structure, operations, norms, safeguards). Every filing is a numbered version. Without "
            "canvas_id: the filed canvases (filter by project_id). With canvas_id: its versions (who, when, "
            "goal, shape) and its decision log. Read-only."
        ),
        inputSchema={"type": "object", "properties": {
            "canvas_id": {"type": "string", "description": "The canvas (its concept id)."},
            "project_id": {"type": "string"},
        }},
    ),
    Tool(
        name="design_canvas_diff",
        description=(
            "Semantic diff between two versions of a design canvas: which elements were added, removed, changed "
            "(the same entry reworded), moved to another section or reordered, the approach compared sentence "
            "by sentence, and the decisions logged on the versions in between. Default: the previous version "
            "against the latest. Read-only."
        ),
        inputSchema={"type": "object", "required": ["canvas_id"], "properties": {
            "canvas_id": {"type": "string"},
            "from_version": {"type": "integer"},
            "to_version": {"type": "integer"},
        }},
    ),
    Tool(
        name="design_canvas_decide",
        description=(
            "Log a decision on a design canvas version: what was decided, why, and who decided it (default: the "
            "latest version). It shows up in the canvas history, in every diff that spans that version and in "
            "the Design canvases panel of Faustus."
        ),
        inputSchema={"type": "object", "required": ["canvas_id", "decision"], "properties": {
            "canvas_id": {"type": "string"},
            "decision": {"type": "string"},
            "why": {"type": "string"},
            "author": {"type": "string"},
            "version": {"type": "integer"},
        }},
    ),
    Tool(
        name="workers_cache_clear",
        description=(
            "Empty a worker's own package caches (the folders workers_caches lists): one worker by "
            "session_id or root, or every idle worker with all=true. A running worker is skipped unless "
            "force=true; forget=true also removes the folder so the worker drops off the list. Answers "
            "what was freed and what was skipped."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string"},
            "root": {"type": "string", "description": "The cache folder as workers_caches printed it."},
            "all": {"type": "boolean"},
            "force": {"type": "boolean"},
            "forget": {"type": "boolean"},
        }},
    ),
    Tool(
        name="todo_assign_agent",
        # Initial POST (30), wait loop (600), final sleep (3) and GET
        # including its existing single read retry (2 * 30).
        **{"x-timeout-s": _MAX_WAIT + 3 + 3 * _TIMEOUT},
        description=(
            "Hand one of the owner's todos (a note of type todo/checklist in Notas) to a Faustus agent. "
            "It opens a new agent conversation with the todo as the task, starts it in the background and "
            "links both ways; the todo shows 'en curso por agente' and, when the run ends, carries its "
            "summary and a status: done (completed run), needs_review (stopped on an approval or gave no "
            "answer) or failed. Never auto-completes a todo without a finished run. Autonomy is never "
            "widened: the run gets the stricter of the project's preset (supervised when none) and the "
            "`autonomy_preset` asked for. Calling again while the run is live returns that run. With "
            "`wait` it also blocks (up to 10 minutes) until the run ends. Needs a token with "
            "todos:write and agents:dispatch (profile 'todo_agent')."
        ),
        inputSchema={"type": "object", "properties": {
            "todo_id": {"type": "string", "description": "The note id of the todo."},
            "project_id": {"type": "string", "description": "Optional native project to run in (its workspace and autonomy apply)."},
            "autonomy_preset": {"type": "string", "enum": ["read_only", "supervised", "bounded_autonomous"],
                                "description": "Optional; can only tighten the baseline, never loosen it."},
            "model": {"type": "string", "description": "Optional model name on the default endpoint."},
            "wait": {"type": "boolean", "default": False},
        }, "required": ["todo_id"]},
    ),
    Tool(
        name="workers_list",
        description="Recent dispatched jobs (id, status, title).",
        inputSchema={"type": "object", "properties": {"limit": {"type": "integer", "default": 20}}},
    ),
    Tool(
        name="models_fit",
        description=(
            "Which models the local Ollama has, HOW BIG each one is and whether it fits this "
            "machine's card — read it before naming a `model` in a dispatched task, and before "
            "asking for a big context window. A model whose weights do not fit is not rejected: it "
            "runs with layers on the CPU or paging over PCIe at a fraction of the speed, so the "
            "only symptom is a job that takes ten times longer for no stated reason. Also names the "
            "tags that are the same weights under two names, where switching is a no-op."
        ),
        inputSchema={"type": "object", "properties": {
            "refresh": {"type": "boolean", "default": False,
                        "description": "Ask the card and Ollama again instead of the server's 20 s cache. "
                                       "Worth it right after loading or unloading a model, not otherwise."},
        }},
    ),
    Tool(
        name="model_server_check",
        description=(
            "Check a model server on this machine and restart it if it is stuck answering every prompt "
            "with one symbol repeated (\"////\", \"????\"): it is asked for a one-line greeting first, "
            "and only a garbage answer leads to a restart (a managed engine, a server whose launcher "
            "script is still running, or one with a restart command in Settings). Without `url`, lists "
            "the recent checks and restarts."
        ),
        inputSchema={"type": "object", "properties": {
            "url": {"type": "string", "description": "The server, e.g. http://127.0.0.1:8081/v1"},
            "model": {"type": "string", "description": "Model name to ask with (any name works on llama-server)"},
        }},
    ),
    Tool(
        name="session_usage",
        description=(
            "What a Faustus chat (or a dispatched worker's chat) used, per model: turns, model steps, "
            "tool calls, input/output tokens, how much of the prompt the cache served, time and cost. "
            "Use it to judge what a job really cost before sending the next one the same way."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string", "description": "The chat id (a dispatched worker's session id works)"},
        }, "required": ["session_id"]},
    ),
    Tool(
        name="slot_cache",
        description=(
            "The saved llama-server slots of documents pinned to chats (cache-augmented generation): "
            "what is saved and how big, the caps, servers that were started without --slot-save-path, "
            "and how many turns restored the document instead of reading it again. action=clear "
            "deletes the saved files (all of them, or only those of one `session_id`); the chat's next "
            "turn reads its document again and saves it afresh."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["status", "clear"], "default": "status"},
            "session_id": {"type": "string", "description": "With action=clear: only this chat's saved slots."},
        }},
    ),
    Tool(
        name="memory_jobs",
        description=(
            "State of Faustus's memory upkeep jobs (the tidy-up of saved memories and the learned-memory "
            "curator): which worker holds each one, when it last finished and on what input, how many "
            "times it failed and when it may retry. Use it to tell 'nothing to do' from 'someone is "
            "already doing it' from 'backing off after a failure'."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="run_spend",
        description=(
            "Where one agent run's model spend went, per purpose: main rounds, compaction, recovery, advisor, "
            "verifier, research, memory upkeep, workers. Tokens per purpose, how many calls never reported "
            "usage, and cost that stays 'unknown' when a remote provider gave no price. Use it to see which "
            "auxiliary call is eating a run's budget."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string", "description": "The run id (the chat session id when the run has none)"},
        }, "required": ["run_id"]},
    ),
    Tool(
        name="model_hedge",
        description=(
            "Hedged first token of the Faustus chat model: when a streamed request has released no first "
            "token after a delay, the same request also goes to a hedge target (same model on another "
            "endpoint, the first fallback, a named endpoint_id::model, or reissue: the identical request "
            "re-sent to the same server, for one request it accepted and holds silent) and the stream that "
            "answers first is used; the other is closed so the server aborts it. auto ends in reissue when "
            "there is no other route. A re-send is limited per turn (reissue_max, reissue_overrides) and "
            "skipped when the server reports requests waiting in its queue. Targets are always on the "
            "global LLM service (the Sparks), never a local text model. action=status: settings, the hedge "
            "the default model gets, selectable targets, recent races and skipped re-sends (who answered, "
            "after how many seconds, why a re-send was skipped). action=set: enabled, delay_s, target, "
            "delay_overrides, reissue_max, reissue_overrides."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["status", "set"], "default": "status"},
            "enabled": {"type": "boolean"},
            "delay_s": {"type": "number", "description": "1-600 seconds without a first token"},
            "target": {"type": "string", "description": "auto, same_model, fallback, reissue, off, <endpoint_id> or <endpoint_id>::<model>"},
            "delay_overrides": {"type": "object", "description": "{model: seconds}"},
            "reissue_max": {"type": "integer", "description": "0-5 re-sends per turn (target reissue)"},
            "reissue_overrides": {"type": "object", "description": "{model: re-sends per turn}"},
            "limit": {"type": "integer", "default": 20},
        }},
    ),
    Tool(
        name="probe_backoff",
        description=(
            "Model servers whose capability probes Faustus has paused because they keep refusing "
            "connections (a llama.cpp or Ollama endpoint that is configured but not running). After 2 "
            "refusals in a row of the same host:port, auto-detection (vision helper, context window, "
            "model capabilities, hedge targets) skips that server for 60 s, doubling on each further "
            "refusal up to 15 min; any answer from it ends the pause. action=status lists each paused "
            "server (failures, seconds until the next try, last error) and which endpoint ids point at "
            "it; action=clear probes again now (url or endpoint_id for one server, nothing for all)."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["status", "clear"], "default": "status"},
            "url": {"type": "string", "description": "Any URL of the server to clear (clear only)"},
            "endpoint_id": {"type": "string", "description": "Endpoint whose server to clear (clear only)"},
        }},
    ),
    Tool(
        name="turn_review",
        description=(
            "What the last turns of a Faustus chat actually did, from what they saved: tools, failures with "
            "exit codes and output excerpts, rounds, writes, slowest calls, prompt-cache reuse, and findings "
            "(the same failure twice, a loop over one tool, many rounds without writing, a lost cache). "
            "Read it before re-sending a job that failed, instead of guessing what went wrong."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string", "description": "The chat id"},
            "turns": {"type": "integer", "default": 1, "description": "How many recent turns (1-10)"},
        }, "required": ["session_id"]},
    ),
    Tool(
        name="run_report",
        description=(
            "What a Faustus run did, cost and left open, from its durable records. view=effects: emails, messages, "
            "webhooks, calendar/HTTP writes and connector writes that left the machine, with their state and whether "
            "the outcome is still unknown (unresolved=true lists only those). view=ledger: a turn replayed call by "
            "call, including approvals and what resumed after a restart. view=cost: where one turn's time and tokens "
            "went, by cause (model rounds, tools, compaction, recovery, advisor, workers, retries); what nobody "
            "reported stays unknown. view=orphans: workers whose parent run is gone. Read it before re-sending "
            "anything whose outcome was unknown, and before judging a slow or expensive turn."
        ),
        inputSchema={"type": "object", "properties": {
            "view": {"type": "string", "enum": ["effects", "ledger", "cost", "orphans"]},
            "session_id": {"type": "string", "description": "The chat id (ledger, cost)"},
            "run_id": {"type": "string", "description": "A specific run (default: the latest with work)"},
            "turn": {"type": "integer", "default": 0, "description": "0 = latest turn, 1 = the one before (ledger, cost)"},
            "unresolved": {"type": "boolean", "default": False, "description": "effects: only unknown or partial outcomes"},
        }, "required": ["view"]},
    ),
    Tool(
        name="agent_message",
        description=(
            "The mailbox between agents. action=send: leave a message for a Faustus chat (to = its session id); it is "
            "shown there as coming from an outside caller (external:<sender>), never as the user. urgent=true wakes an "
            "idle chat (a turn starts and reads it); a normal message waits for the chat's next turn. A reply chain "
            "stops at 3 relays and each chat is woken at most a few times an hour; a refusal comes back with its "
            "reason - report it, do not work around it. A message is never an approval: it cannot answer a pending "
            "tool approval or change permissions or settings. action=inbox / outbox: a chat's messages with their "
            "state; action=read: mark a chat's inbox as read."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "enum": ["send", "inbox", "outbox", "read"], "default": "send"},
            "to": {"type": "string", "description": "send: the session id of the chat to message"},
            "body": {"type": "string", "description": "send: the message (up to 4000 characters)"},
            "urgent": {"type": "boolean", "default": False, "description": "send: wake an idle chat"},
            "reply_to": {"type": "string", "description": "send: the id of the message this answers (keeps the relay count)"},
            "sender": {"type": "string", "description": "send: a label for who is calling (shown as external:<sender>)"},
            "session_id": {"type": "string", "description": "inbox / outbox / read: the chat whose mailbox to read"},
            "state": {"type": "string", "enum": ["unread", "queued", "delivered", "read", "refused"]},
        }, "required": []},
    ),
    Tool(
        name="answer_versions",
        description=(
            "The earlier answers a Faustus chat keeps for each question still in it: what a regenerate or an "
            "edit replaced, with when, which model and the start of each. Use it to compare a worker's retry "
            "with its first attempt before deciding which one to trust."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string", "description": "The chat id"},
            "chars": {"type": "integer", "default": 400, "description": "How much of each answer to show (80-4000)"},
        }, "required": ["session_id"]},
    ),
    Tool(
        name="session_events",
        description=(
            "A Faustus chat as normalized events, one JSON object per line: session, prompt, response, "
            "tool_call (tool, args, status, duration, result excerpt) and file_change (path). The same "
            "shape other agents' session logs use, so a worker's run can be mined or compared line by line."
        ),
        inputSchema={"type": "object", "properties": {
            "session_id": {"type": "string", "description": "The chat id"},
            "types": {"type": "array", "items": {"type": "string"},
                      "description": "Keep only these event types (e.g. [\"tool_call\", \"file_change\"])"},
            "last": {"type": "integer", "default": 200, "description": "At most this many events, the newest (1-2000)"},
        }, "required": ["session_id"]},
    ),
    Tool(
        name="objectives_list",
        description=(
            "The objectives dashboard of a Faustus project: every objective with status, priority, "
            "dependencies and a structural impact score. Mention the relevant OBJ-id in dispatched task "
            "instructions so the outcome is recorded as evidence on that objective."
        ),
        inputSchema={"type": "object", "properties": {
            "project": {"type": "string", "description": "Project id, sidebar folder or name."},
        }, "required": ["project"]},
    ),
    Tool(
        name="guard_explain",
        description=(
            "Pre-check a shell command against Faustus's destructive-command guard BEFORE dispatching "
            "workers that would run it: returns the tier (SAFE/CAUTION/DANGEROUS/CRITICAL), the rule "
            "that matched, whether an allowlist entry covers it, the current guard mode, and the full "
            "classification trace. DANGEROUS/CRITICAL commands stop for a per-command approval card in "
            "enforce mode, so a coordinator should either avoid them, allowlist a reviewed pattern, or "
            "expect the run to wait for the owner."
        ),
        inputSchema={"type": "object", "properties": {
            "command": {"type": "string", "description": "The exact command to classify."},
        }, "required": ["command"]},
    ),
    Tool(
        name="memory_pack",
        description=(
            "What Faustus has LEARNED and would put in a local worker's prompt right now: the "
            "procedural rules it scored from earlier turn outcomes, the memories relevant to a "
            "query, and the anti-patterns it inverted after they kept causing failures. Read it "
            "before writing task instructions so you do not re-teach what this machine already "
            "knows — or contradict a rule it learned the hard way."
        ),
        inputSchema={"type": "object", "properties": {
            "project": {"type": "string", "description": "Project id, sidebar folder or name; omit for the unscoped rules."},
            "query": {"type": "string", "description": "What the work is about; drives the 'Relevant memories' section."},
        }},
    ),
    Tool(
        name="objectives_apply",
        description=(
            "Update a Faustus project's objectives with TYPED DELTAS (never a rewrite). Each delta: "
            "{op: ADD|EDIT|KILL, id (EDIT/KILL), title, status: open|in_progress|blocked|done|dropped, "
            "priority: 1-4 (1 highest), notes, deps: [OBJ-ids], rationale}. Conflicts are reported "
            "in-band; valid deltas in the same batch still apply."
        ),
        inputSchema={"type": "object", "properties": {
            "project": {"type": "string", "description": "Project id, sidebar folder or name."},
            "deltas": {"type": "array", "minItems": 1, "items": {"type": "object"},
                       "description": "Typed ADD/EDIT/KILL deltas as described above."},
        }, "required": ["project", "deltas"]},
    ),
    Tool(
        name="contracts_backends",
        description=(
            "Which execution backends Faustus declares, what each can do, and what is actually "
            "known about it right now. Declarations are durable intent; observations are "
            "disposable facts — a backend that is declared but not built reports 'unavailable', "
            "and a docker CLI on PATH is never reported as a running daemon. Read this before "
            "writing a skill manifest so its `permissions.backends` names something real."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="contracts_validate_skill",
        description=(
            "Validate a skill manifest against the Faustus contract WITHOUT installing anything. "
            "Returns either the exact field that is wrong and why, or the manifest's fingerprint, "
            "the approval cards it will trigger — including the ones it asked for but forgot to "
            "declare, because asking for the network earns the card whether or not the manifest "
            "says so — and which backends could run it, with a reason for each that could not. "
            "Pure: no install, no run, no side effect."
        ),
        inputSchema={"type": "object", "properties": {
            "manifest": {"type": "object", "description":
                         "The manifest: id, version, title, inputs, outputs, memory, "
                         "permissions {network, secrets, backends, filesystem, host_access}, "
                         "approval {required_when}."},
        }, "required": ["manifest"]},
    ),
    Tool(
        name="contracts_plan_run",
        description=(
            "Ask where a skill manifest WOULD run and under what execution spec — which "
            "backend, what isolation, whether the network is open, which secrets cross, "
            "what timeout — plus the approval cards it will raise. Nothing runs, nothing "
            "is installed and no scratch directory is created. Faustus never falls back "
            "to the host: if the sandbox is unavailable the answer is a refusal naming "
            "the reason, not a quieter place to run."
        ),
        inputSchema={"type": "object", "properties": {
            "manifest": {"type": "object", "description": "The skill manifest."},
            "workspace": {"type": "string", "description": "Folder the run would be confined to."},
            "prefer": {"type": "string", "description": "Backend id to try first."},
            "attended_ack": {"type": "boolean", "description":
                             "The user's acknowledgement that an unsandboxed host run is "
                             "acceptable. Only ever true because a human said so."},
        }, "required": ["manifest"]},
    ),
    Tool(
        name="skills_capability_audit",
        description=(
            "Audit every stored skill as a CAPABILITY rather than as a document: which "
            "ones can describe themselves with a manifest, which of those any backend "
            "could actually run, and the exact field that rejected the rest. Also lists "
            "the skills discoverable from a workspace (.odysseus/.agents/.claude), with "
            "where each came from — a fact for the audit that never grants anything. "
            "Read it before assuming a skill is usable: valid and not runnable is the "
            "normal state, because a skill that declares no backend may not run anywhere."
        ),
        inputSchema={"type": "object", "properties": {
            "workspace": {"type": "string", "description":
                          "Optional folder to search for local skills, up to its "
                          "repository root."},
        }},
    ),
    Tool(
        name="faustus_research_incremental",
        description=(
            "Plan or start an incremental Deep Research refresh: only sections whose "
            "cited sources aged past max_age_days (or whose content hash changed) are "
            "redone; the rest of the saved report stays as-is and updated sections are "
            "marked. action=plan is read-only; action=refresh starts a new session "
            "(status=noop when nothing is stale unless force=true). Same path as "
            "GET/POST /api/research/{id}/incremental|refresh and manage_research "
            "freshness/refresh."
        ),
        inputSchema={"type": "object", "properties": {
            "action": {"type": "string", "description": "plan (default) or refresh"},
            "session_id": {"type": "string", "description": "Saved research id (rp-…)."},
            "max_age_days": {"type": "integer", "minimum": 1, "maximum": 365,
                             "description": "Source age before a section is stale (default 7)."},
            "force": {"type": "boolean", "description": "Redo every section even if fresh."},
            "max_rounds": {"type": "integer", "minimum": 1, "maximum": 20},
        }, "required": ["session_id"]},
    ),
    Tool(
        name="faustus_doctor",
        description=(
            "What this Faustus can ACTUALLY do right now, asked rather than assumed: "
            "which execution backends answer, whether the sandbox image is built, "
            "whether checkpoints work, which media templates are installed and "
            "whether the render engine is up, approvals waiting on a person, and "
            "workflow runs nobody has advanced. Every line that is not OK carries "
            "the fix. Read it FIRST when something did not work — it is much faster "
            "than finding out one refusal at a time. `absent` means this machine "
            "does not have that capability, which is a fact, not a fault; nothing "
            "reports ok that was not actually checked."
        ),
        inputSchema={"type": "object", "properties": {
            "area": {"type": "string", "description":
                     "Optional, comma-separated: runtime, backends, execution, "
                     "coding, media, approvals, workflows, skills."},
            "verbose": {"type": "boolean", "description":
                        "Include the things that are working, one line each."},
        }},
    ),
    Tool(
        name="faustus_failure_sweep",
        description=(
            "Sweep assistant turns in a recent window for deterministic "
            "failure signatures a sample eval would miss: loop breaker, repeated "
            "empty tool results, the same tool error over and over, model "
            "refusals, round/budget caps, expired approvals, empty finals. "
            "Returns a structured JSON projection (complete and parseable — "
            "never character-truncated) with counts, coverage "
            "(complete/partial), next_cursor when more turns remain, and "
            "group pagination via group_offset. Linked session/message ids "
            "only — never prompts, replies or secrets. Same report as "
            "GET /api/diagnostics/failure-sweep and Settings → Diagnostics. "
            "Set publish=true to also post faustus.diag.failure_sweep on the "
            "Hub bus for Cassandra (hub_publish is delivered|skipped|failed)."
        ),
        inputSchema={"type": "object", "properties": {
            "days": {"type": "integer", "description":
                     "How many past days to scan (default 1, max 30)."},
            "publish": {"type": "boolean", "description":
                        "Also emit faustus.diag.failure_sweep on the Hub bus."},
            "cursor": {"type": "string", "description":
                       "Continue a partial sweep from report.next_cursor."},
            "group_offset": {"type": "integer", "description":
                             "Offset into by_signature for large reports."},
        }},
    ),
    Tool(
        name="changeset_prove",
        description=(
            "Ask whether a finished dispatch job's report can be believed. Answers "
            "with a VERDICT (proved/partial/unproved/contradicted), a confidence, "
            "and the named doubts — plus any file the workers CLAIMED to have "
            "changed that Faustus did not see change, and any file that changed "
            "and nobody mentioned. Read this before repeating a worker's summary "
            "as if it were a fact."
        ),
        inputSchema={"type": "object", "properties": {
            "job_id": {"type": "string", "description":
                       "A job id from dispatch_workers / workers_list."},
            "intent": {"type": "string", "description":
                       "What the job was FOR: implement (default), fix, review, "
                       "explore or plan. It decides what evidence is owed — a "
                       "review that changed nothing is a success, an implement "
                       "that changed nothing is not."},
        }, "required": ["job_id"]},
    ),
    Tool(
        name="changeset_check",
        description=(
            "Check a report BEFORE making it. Give what you changed, what you ran "
            "and what you are about to claim; get back the verdict, the doubts, "
            "and every claim the evidence does not support. Pure — nothing is "
            "stored and nothing runs. Use it when you are about to say you fixed "
            "something."
        ),
        inputSchema={"type": "object", "properties": {
            "intent": {"type": "string", "description":
                       "explore | plan | implement | review | fix"},
            "workspace": {"type": "string"},
            "checkpoint": {"type": "string", "description":
                           "The checkpoint sha the work started from. Without it "
                           "the change list cannot be exact, and the claim check "
                           "stays silent rather than guessing."},
            "changes": {"type": "object", "description":
                        "{source: none|mtime|git|checkpoint, added: [], modified: "
                        "[], deleted: [], truncated: bool}"},
            "verification": {"type": "object", "description":
                             "{mode, ran, ok, pre_existing_only, command, summary, "
                             "failures[]}. `ok` absent means NOT VERIFIED — never "
                             "passed — and setting it without `ran` is refused."},
            "claims": {"type": "array", "items": {"type": "object"},
                       "description": "[{path, kind: created|modified|deleted|"
                                      "moved|untouched, detail}]"},
            "commands": {"type": "array", "items": {"type": "object"},
                         "description": "[{argv: [...], exit_code}] — argv, never "
                                        "one string."},
        }, "required": ["intent"]},
    ),
    Tool(
        name="media_recipes",
        description=(
            "The approved media templates this Faustus can render, with the inputs "
            "each one accepts, the models it needs and their LICENCES, and whether "
            "the engine is running and has those models. There is no way to render "
            "anything else: a graph assembled from a prompt is not accepted anywhere "
            "in this system, so read this first and pick one."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    Tool(
        name="media_plan",
        description=(
            "What a render WOULD be, without queueing it: every resolved value "
            "including the defaults and the seed, the models and licences, and a "
            "refusal naming the field if an input is not one the template accepts. "
            "Pure — nothing is queued and no GPU is touched. Show this to a person "
            "before spending twenty minutes of GPU on it."
        ),
        inputSchema={"type": "object", "properties": {
            "workflow": {"type": "string", "description":
                         "Template id from media_recipes, e.g. 'image.product'."},
            "inputs": {"type": "object", "description":
                       "Only the inputs that template declares. Anything else is a "
                       "refusal naming the field."},
            "version": {"type": "string", "description": "Pin a version; newest by default."},
        }, "required": ["workflow"]},
    ),
    Tool(
        name="media_render",
        description=(
            "Queue a render and return its run id. Returns immediately — the render "
            "happens on the engine, and the run survives a restart of Faustus, so "
            "poll it with media_status rather than waiting. A missing model or an "
            "input the template rejects is answered here, before anything is queued."
        ),
        inputSchema={"type": "object", "properties": {
            "workflow": {"type": "string"},
            "inputs": {"type": "object"},
            "version": {"type": "string"},
            "owner": {"type": "string"},
            "project_id": {"type": "string"},
            "session_id": {"type": "string"},
        }, "required": ["workflow"]},
    ),
    Tool(
        name="media_status",
        description=(
            "Ask the engine what happened to a render and write it down. When it has "
            "finished, this is also what collects the outputs into the artifact store "
            "with their provenance — recipe, version, seed, model and licence. Safe "
            "to call repeatedly and safe after a restart: it asks the engine rather "
            "than trusting the status on the row."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string"},
        }, "required": ["run_id"]},
    ),
    Tool(
        name="media_cancel",
        description=(
            "Stop a render and free the engine's queue. Does both halves — interrupts "
            "what is running AND removes what is only queued — because a cancel that "
            "leaves the job to start a moment later reads as a cancel that does not work."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string"},
        }, "required": ["run_id"]},
    ),
    Tool(
        name="workflow_validate",
        description=(
            "Check a workflow definition WITHOUT storing or running anything. Answers "
            "with the exact field that is wrong — the circle a cycle makes, the "
            "dependency that names no node, a retry on a node that sends email without "
            "`config.idempotent` — or with the workflow's fingerprint and which nodes "
            "would start. Pure."
        ),
        inputSchema={"type": "object", "properties": {
            "definition": {"type": "object", "description":
                           "id, version, title and nodes[]. Each node: id, type "
                           "(manual|schedule|webhook|skill|condition|wait|human_approval|"
                           "artifact_store|deliver), needs[], config{}, max_attempts, "
                           "continue_on_failure."},
        }, "required": ["definition"]},
    ),
    Tool(
        name="workflow_start",
        description=(
            "Store a workflow run and optionally take the first pass at it. Pass a "
            "`dedupe_key` for anything that could arrive twice (a webhook, a retried "
            "trigger): the same key returns the SAME run instead of starting a second "
            "one. The run keeps the definition it started with, so editing the workflow "
            "later does not change what this run does."
        ),
        inputSchema={"type": "object", "properties": {
            "definition": {"type": "object", "description": "The workflow definition."},
            "inputs": {"type": "object", "description":
                       "What this run was started with; readable from conditions as "
                       "`inputs.<name>`."},
            "dedupe_key": {"type": "string", "description":
                           "Trigger identity. The same key never starts a second run."},
            "owner": {"type": "string"},
            "project_id": {"type": "string"},
            "trigger": {"type": "string", "description": "manual|schedule|webhook|api"},
            "advance": {"type": "boolean", "description":
                        "Take the first pass immediately (default false)."},
        }, "required": ["definition"]},
    ),
    Tool(
        name="workflow_advance",
        description=(
            "Run everything in a workflow run that can run right now, then report. SAFE "
            "TO CALL TWICE: a node already claimed is read from its row, not done again "
            "— that is the guarantee this exists for. Stops and says what it is waiting "
            "on when a node needs a person or a time, and when something fails it names "
            "what never ran because of it."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string"},
            "max_nodes": {"type": "integer", "description":
                          "Stop after this many nodes in one pass (default 50)."},
        }, "required": ["run_id"]},
    ),
    Tool(
        name="workflow_status",
        description=(
            "Everything known about a workflow run: its status, every node with its "
            "attempt and reason, which nodes could run now and which are blocked, and "
            "the definition the run started with."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string"},
        }, "required": ["run_id"]},
    ),
    Tool(
        name="workflow_resume",
        description=(
            "Carry on from a paused node once its approval has been answered. This does "
            "NOT grant anything: the answer lives in the approval store and the gate "
            "node reads it, so resuming a card nobody decided simply pauses again on the "
            "same card. Granting is a human-only route on purpose."
        ),
        inputSchema={"type": "object", "properties": {
            "run_id": {"type": "string"},
            "node_id": {"type": "string", "description": "The paused node."},
        }, "required": ["run_id", "node_id"]},
    ),
]


@server.list_tools()
async def list_tools() -> List[Tool]:
    return TOOLS


def _text(s: str) -> List[TextContent]:
    return [TextContent(type="text", text=s)]


def _agent_message(args: Dict[str, Any]) -> str:
    """The `agent_message` tool: the mailbox between agents (src/agent_mailbox.py), through the API."""
    action = str(args.get("action") or ("send" if args.get("to") else "")).strip().lower()
    if action == "send":
        # Strict, like src/agent_mailbox.parse_urgent: bool("false") would be true and spend a wake.
        raw_urgent = args.get("urgent")
        if raw_urgent is None or isinstance(raw_urgent, bool):
            urgent = bool(raw_urgent)
        elif isinstance(raw_urgent, int) and raw_urgent in (0, 1):
            urgent = bool(raw_urgent)
        elif isinstance(raw_urgent, str) and raw_urgent.strip().lower() in ("true", "1", "yes", "false", "0", "no"):
            urgent = raw_urgent.strip().lower() in ("true", "1", "yes")
        else:
            return f"Refused (bad_urgent): urgent must be true or false (got {raw_urgent!r})."
        body = {"to": str(args.get("to") or "").strip(), "body": str(args.get("body") or ""),
                "urgent": urgent, "reply_to": str(args.get("reply_to") or ""),
                "sender": str(args.get("sender") or "mcp")}
        try:
            data = _request("POST", "/api/agent-mailbox/send", body)
        except FaustusHTTPError as e:
            # A refusal is an answer, not a crash: the reason is the point.
            if e.body.get("refused"):
                return f"Refused ({e.body.get('reason')}): {e.body.get('detail')}"
            raise
        msg, wake = data.get("message") or {}, data.get("wake") or {}
        wake_note = "woken: a turn was started on it" if wake.get("woken") else (
            f"not woken ({wake.get('reason')})" + (f": {wake['detail']}" if wake.get("detail") else ""))
        return (f"Message {msg.get('id')} sent to {msg.get('recipient')} (hop {msg.get('hops')} of 3, "
                f"{'urgent' if msg.get('urgent') else 'normal'}, {msg.get('state')}); {wake_note}.")
    sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
    if not sid:
        return "Error: give the session_id"
    if action in ("inbox", "outbox"):
        state = urllib.parse.quote(str(args.get("state") or ""), safe="")
        data = _request("GET", f"/api/agent-mailbox/{sid}/{action}?state={state}")
        rows = data.get("messages") or []
        lines = [f"- [{m['id']}] {m['sender'].get('label') or m['sender'].get('id')} -> {m['recipient']}"
                 f"{' URGENT' if m.get('urgent') else ''} hop {m.get('hops')} {m.get('state')}: {str(m.get('body'))[:300]}"
                 for m in rows]
        return (f"{action}: {data.get('waiting', 0)} waiting, {data.get('unread', 0)} unread\n"
                + ("\n".join(lines) or "No messages."))
    if action == "read":
        data = _request("POST", f"/api/agent-mailbox/{sid}/read", {})
        return f"{data.get('marked', 0)} message(s) marked as read."
    return "Error: action must be send, inbox, outbox or read"


@server.call_tool()
async def call_tool(name: str, arguments: Dict[str, Any]) -> List[TextContent]:
    args = arguments or {}
    try:
        if name == "objectives_list":
            project = await asyncio.to_thread(_resolve_project, str(args.get("project") or ""))
            path = f"/api/projects/{project.get('id')}/objectives"
            compact = await asyncio.to_thread(_toon, path)
            if compact:
                return _text(f"project {project.get('name')} ({project.get('id')})\n{compact}")
            data = await asyncio.to_thread(_request, "GET", path)
            return _text(render_objectives(project, data))
        if name == "objectives_apply":
            project = await asyncio.to_thread(_resolve_project, str(args.get("project") or ""))
            body = {"deltas": args.get("deltas") or []}
            result = await asyncio.to_thread(
                _request, "POST", f"/api/projects/{project.get('id')}/objectives/deltas", body)
            return _text(render_apply(result))
        if name == "session_usage":
            sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
            if not sid:
                return _text("Error: give the session_id")
            data = await asyncio.to_thread(_request, "GET", f"/api/session/{sid}/usage")
            return _text(render_session_usage(data))
        if name == "slot_cache":
            if str(args.get("action") or "status") == "clear":
                sid = str(args.get("session_id") or "").strip()
                suffix = f"?session_id={urllib.parse.quote(sid, safe='')}" if sid else ""
                done = await asyncio.to_thread(_request, "DELETE", f"/api/engines/slot-cache{suffix}")
                return _text(f"deleted {done.get('removed', 0)} saved slot(s), "
                             f"{(done.get('freed_bytes') or 0) / (1024 * 1024):.1f} MB freed")
            data = await asyncio.to_thread(_request, "GET", "/api/engines/slot-cache")
            return _text(render_slot_cache(data))
        if name == "memory_jobs":
            data = await asyncio.to_thread(_request, "GET", "/api/memory-engine/jobs")
            return _text(render_memory_jobs(data))
        if name == "run_spend":
            rid = urllib.parse.quote(str(args.get("run_id") or "").strip(), safe="")
            if not rid:
                return _text("Error: give the run_id")
            data = await asyncio.to_thread(_request, "GET", f"/api/runs/{rid}/spend")
            return _text(render_run_spend(data))
        if name == "model_hedge":
            action = str(args.get("action") or "status").strip().lower()
            if action == "set":
                body = {k: args[k] for k in ("enabled", "delay_s", "target", "delay_overrides",
                                             "reissue_max", "reissue_overrides") if k in args}
                data = await asyncio.to_thread(_request, "PATCH", "/api/model-hedge", body)
            else:
                limit = max(1, min(int(args.get("limit") or 20), 200))
                data = await asyncio.to_thread(_request, "GET", f"/api/model-hedge?limit={limit}")
            data = dict(data or {})
            data["targets"] = (data.get("targets") or [])[:40]
            return _text(json.dumps(data, ensure_ascii=False, indent=1))
        if name == "probe_backoff":
            action = str(args.get("action") or "status").strip().lower()
            if action == "clear":
                body = {k: str(args[k]) for k in ("url", "endpoint_id") if args.get(k)}
                data = await asyncio.to_thread(_request, "POST", "/api/model-endpoints/probe-backoff/clear", body)
            else:
                data = await asyncio.to_thread(_request, "GET", "/api/model-endpoints/probe-backoff")
            return _text(json.dumps(data, ensure_ascii=False, indent=1))
        if name == "turn_review":
            sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
            if not sid:
                return _text("Error: give the session_id")
            try:
                turns = max(1, min(int(args.get("turns") or 1), 10))
            except (TypeError, ValueError):
                turns = 1
            data = await asyncio.to_thread(_request, "GET", f"/api/session/{sid}/turn_review?turns={turns}")
            return _text(str((data or {}).get("markdown") or "No review."))
        if name == "run_report":
            view = str(args.get("view") or "").strip().lower()
            sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
            query = ""
            if args.get("run_id"):
                query += "&run_id=" + urllib.parse.quote(str(args["run_id"]), safe="")
            try:
                query += f"&turn={max(0, int(args.get('turn') or 0))}"
            except (TypeError, ValueError):
                pass
            if view == "effects":
                path = "/api/effects?" + ("unresolved=true" if args.get("unresolved") else "limit=50")
            elif view == "orphans":
                path = "/api/agent/orphans"
            elif view in ("ledger", "cost"):
                if not sid:
                    return _text("Error: give the session_id")
                path = f"/api/runs/{sid}/" + ("ledger" if view == "ledger" else "turn-cost") + "?" + query.lstrip("&")
            else:
                return _text("Error: view must be effects, ledger, cost or orphans")
            data = await asyncio.to_thread(_request, "GET", path)
            return _text(str((data or {}).get("text") or "Nothing recorded."))
        if name == "agent_message":
            return _text(await asyncio.to_thread(_agent_message, args))
        if name == "answer_versions":
            sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
            if not sid:
                return _text("Error: give the session_id")
            try:
                chars = max(80, min(int(args.get("chars") or 400), 4000))
            except (TypeError, ValueError):
                chars = 400
            data = await asyncio.to_thread(_request, "GET", f"/api/session/{sid}/alternatives")
            return _text(render_answer_versions((data or {}).get("alternatives") or {}, chars))
        if name == "session_events":
            sid = urllib.parse.quote(str(args.get("session_id") or "").strip(), safe="")
            if not sid:
                return _text("Error: give the session_id")
            raw = await asyncio.to_thread(_request, "GET", f"/api/session/{sid}/export?fmt=jsonl&record=false",
                                          None, _TIMEOUT, 1, True)
            return _text(filter_session_events(raw, args.get("types"), args.get("last")))
        if name == "model_server_check":
            url = str(args.get("url") or "").strip()
            if not url:
                data = await asyncio.to_thread(_request, "GET", "/api/engines/heal/status")
            else:
                data = await asyncio.to_thread(_request, "POST", "/api/engines/heal",
                                               {"url": url, "model": str(args.get("model") or "")}, 600)
            return _text(json.dumps(data, indent=2, ensure_ascii=False, default=str))
        if name == "models_fit":
            refresh = "true" if args.get("refresh") else "false"
            data = await asyncio.to_thread(_request, "GET", f"/api/models/fit?refresh={refresh}")
            return _text(render_models_fit(data))
        if name == "memory_pack":
            project = str(args.get("project") or "")
            if project:
                # A known project resolves to the folder the store scopes by;
                # anything else is passed through as a literal scope filter.
                try:
                    row = await asyncio.to_thread(_resolve_project, project)
                    project = str(row.get("workspace") or row.get("folder") or project)
                except RuntimeError:
                    pass
            query = urllib.parse.urlencode({"project": project,
                                            "query": str(args.get("query") or "")})
            # Always the human form: /pack answers with a PROSE block of rules
            # the worker would be given, not rows — TOON would fold its
            # newlines into one escaped line and cost more, not less.
            data = await asyncio.to_thread(_request, "GET", f"/api/memory-engine/pack?{query}")
            return _text(render_pack(data))
        if name == "contracts_backends":
            data = await asyncio.to_thread(_request, "GET", "/api/contracts/backends")
            return _text(render_backends(data))
        if name == "contracts_validate_skill":
            manifest = args.get("manifest")
            if not isinstance(manifest, dict) or not manifest:
                return _text("Error: give the manifest as an object")
            data = await asyncio.to_thread(
                _request, "POST", "/api/contracts/skill/validate", {"manifest": manifest})
            return _text(render_validation(data))
        if name == "contracts_plan_run":
            manifest = args.get("manifest")
            if not isinstance(manifest, dict) or not manifest:
                return _text("Error: give the manifest as an object")
            body = {"manifest": manifest,
                    "workspace": str(args.get("workspace") or ""),
                    "prefer": str(args.get("prefer") or "") or None,
                    "attended_ack": bool(args.get("attended_ack") or False)}
            data = await asyncio.to_thread(_request, "POST", "/api/contracts/skill/plan", body)
            return _text(render_plan(data))
        if name == "skills_capability_audit":
            workspace = urllib.parse.quote(str(args.get("workspace") or ""), safe="")
            data = await asyncio.to_thread(
                _request, "GET", f"/api/contracts/skills/audit?workspace={workspace}")
            return _text(render_skills_audit(data))
        if name == "faustus_research_incremental":
            sid = str(args.get("session_id") or args.get("id") or "").strip()
            if not sid:
                return _text("Error: give session_id (a saved research id)")
            action = str(args.get("action") or "plan").strip().lower()
            try:
                max_age = int(args.get("max_age_days") or 7)
            except (TypeError, ValueError):
                max_age = 7
            max_age = max(1, min(365, max_age))
            if action in ("plan", "freshness", "incremental", ""):
                data = await asyncio.to_thread(
                    _request, "GET",
                    f"/api/research/{urllib.parse.quote(sid, safe='')}/incremental"
                    f"?max_age_days={max_age}",
                )
                return _text(json.dumps(data, ensure_ascii=False)[:8000])
            if action == "refresh":
                body = {
                    "max_age_days": max_age,
                    "force": bool(args.get("force") or False),
                }
                if args.get("max_rounds") is not None:
                    try:
                        body["max_rounds"] = int(args["max_rounds"])
                    except (TypeError, ValueError):
                        pass
                data = await asyncio.to_thread(
                    _request, "POST",
                    f"/api/research/{urllib.parse.quote(sid, safe='')}/refresh",
                    body,
                )
                return _text(json.dumps(data, ensure_ascii=False)[:8000])
            return _text("Error: action must be plan or refresh")
        if name == "faustus_doctor":
            area = urllib.parse.quote(str(args.get("area") or ""), safe=",")
            verbose = "true" if args.get("verbose") else "false"
            data = await asyncio.to_thread(
                _request, "GET", f"/api/doctor?area={area}&verbose={verbose}")
            return _text(data.get("rendered") or json.dumps(data)[:4000])
        if name == "faustus_failure_sweep":
            try:
                days = int(args.get("days") or 1)
            except (TypeError, ValueError):
                days = 1
            publish = "1" if args.get("publish") else "0"
            q = [f"days={days}", f"publish={publish}"]
            cursor = str(args.get("cursor") or "").strip()
            if cursor:
                q.append("cursor=" + urllib.parse.quote(cursor, safe=""))
            data = await asyncio.to_thread(
                _request, "GET",
                f"/api/diagnostics/failure-sweep?{'&'.join(q)}")
            # Structured projection — complete valid JSON, never character-sliced.
            try:
                from src import failure_sweep as _fs
                try:
                    goff = int(args.get("group_offset") or 0)
                except (TypeError, ValueError):
                    goff = 0
                projected = _fs.project_for_mcp(data if isinstance(data, dict) else {},
                                                group_offset=goff)
            except Exception:  # noqa: BLE001
                projected = data if isinstance(data, dict) else {"error": "projection_failed"}
            return _text(json.dumps(projected, ensure_ascii=False))
        if name == "changeset_prove":
            job = str(args.get("job_id") or "").strip()
            if not job:
                return _text("Error: give the job_id")
            intent = urllib.parse.quote(str(args.get("intent") or "implement"), safe="")
            data = await asyncio.to_thread(
                _request, "GET", f"/api/changesets/from-dispatch/{job}?intent={intent}")
            return _text(render_changeset(data))
        if name == "changeset_check":
            body = {k: args.get(k) for k in
                    ("intent", "workspace", "checkpoint", "changes",
                     "verification", "claims", "commands", "title", "plan")
                    if args.get(k) is not None}
            if not body.get("intent"):
                return _text("Error: name the intent (explore|plan|implement|"
                             "review|fix) — it decides what evidence is owed")
            data = await asyncio.to_thread(_request, "POST",
                                           "/api/changesets/build", body)
            return _text(render_changeset(data))
        if name == "media_recipes":
            data = await asyncio.to_thread(_request, "GET", "/api/media/workflows")
            engine = await asyncio.to_thread(_request, "GET", "/api/media/engine")
            return _text(render_media_recipes(data, engine))
        if name == "media_plan":
            body = {"workflow": str(args.get("workflow") or ""),
                    "inputs": args.get("inputs") or {},
                    "version": str(args.get("version") or "")}
            if not body["workflow"]:
                return _text("Error: name the template, from media_recipes")
            data = await asyncio.to_thread(_request, "POST", "/api/media/plan", body)
            return _text(render_media_plan(data))
        if name == "media_render":
            body = {"workflow": str(args.get("workflow") or ""),
                    "inputs": args.get("inputs") or {},
                    "version": str(args.get("version") or ""),
                    "owner": str(args.get("owner") or ""),
                    "project_id": str(args.get("project_id") or ""),
                    "session_id": str(args.get("session_id") or "")}
            if not body["workflow"]:
                return _text("Error: name the template, from media_recipes")
            data = await asyncio.to_thread(_request, "POST", "/api/media/runs", body)
            return _text(render_media_run(data))
        if name == "media_status":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                return _text("Error: give the run_id")
            data = await asyncio.to_thread(
                _request, "POST", f"/api/media/runs/{run_id}/poll", {})
            return _text(render_media_run(data))
        if name == "media_cancel":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                return _text("Error: give the run_id")
            data = await asyncio.to_thread(
                _request, "POST", f"/api/media/runs/{run_id}/cancel", {})
            return _text(render_media_run(data))
        if name == "workflow_validate":
            definition = args.get("definition")
            if not isinstance(definition, dict) or not definition:
                return _text("Error: give the workflow definition as an object")
            data = await asyncio.to_thread(
                _request, "POST", "/api/workflows/validate", {"definition": definition})
            return _text(render_workflow_validation(data))
        if name == "workflow_start":
            definition = args.get("definition")
            if not isinstance(definition, dict) or not definition:
                return _text("Error: give the workflow definition as an object")
            body = {"definition": definition,
                    "inputs": args.get("inputs") or {},
                    "dedupe_key": str(args.get("dedupe_key") or ""),
                    "owner": str(args.get("owner") or ""),
                    "project_id": str(args.get("project_id") or ""),
                    "trigger": str(args.get("trigger") or "manual"),
                    "advance": bool(args.get("advance") or False)}
            data = await asyncio.to_thread(_request, "POST", "/api/workflows/runs", body)
            head = (f"{data.get('run_id')} · created"
                    if data.get("created")
                    else f"{data.get('run_id')} · {data.get('reason')} "
                         f"(the same trigger, not a second run)")
            if data.get("result"):
                return _text(head + "\n" + render_workflow_run(data["result"]))
            return _text(head)
        if name == "workflow_advance":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                return _text("Error: give the run_id")
            body = {"max_nodes": int(args.get("max_nodes") or 50)}
            data = await asyncio.to_thread(
                _request, "POST", f"/api/workflows/runs/{run_id}/advance", body)
            return _text(render_workflow_run(data))
        if name == "workflow_status":
            run_id = str(args.get("run_id") or "").strip()
            if not run_id:
                return _text("Error: give the run_id")
            data = await asyncio.to_thread(
                _request, "GET", f"/api/workflows/runs/{run_id}")
            return _text(render_workflow_state(data))
        if name == "workflow_resume":
            run_id = str(args.get("run_id") or "").strip()
            node_id = str(args.get("node_id") or "").strip()
            if not run_id or not node_id:
                return _text("Error: give both the run_id and the paused node_id")
            data = await asyncio.to_thread(
                _request, "POST", f"/api/workflows/runs/{run_id}/resume/{node_id}", {})
            return _text(render_workflow_run(data))
        if name == "shell_command":
            payload = {key: args[key] for key in ("command", "session_id", "workspace", "project_id", "autonomy_preset") if key in args}
            data = await asyncio.to_thread(_request, "POST", "/api/shell/command", payload)
            return _text(json.dumps(data, ensure_ascii=False))
        if name == "guard_explain":
            command = str(args.get("command") or "")
            if not command.strip():
                return _text("Error: give the exact command to classify")
            quoted = urllib.parse.quote(command, safe="")
            path = f"/api/command-guard/explain?command={quoted}"
            compact = await asyncio.to_thread(_toon, path)
            if compact:
                return _text(compact)
            data = await asyncio.to_thread(_request, "GET", path)
            lines = [
                f"tier: {data.get('tier')} · rule: {data.get('rule_id') or '-'} · mode: {data.get('mode')}",
                f"command: {data.get('command_head')}",
            ]
            if data.get("matched"):
                lines.append(f"matched: {data['matched']}")
            if data.get("allowlisted"):
                entry = data["allowlisted"]
                lines.append(
                    f"allowlisted: {entry.get('kind')} {entry.get('pattern')!r}"
                    + (f" (reason: {entry.get('reason')})" if entry.get("reason") else "")
                )
            if data.get("fail_open"):
                lines.append("NOTE: classification hit its budget — fail-open verdict")
            for step in data.get("trace") or []:
                lines.append("  " + str(step)[:200])
            lines.append(f"rules tested: {data.get('rules_tested')} · packs: {', '.join(data.get('packs') or [])}")
            return _text("\n".join(lines))
        if name == "dispatch_workers":
            body = {k: v for k, v in args.items() if v is not None}
            try:
                job = await asyncio.to_thread(_request, "POST", "/api/dispatch", body)
            except FaustusHTTPError as err:
                if err.code == 429 and err.body.get("status") == "request_paused":
                    return _text("request_paused - " + str(err.body.get("text") or err.body.get("reason") or ""))
                if err.code == 429 and (err.body.get("budget_paused") or err.body.get("breaker_open")):
                    return _text(render_paused(err.body))
                if err.code == 422 and err.body.get("status") == "needs_detail":
                    return _text("job NOT started - " + render_lint(err.body))
                raise
            return _text(render(job) + "\n(call workers_wait with this job_id)")
        if name == "workers_lint":
            body = {k: v for k, v in args.items() if v is not None}
            data = await asyncio.to_thread(_request, "POST", "/api/dispatch/lint", body)
            return _text(render_lint(data))
        if name == "stalled_requests":
            action, entry = str(args.get("action") or "list"), urllib.parse.quote(str(args.get("id") or "").strip(), safe="")
            if action in ("try", "forget") and not entry:
                return _text("id is required (see action=list)")
            if action == "try":
                done = await asyncio.to_thread(_request, "POST", f"/api/stalled/{entry}/try?lang=en", {})
                return _text(f"{done.get('who')}: {done.get('outcome')} - {done.get('reason')}")
            if action == "forget":
                await asyncio.to_thread(_request, "DELETE", f"/api/stalled/{entry}")
                return _text("forgotten: it runs again and the count starts from zero")
            data = await asyncio.to_thread(_request, "GET", "/api/stalled?lang=en")
            return _text(render_stalled(data))
        if name == "budget_period":
            data = await asyncio.to_thread(_request, "GET", "/api/budget/period")
            return _text(render_period_budget(data))
        if name == "workers_caches":
            query = urllib.parse.urlencode({k: str(args.get(k) or "").strip()
                                            for k in ("session_id", "parent_session_id", "kind")
                                            if str(args.get(k) or "").strip()})
            data = await asyncio.to_thread(_request, "GET", "/api/agents/worker-caches" + (f"?{query}" if query else ""))
            return _text(render_worker_caches(data))
        if name == "design_canvas_history":
            cid = urllib.parse.quote(str(args.get("canvas_id") or "").strip(), safe="")
            if not cid:
                pid = urllib.parse.quote(str(args.get("project_id") or "").strip(), safe="")
                rows = (await asyncio.to_thread(_request, "GET", f"/api/design-canvas?project_id={pid}")).get("canvases") or []
                return _text("\n".join(f"{r.get('id')} · {r.get('name')} · v{r.get('latest')} · "
                                       f"{r.get('decisions')} decision(s)" for r in rows) or "no design canvas filed yet")
            data = await asyncio.to_thread(_request, "GET", f"/api/design-canvas/{cid}")
            lines = [f"{data.get('name')} ({data.get('id')})"]
            lines += [f"v{v.get('version')} · {v.get('author')} · {v.get('summary')}" for v in data.get("versions") or []]
            lines += [f"decision v{d.get('version')} ({d.get('author')}): {d.get('decision')}"
                      + (f" — why: {d['why']}" if d.get("why") else "") for d in data.get("decisions") or []]
            return _text("\n".join(lines))
        if name == "design_canvas_diff":
            cid = urllib.parse.quote(str(args.get("canvas_id") or "").strip(), safe="")
            query = urllib.parse.urlencode({("from" if k == "from_version" else "to"): int(args[k])
                                            for k in ("from_version", "to_version") if args.get(k) not in (None, "")})
            data = await asyncio.to_thread(_request, "GET", f"/api/design-canvas/{cid}/diff" + (f"?{query}" if query else ""))
            return _text(str(data.get("text") or json.dumps(data.get("counts"))))
        if name == "design_canvas_decide":
            cid = urllib.parse.quote(str(args.get("canvas_id") or "").strip(), safe="")
            body = {k: args[k] for k in ("decision", "why", "author", "version") if args.get(k) not in (None, "")}
            body.setdefault("author", "agent")
            entry = await asyncio.to_thread(_request, "POST", f"/api/design-canvas/{cid}/decisions", body)
            return _text(f"logged on v{entry.get('version')}: {entry.get('decision')}"
                         + (f" — why: {entry['why']}" if entry.get("why") else ""))
        if name == "workers_cache_clear":
            body = {k: args[k] for k in ("session_id", "root", "all", "force", "forget") if args.get(k)}
            data = await asyncio.to_thread(_request, "POST", "/api/agents/worker-caches/clear", body)
            lines = [f"freed {(data.get('freed_bytes') or 0) / (1024 * 1024):.1f} MB in "
                     f"{len(data.get('cleared') or [])} worker cache folder(s)"]
            lines += [f"- cleared {c.get('name')} ({c.get('root')})" for c in data.get("cleared") or []]
            lines += [f"- skipped {s.get('root')}: {s.get('reason')}" for s in data.get("skipped") or []]
            return _text("\n".join(lines))
        job_id = str(args.get("job_id") or "").strip()
        if name == "workers_wait":
            t = min(_MAX_WAIT, max(5.0, float(args.get("timeout_s") or 300)))
            job = await asyncio.to_thread(_request, "GET", f"/api/dispatch/{job_id}/wait?timeout={int(t)}", None, t + 15)
            return _text(render(job))
        if name == "workers_status":
            compact = await asyncio.to_thread(_toon, f"/api/dispatch/{job_id}")
            if compact:
                return _text(compact)
            return _text(render(await asyncio.to_thread(_request, "GET", f"/api/dispatch/{job_id}")))
        if name == "workers_wait_for":
            t = min(_MAX_WAIT, max(5.0, float(args.get("timeout_s") or 300)))
            condition = str(args.get("condition") or "done").strip() or "done"
            path = (f"/api/dispatch/{job_id}/wait?timeout={int(t)}"
                    f"&condition={urllib.parse.quote(condition, safe='')}")
            answer = await asyncio.to_thread(_request, "GET", path, None, t + 15)
            return _text(render_wait_for(answer))
        if name == "workers_events":
            # Not the robot-mode body: this render is a deliberate TAIL (the
            # last 80 of up to 400 events, 300 chars each). Passing the
            # endpoint's answer through would hand the coordinator five times
            # the events untruncated — the opposite of the point.
            data = await asyncio.to_thread(_request, "GET", f"/api/dispatch/{job_id}/events?states=1")
            evs = data.get("events") or []
            lines = [f"job {data.get('id')} · {data.get('status')} · {len(evs)} events"]
            lines.extend(render_states(data.get("states")))
            for ev in evs[-80:]:
                lines.append("  " + json.dumps(ev, ensure_ascii=False)[:300])
            return _text("\n".join(lines))
        if name == "workers_cancel":
            data = await asyncio.to_thread(_request, "POST", f"/api/dispatch/{job_id}/cancel", {})
            return _text(f"job {data.get('id')}: {'cancelled' if data.get('cancelled') else 'was not running'} ({data.get('status')})")
        if name == "workers_guide":
            data = await asyncio.to_thread(_request, "GET", "/api/dispatch/guide")
            return _text(str(data.get("guide") or ""))
        if name == "todo_assign_agent":
            todo = urllib.parse.quote(str(args.get("todo_id") or ""), safe="")
            if not todo:
                return _text("Error: todo_id is required")
            payload = {"mode": "agent"}
            for key in ("project_id", "autonomy_preset", "model"):
                if args.get(key):
                    payload[key] = str(args[key])
            data = await asyncio.to_thread(_request, "POST", f"/api/todos/{todo}/assign-agent", payload)
            run = data.get("run") or {}
            if args.get("wait"):
                deadline = time.time() + _MAX_WAIT
                while run.get("status") == "running" and time.time() < deadline:
                    await asyncio.sleep(3)
                    run = (await asyncio.to_thread(_request, "GET", f"/api/todos/{todo}/agent")).get("run") or run
            lines = [f"todo {args.get('todo_id')} · {run.get('status')}"
                     + (" · already running" if run.get("already_running") else ""),
                     f"session {run.get('session_id')} · autonomy {run.get('autonomy_preset')}"
                     + (" (tightened from the request)" if run.get("autonomy_clamped") else "")]
            if run.get("summary"):
                lines.append(str(run["summary"])[:1500])
            if run.get("error"):
                lines.append(f"error: {run['error']}")
            return _text("\n".join(lines))
        if name == "workers_list":
            data = await asyncio.to_thread(_request, "GET", f"/api/dispatch?limit={int(args.get('limit') or 20)}")
            rows = data.get("jobs") or []
            if not rows:
                return _text("no dispatched jobs yet")
            return _text("\n".join(f"{j.get('id')} · {j.get('status')} · {j.get('title')}" for j in rows))
        return _text(f"unknown tool: {name}")
    except Exception as e:  # noqa: BLE001 — the coordinator needs the reason, not a stack
        return _text(f"Error: {e}")


async def main() -> None:
    # The guard goes up INSIDE stdio_server(): that context manager wraps the
    # real sys.stdout.buffer when it is entered, so the protocol keeps the
    # handle and everything else is diverted to stderr.
    async with stdio_server() as (read_stream, write_stream):
        with stdout_guard():
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(main())
