"""ADP-08/ADP-09 — agent tools over `src.desktop_semantics`.

Three tools, alongside the coordinate-based ones in `desktop_tools.py`:

    desktop_snapshot   read the control tree of the active window (READ)
    desktop_find        search an already-taken snapshot for a control (READ)
    desktop_act         invoke/select/set_value/scroll/focus a control by ref (CONTROL)

`desktop_snapshot`/`desktop_find` never touch the desktop — `desktop_find`
does not even take a new snapshot, it searches one already returned this
turn — and stay on the normal approval gate the read desktop_* tools use
(`READ_PRIVATE`, `src/tool_capabilities.py`). `desktop_act` executes a real
action and carries `EXTERNAL_SIDE_EFFECT`, the same class as
`desktop_click`/`desktop_type` — the normal human-approval gate applies to
every call. It is NOT folded into `tool_capabilities.ALWAYS_APPROVE_TOOLS`
(the "ask on literally every call, even within one already-approved task"
set the five coordinate tools use): a neighbouring test file locks that
frozenset down to exactly those five names (see the comment above
`ALWAYS_APPROVE_TOOLS` in `tool_capabilities.py`). `desktop_act` instead
refuses itself outright when `desktop_control_mode=off` (checked directly
below) — the same end state, minus the tool-preflight pruning and
ask-every-call behaviour those five get automatically.

Every handler has the same `ask_user` shape as `desktop_tools.DesktopTool`
(`async execute(content, ctx) -> (desc, result)`) and never raises.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Tuple

from src import desktop_semantics as ds
from src.desktop_semantics import model_profile
from src.tool_capabilities import desktop_control_mode

from .desktop_tools import (
    DesktopError,
    WindowsBackend,
    _error,
    _parse_args,
    _screen_hash,
    get_backend,
    prefer_app_windows,
)

logger = logging.getLogger(__name__)

SEMANTIC_TOOLS = frozenset({"desktop_snapshot", "desktop_find", "desktop_act"})
_ACT_OPS = frozenset({"invoke", "select", "set_value", "scroll", "focus"})
_MAX_FIND_LIMIT = 100
_DEFAULT_FIND_LIMIT = 20
_MAX_TIMEOUT = 30.0


def _session_id(ctx: Any) -> str:
    return str((ctx or {}).get("session_id") or "")


def _semantic_error(tool: str, exc: ds.SemanticError) -> Tuple[str, Dict[str, Any]]:
    result = {"error": f"{tool}: {exc.message}", "exit_code": 1, "error_class": exc.code}
    if isinstance(exc, ds.AmbiguousTargetError):
        result["candidates"] = list(exc.candidates)
    return f"{tool}: failed", result


def _window_identity(backend: Any, title: str) -> Dict[str, Any]:
    """The window whose title contains ``title``, as the identity a background snapshot is bound to."""
    matches = [w for w in backend.list_windows() if title.lower() in str(w.get("title") or "").lower()]
    if not matches:
        raise DesktopError(f"no visible window title contains {title!r}; see desktop_list_windows")
    if len(matches) > 1:
        exact = [w for w in matches if str(w.get("title") or "").lower() == title.lower()]
        matches = exact or prefer_app_windows(matches)
    if len(matches) > 1:
        listing = "; ".join(repr(w["title"]) for w in matches[:8])
        raise DesktopError(f"{len(matches)} windows match {title!r}: {listing}. Give the full title of one.")
    if not all(matches[0].get(key) for key in ("hwnd", "pid", "create_time")):
        raise DesktopError(f"{matches[0]['title']!r} cannot be read in the background; use desktop_focus_window first")
    return {key: matches[0][key] for key in ("hwnd", "pid", "create_time")}


def _element_summary(el) -> Dict[str, Any]:
    return {
        "role": el.role,
        "name": el.name,
        "automation_id": el.automation_id,
        "enabled": el.enabled,
        "value": el.value,
    }


class DesktopSnapshotTool:
    """`desktop_snapshot`: a bounded, structured read of the active
    window's control tree — the ADP-08 alternative to guessing pixels from
    a screenshot. Returns one `ref` per control, scoped to this session's
    current generation (see `src/desktop_semantics/contracts.py`)."""

    async def execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        try:
            return await self._execute(content, ctx)
        except DesktopError as exc:
            return _error("desktop_snapshot", str(exc))
        except ds.SemanticError as exc:
            return _semantic_error("desktop_snapshot", exc)
        except Exception as exc:  # noqa: BLE001 - tools never raise
            logger.warning("desktop_snapshot failed: %s", exc, exc_info=True)
            return _error("desktop_snapshot", f"{type(exc).__name__}: {exc}")

    async def _execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        args = _parse_args(content)
        session = _session_id(ctx)
        backend = get_backend()
        ok, reason = backend.available()
        if not ok:
            raise DesktopError(reason)
        if isinstance(backend, WindowsBackend):
            from src.desktop_control_session import ensure_indicator

            await ensure_indicator()
        semantic = backend.semantic()
        if semantic is None:
            raise DesktopError(
                "no semantic desktop backend on this platform yet (Windows UIA only); "
                "use desktop_screenshot + desktop_click/desktop_type instead"
            )
        avail, why = semantic.available()
        if not avail:
            raise DesktopError(why)

        depth = args.get("depth")
        max_elements = args.get("max_elements")
        kwargs: Dict[str, Any] = {}
        target_window = args.get("target_window")
        title = str(args.get("window") or "").strip()
        if target_window is None and title:
            target_window = _window_identity(backend, title)
        if target_window is not None:
            if not isinstance(backend, WindowsBackend):
                raise DesktopError("target_window is currently supported only by Windows UIA")
            if not isinstance(target_window, dict) or not all(
                key in target_window for key in ("hwnd", "pid", "create_time")
            ):
                raise DesktopError("target_window requires hwnd, pid, and create_time from desktop_list_windows")
            kwargs["target_window"] = {
                "hwnd": int(target_window["hwnd"]),
                "pid": int(target_window["pid"]),
                "create_time": float(target_window["create_time"]),
            }
        if depth is not None:
            kwargs["depth"] = int(depth)
        if max_elements is not None:
            kwargs["max_elements"] = int(max_elements)
        raw = semantic.snapshot(session_id=session, **kwargs)
        snap = ds.take_snapshot(session, raw)

        elements = [
            {"ref": snap.ref(el.n), **_element_summary(el)} for el in snap.elements
        ]
        lines = [
            f"Snapshot of {snap.app or 'the active app'} / {snap.window or 'active window'}: "
            f"{len(elements)} element(s){' (truncated)' if snap.truncated else ''}."
        ]
        if snap.truncated:
            lines.append("The tree was cut by depth/size limits; narrow the window or ask for more.")
        if snap.target_window is not None:
            lines.append("Read in the background: desktop_act on these refs leaves the person's window and pointer alone.")
        profile = model_profile.active_profile()
        if profile.guidance:
            lines.append(profile.guidance)
        return f"desktop_snapshot: {snap.window or snap.app or 'window'}", {
            "output": "\n".join(lines),
            "exit_code": 0,
            "snapshot_id": snap.snapshot_id,
            "generation": snap.generation,
            "app": snap.app,
            "window": snap.window,
            "target_window": snap.target_window,
            "truncated": snap.truncated,
            "elements": elements,
        }


class DesktopFindTool:
    """`desktop_find`: search an ALREADY-TAKEN `desktop_snapshot` for
    controls matching `query` (and optionally `role`) — no new capture, pure
    read over data this turn already has, the same shape as ADP-29's
    `browser_view.subtree`/`search` over a browser snapshot."""

    async def execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        try:
            return await self._execute(content, ctx)
        except DesktopError as exc:
            return _error("desktop_find", str(exc))
        except ds.SemanticError as exc:
            return _semantic_error("desktop_find", exc)
        except Exception as exc:  # noqa: BLE001 - tools never raise
            logger.warning("desktop_find failed: %s", exc, exc_info=True)
            return _error("desktop_find", f"{type(exc).__name__}: {exc}")

    async def _execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        args = _parse_args(content)
        session = _session_id(ctx)
        query = str(args.get("query") or args.get("_raw") or "").strip().lower()
        role_filter = str(args.get("role") or "").strip().lower()
        try:
            limit = int(args.get("limit") or _DEFAULT_FIND_LIMIT)
        except (TypeError, ValueError):
            raise DesktopError("`limit` must be a number") from None
        limit = max(1, min(limit, _MAX_FIND_LIMIT))

        snapshot_id = str(args.get("snapshot_id") or "").strip()
        if snapshot_id:
            snap = ds.get_snapshot(session, snapshot_id)
        else:
            snap = ds.latest_snapshot(session)
        if snap is None:
            raise DesktopError(
                "no desktop_snapshot on record for this session yet — call desktop_snapshot first"
            )

        def matches(el) -> bool:
            if role_filter and el.role.lower() != role_filter:
                return False
            if not query:
                return True
            haystack = f"{el.role} {el.name} {el.automation_id}".lower()
            return query in haystack

        found = [el for el in snap.elements if matches(el)]
        truncated_results = len(found) > limit
        found = found[:limit]
        elements = [{"ref": snap.ref(el.n), **_element_summary(el)} for el in found]
        return f"desktop_find: {len(elements)} match(es)", {
            "output": f"{len(elements)} matching control(s) in {snap.window or snap.app or 'the snapshot'}"
                       + (" (more matched than the limit — narrow the query)" if truncated_results else "") + ".",
            "exit_code": 0,
            "snapshot_id": snap.snapshot_id,
            "generation": snap.generation,
            "truncated_results": truncated_results,
            "elements": elements,
        }


class DesktopActTool:
    """`desktop_act`: re-resolve `ref` against a fresh snapshot, check an
    optional `precondition`, and run `op` — `invoke` (click/press),
    `select`, `set_value`, `scroll`, or `focus`. Returns an `ActionResult`
    whose `delivery`/`verified` are kept separate (see
    `src/desktop_semantics/contracts.py`); `delivery="unknown"` (a timeout)
    is reported as-is and NEVER retried by this tool."""

    async def execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        try:
            return await self._execute(content, ctx)
        except DesktopError as exc:
            return _error("desktop_act", str(exc))
        except ds.SemanticError as exc:
            return _semantic_error("desktop_act", exc)
        except Exception as exc:  # noqa: BLE001 - tools never raise
            logger.warning("desktop_act failed: %s", exc, exc_info=True)
            return _error("desktop_act", f"{type(exc).__name__}: {exc}")

    async def _execute(self, content: Any, ctx: dict) -> Tuple[str, Dict[str, Any]]:
        args = _parse_args(content)
        if desktop_control_mode() == "off":
            raise DesktopError(
                "desktop control is disabled (setting desktop_control_mode=off). "
                "Do not call desktop input tools again in this turn."
            )
        session = _session_id(ctx)
        ref = str(args.get("ref") or "").strip()
        if not ref:
            raise DesktopError("missing `ref` (from a prior desktop_snapshot/desktop_find)")
        op = str(args.get("op") or "").strip().lower()
        if op not in _ACT_OPS:
            raise DesktopError(f"`op` must be one of {sorted(_ACT_OPS)}; got {op!r}")
        precondition = args.get("precondition")
        if precondition is not None and not isinstance(precondition, dict):
            raise DesktopError("`precondition` must be an object of {attribute: expected_value}")
        try:
            timeout = float(args.get("timeout") or 5.0)
        except (TypeError, ValueError):
            raise DesktopError("`timeout` must be a number of seconds") from None
        timeout = max(0.1, min(timeout, _MAX_TIMEOUT))
        params: Dict[str, Any] = {}
        if "value" in args:
            params["value"] = args.get("value")
        if "direction" in args:
            params["direction"] = args.get("direction")
        if "amount" in args:
            params["amount"] = args.get("amount")

        backend = get_backend()
        ok, reason = backend.available()
        if not ok:
            raise DesktopError(reason)

        # CMP-10: which CHANNEL this action actually travels through, decided
        # per target rather than assumed — see `src/desktop_semantics/channel.py`.
        # `desktop_act` only ever offers `native_a11y` (its whole reason to
        # exist) or, when that is unavailable, an explicit refusal pointing the
        # caller at the coordinate-based tools (`channel=pixels`) instead of
        # silently degrading. A fallback that would have changed the risk
        # category is made VISIBLE (an evidence entry with
        # `channel_fallback: true`) and invalidates any ref this session is
        # still holding, since pixel actions bypass the ref system entirely.
        from src.desktop_semantics import channel as ds_channel

        semantic_probe = backend.semantic() if hasattr(backend, "semantic") else None
        native_a11y_ok = False
        if semantic_probe is not None:
            native_a11y_ok, _native_why = semantic_probe.available()
        channel_decision = ds_channel.choose_channel(
            {"kind": "desktop"},
            capabilities={"native_a11y": native_a11y_ok, "pixels": True},
            policy={"desktop_control_mode": desktop_control_mode()},
        )
        if channel_decision.requires_visible_fallback:
            ds_channel.record_fallback(
                session, channel_decision, target={"kind": "desktop", "ref": ref, "op": op}
            )
            ds.invalidate_generation(session)
        if channel_decision.channel != "native_a11y":
            message = (
                "desktop_act needs the semantic (native_a11y) channel and it is not "
                f"available right now ({channel_decision.reason}); use desktop_screenshot + "
                "desktop_click/desktop_type (the pixels channel) for this action instead"
            )
            # Not `raise DesktopError(...)`: the caller still benefits from
            # seeing WHICH channel this call landed on, same as a successful
            # call does below — `_error()`'s fixed shape has no room for it.
            return "desktop_act: failed", {
                "error": f"desktop_act: {message}",
                "exit_code": 1,
                "channel": channel_decision.channel,
            }

        if isinstance(backend, WindowsBackend):
            from src.desktop_control_session import ensure_indicator

            await ensure_indicator()

        from src.desktop_control_session import audit_enabled

        audit_active = audit_enabled(session)
        before_hash = _screen_hash(backend) if audit_active else ""

        element, result = ds.act(
            session_id=session, ref=ref, op=op, backend=backend,
            params=params, precondition=precondition, timeout=timeout,
        )

        after_hash = _screen_hash(backend) if audit_active else ""
        from src.desktop_semantics import evidence

        evidence.record(
            session, ref=ref, op=op, element=element, result=result,
            before_hash=before_hash, after_hash=after_hash,
        )

        summary = (
            f"{op} on {element.role} {element.name!r}: delivery={result.delivery}"
            + (", verified" if result.verified else "")
        )
        return f"desktop_act: {summary}", {
            "output": summary + ". Take a new desktop_snapshot (or desktop_screenshot) to see the effect.",
            "exit_code": 0,
            "target": _element_summary(element),
            "channel": channel_decision.channel,
            "delivery": result.delivery,
            "observed_after": result.observed_after,
            "verified": result.verified,
        }


DESKTOP_SEMANTIC_TOOL_HANDLERS = {
    "desktop_snapshot": DesktopSnapshotTool().execute,
    "desktop_find": DesktopFindTool().execute,
    "desktop_act": DesktopActTool().execute,
}
