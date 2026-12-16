"""ADP-09 — optional Windows UI Automation backend, over `pywinauto` (BSD-3).

Nothing here is imported at module load time except the standard library:
`pywinauto` (and everything COM-related it drags in) is imported LAZILY,
inside methods, so:

  * this module — and the whole `src.desktop_semantics` package, which
    imports it only from inside `DesktopBackend.semantic()` — stays
    importable on Linux/macOS and on a Windows host without `pywinauto`
    installed;
  * `available()` is the single, cheap, always-safe way to find out whether
    real UIA control is possible right now, mirroring
    `desktop_tools.DesktopBackend.available()`.

This backend NEVER elevates privileges and never claims universal app
compatibility (ADP-09's own limits): a control UIA cannot see (a custom-drawn
canvas, some game engines) simply does not appear in the snapshot — the
model falls back to the coordinate-based `desktop_click`/`desktop_type`
tools for those, same as today.

Physical Windows verification covers a synthetic offscreen no-activate
window and writable standard Edit control. It does not establish support for
every UI Automation provider or application.
"""
from __future__ import annotations

import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

_OPS = ("invoke", "select", "set_value", "scroll", "focus")

_SCROLL_AMOUNT = {"page": (0, 3), "line": (1, 4)}  # (decrement, increment) of ScrollAmount
_NO_SCROLL = 2


def _in_com_thread(work: Callable[[], Any], timeout: float) -> Any:
    """Run a UIA call on a thread of its own and stop waiting after ``timeout``.

    A button that opens a modal dialog keeps `Invoke` waiting until the dialog closes: without this the whole turn
    would hang on it. Late is `TimeoutError`, which the callers report as delivery "unknown", never as a failure."""
    box: Dict[str, Any] = {}

    def run() -> None:
        uninit = None
        try:
            try:
                import comtypes
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                uninit = comtypes.CoUninitialize
            except Exception:  # noqa: BLE001 - already initialised, or no comtypes in a test
                uninit = None
            box["value"] = work()
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            box["error"] = exc
        finally:
            if uninit is not None:
                try:
                    uninit()
                except Exception:  # noqa: BLE001
                    pass

    thread = threading.Thread(target=run, name="uia-action", daemon=True)
    thread.start()
    thread.join(max(0.05, float(timeout)))
    if thread.is_alive():
        raise TimeoutError("the control did not answer in time")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class _Patterns:
    """The UIA patterns of one control (`iface_*` of pywinauto's wrapper). Its `click` and `select` helpers are not
    used: they fall back to the real mouse."""

    _IFACE = {"invoke": "iface_invoke", "value": "iface_value", "scroll": "iface_scroll",
              "expand": "iface_expand_collapse", "selection_item": "iface_selection_item", "toggle": "iface_toggle"}

    def __init__(self, control: Any):
        self.control = control

    def get(self, name: str) -> Any:
        try:
            if name == "legacy":  # the only one the wrapper has no attribute for
                from pywinauto import uia_defines
                return uia_defines.get_elem_interface(self.control.element_info.element, "LegacyIAccessible")
            return getattr(self.control, self._IFACE[name], None)
        except Exception:  # noqa: BLE001 - pywinauto raises NoPatternInterfaceError for a pattern it lacks
            return None


def press(control: Any) -> Optional[str]:
    """Do what a click on ``control`` would do, through its accessibility patterns. Returns the pattern used, or None
    when it offers none: nothing has been done in that case."""
    patterns = _Patterns(control)
    invoke = patterns.get("invoke")
    if invoke is not None:
        invoke.Invoke()
        return "invoke"
    toggle = patterns.get("toggle")
    if toggle is not None:
        toggle.Toggle()
        return "toggle"
    item = patterns.get("selection_item")
    if item is not None:
        item.Select()
        return "select"
    expand = patterns.get("expand")
    if expand is not None and int(getattr(expand, "CurrentExpandCollapseState", 3)) != 3:  # 3 = leaf
        if int(expand.CurrentExpandCollapseState) == 1:
            expand.Collapse()
        else:
            expand.Expand()
        return "expand"
    legacy = patterns.get("legacy")
    if legacy is not None and str(getattr(legacy, "CurrentDefaultAction", "") or "").strip():
        legacy.DoDefaultAction()
        return "default_action"
    return None


def _scroll(control: Any, direction: str, amount: str) -> Optional[str]:
    """Scroll ``control`` or the nearest scrollable one above it, through ScrollPattern."""
    current = control
    for _ in range(12):
        pattern = _Patterns(current).get("scroll")
        if pattern is not None:
            down = direction in ("down", "right")
            step = _SCROLL_AMOUNT.get(amount, _SCROLL_AMOUNT["page"])[1 if down else 0]
            horizontal = direction in ("left", "right")
            pattern.Scroll(step if horizontal else _NO_SCROLL, _NO_SCROLL if horizontal else step)
            return "scroll"
        try:
            current = current.parent()
        except Exception:  # noqa: BLE001
            return None
        if current is None:
            return None
    return None


def _select_value(control: Any, value: Any) -> Optional[str]:
    """Select ``control`` itself, or the item called ``value`` inside a list or combo box."""
    wanted = str(value or "").strip().lower()
    if not wanted:
        item = _Patterns(control).get("selection_item")
        if item is None:
            return None
        item.Select()
        return "select"
    expand = _Patterns(control).get("expand")
    opened = False
    if expand is not None and int(getattr(expand, "CurrentExpandCollapseState", 3)) == 0:
        expand.Expand()  # a combo box has no items until it opens
        opened = True
    try:
        stack = [control]
        for _ in range(2000):
            if not stack:
                break
            node = stack.pop(0)
            if str(getattr(node.element_info, "name", "") or "").strip().lower() == wanted:
                item = _Patterns(node).get("selection_item")
                if item is not None:
                    item.Select()
                    return "select"
            stack.extend(node.children())
        return None
    finally:
        if opened:
            try:
                expand.Collapse()
            except Exception:  # noqa: BLE001
                pass


def _import_pywinauto():
    """The only place `pywinauto` is imported — see module docstring."""
    import pywinauto  # noqa: F401

    return pywinauto


class WindowsUiaSemanticBackend:
    """Implements the same two-method surface `fake_backend.
    FakeDesktopSemanticBackend` implements for tests:
    `snapshot(session_id=...)` / `invoke(element, op, params, timeout=...)`.
    """

    name = "windows_uia"

    def available(self) -> Tuple[bool, str]:
        if not sys.platform.startswith("win"):
            return False, "the Windows UIA backend only runs on Windows"
        try:
            _import_pywinauto()
        except Exception as exc:  # noqa: BLE001 - optional dependency
            return False, (
                f"pywinauto is not installed ({exc}); desktop semantics falls back to "
                "coordinate control only (desktop_click/desktop_type/desktop_key)"
            )
        return True, ""

    def snapshot(self, *, session_id: str, depth: int = 8, max_elements: int = 400,
                 target_window: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._snapshot_window(
            session_id=session_id, depth=depth, max_elements=max_elements,
            target_window=target_window,
        )

    def snapshot_targeted(self, *, session_id: str, target_window: Dict[str, Any],
                         depth: int = 8, max_elements: int = 400) -> Dict[str, Any]:
        return self._snapshot_window(
            session_id=session_id, target_window=target_window, depth=depth,
            max_elements=max_elements,
        )

    def _snapshot_window(self, *, session_id: str, depth: int = 8, max_elements: int = 400,
                         target_window: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        ok, reason = self.available()
        if not ok:
            raise RuntimeError(reason)
        from pywinauto import Desktop  # local import — see module docstring

        if target_window is None:
            window = Desktop(backend="uia").window(active_only=True)
        else:
            self._validate_target_window(target_window)
            window = Desktop(backend="uia").window(handle=int(target_window["hwnd"]))
            if int(window.element_info.handle) != int(target_window["hwnd"]):
                raise RuntimeError("UIA did not resolve the requested HWND")
            if int(window.element_info.process_id) != int(target_window["pid"]):
                raise RuntimeError("UIA HWND process identity changed")
        elements: List[Dict[str, Any]] = []
        state = {"truncated": False}

        def walk(ctrl, path: Tuple[int, ...]) -> None:
            if len(elements) >= max_elements or len(path) > depth:
                state["truncated"] = True
                return
            try:
                info = ctrl.element_info
                elements.append({
                    "role": str(getattr(info, "control_type", "") or ""),
                    "name": str(getattr(info, "name", "") or ""),
                    "automation_id": str(getattr(info, "automation_id", "") or ""),
                    "path": list(path),
                    "enabled": bool(ctrl.is_enabled()) if hasattr(ctrl, "is_enabled") else True,
                    "value": _read_value(ctrl),
                    **({"target_window": dict(target_window)} if target_window else {}),
                })
            except Exception:  # noqa: BLE001 - one bad node must not kill the walk
                return
            try:
                children = ctrl.children()
            except Exception:  # noqa: BLE001
                children = []
            for i, child in enumerate(children):
                walk(child, path + (i,))

        walk(window, ())
        title = ""
        try:
            title = window.window_text()
        except Exception:  # noqa: BLE001
            pass
        app = ""
        try:
            app = str(window.element_info.process_id or "")
        except Exception:  # noqa: BLE001
            pass
        raw = {"app": app, "window": title, "elements": elements, "truncated": state["truncated"]}
        if target_window:
            self._validate_target_window(target_window)
            raw["target_window"] = dict(target_window)
        return raw

    def invoke(self, element: Any, op: str, params: Dict[str, Any], *,
               timeout: float = 5.0) -> Dict[str, Any]:
        ok, reason = self.available()
        if not ok:
            raise RuntimeError(reason)
        if op not in _OPS:
            return {"delivery": "not_delivered",
                     "observed_after": {"reason": f"unsupported op {op!r}"}, "verified": False}
        # Re-find the live pywinauto wrapper by the SAME identity
        # `session.resolve` matched on — never trust a cached wrapper across
        # calls, a COM reference can go stale the instant the UI changes.
        control = self._find(element)
        if control is None:
            return {"delivery": "not_delivered",
                     "observed_after": {"reason": "control not found"}, "verified": False}
        try:
            target_window = element.extra.get("target_window")
            if target_window:
                self._validate_target_window(target_window)
                if op != "set_value":
                    return self._background(control, op, params, target_window, timeout)
                before = _foreground_and_cursor()
                value_iface = getattr(control, "iface_value", None)
                if value_iface is None:
                    return {"delivery": "not_delivered", "observed_after": {
                        "reason": "control does not expose UIA ValuePattern"
                    }, "verified": False}
                if bool(value_iface.CurrentIsReadOnly):
                    return {"delivery": "not_delivered", "observed_after": {
                        "reason": "UIA ValuePattern is read-only"
                    }, "verified": False}
                value_iface.SetValue(str(params.get("value", "")))
                value = _read_value(control)
                after = _foreground_and_cursor()
                unchanged = before == after
                exact = value == str(params.get("value", ""))
                return {
                    "delivery": "delivered",
                    "observed_after": {
                        "value": value,
                        "foreground_unchanged": before[0] == after[0],
                        "cursor_unchanged": before[1] == after[1],
                        "target_identity_valid": self._target_window_matches(target_window),
                    },
                    "verified": exact and unchanged and self._target_window_matches(target_window),
                }
            if op == "invoke":
                if hasattr(control, "invoke"):
                    control.invoke()
                else:
                    control.click_input()
            elif op == "select":
                control.select(params.get("value"))
            elif op == "set_value":
                control.set_edit_text(params.get("value", ""))
            elif op == "scroll":
                control.scroll(params.get("direction", "down"), params.get("amount", "line"))
            elif op == "focus":
                control.set_focus()
        except Exception as exc:  # noqa: BLE001 - a UIA/COM failure is "not delivered", not a crash
            return {"delivery": "not_delivered", "observed_after": {"error": str(exc)}, "verified": False}
        return {"delivery": "delivered", "observed_after": {"value": _read_value(control)}, "verified": True}

    def _background(self, control: Any, op: str, params: Dict[str, Any], target_window: Dict[str, Any],
                    timeout: float) -> Dict[str, Any]:
        """Act on a control of a window the person is not in: accessibility patterns only, never focus or input."""
        before = _foreground_and_cursor()
        if op == "invoke":
            pattern = _in_com_thread(lambda: press(control), timeout)
        elif op == "select":
            pattern = _in_com_thread(lambda: _select_value(control, params.get("value")), timeout)
        elif op == "scroll":
            pattern = _in_com_thread(lambda: _scroll(control, str(params.get("direction") or "down").lower(),
                                                     str(params.get("amount") or "page").lower()), timeout)
        else:
            return {"delivery": "not_delivered", "observed_after": {
                "reason": "focus would take the keyboard from the window the person is using"}, "verified": False}
        if pattern is None:
            return {"delivery": "not_delivered", "observed_after": {
                "reason": f"the control offers no accessibility action for {op!r}"}, "verified": False}
        after = _foreground_and_cursor()
        return {"delivery": "delivered", "observed_after": {
            "pattern": pattern, "value": _read_value(control),
            "foreground_unchanged": before[0] == after[0], "cursor_unchanged": before[1] == after[1],
            "target_identity_valid": self._target_window_matches(target_window),
        }, "verified": False}  # delivered; whether it had the wanted effect is for the next snapshot to tell

    def press_at(self, x: int, y: int, *, target_window: Optional[Dict[str, Any]] = None,
                 timeout: float = 3.0) -> Dict[str, Any]:
        """Press the control at a screen point without moving the pointer.

        With ``target_window`` the control is looked up inside that window's own tree, so it works when another window
        covers it; without it, whatever is on top at that point answers, as with a mouse click. A control without an
        accessibility action gives ``not_delivered`` and nothing is done."""
        ok, reason = self.available()
        if not ok:
            return {"delivery": "not_delivered", "reason": reason}
        seen: Dict[str, Any] = {}
        lock = threading.Lock()
        step = {"acting": False, "cancelled": False}

        def act_on(control: Any) -> Optional[str]:
            with lock:
                if step["cancelled"]:
                    return None
                step["acting"] = True
            used = press(control)
            if not used:
                step["acting"] = False
            return used

        def work() -> Optional[str]:
            from pywinauto import Desktop
            if target_window:
                self._validate_target_window(target_window)
                root = Desktop(backend="uia").window(handle=int(target_window["hwnd"])).wrapper_object()
                control = _deepest_at(root, x, y)
            else:
                control = Desktop(backend="uia").from_point(x, y)
            if control is None:
                return None
            # The label inside a button is what the point hits: the action belongs to one of its parents.
            for _ in range(4):
                info = control.element_info
                seen.update(role=str(info.control_type or ""), name=str(info.name or ""))
                if seen["role"] in ("Edit", "Document", "Window", "Pane"):
                    return None  # a click there places the caret or focuses: only the mouse does that
                used = act_on(control)
                if used:
                    return used
                control = control.parent()
                if control is None:
                    return None
            return None

        try:
            pattern = _in_com_thread(work, timeout)
        except TimeoutError:
            with lock:
                if not step["acting"]:
                    # Still looking for the control: call the press off, so the mouse can do it without doubling it.
                    step["cancelled"] = True
                    return {"delivery": "not_delivered", "reason": "the window did not answer in time", **seen}
            return {"delivery": "unknown", **seen}
        return {"delivery": "delivered" if pattern else "not_delivered", "pattern": pattern, **seen}

    def _find(self, element: Any):
        from pywinauto import Desktop

        target_window = element.extra.get("target_window")
        if target_window:
            self._validate_target_window(target_window)
            window = Desktop(backend="uia").window(handle=int(target_window["hwnd"]))
        else:
            window = Desktop(backend="uia").window(active_only=True)
        return _find_by_identity(window, element, ())

    @staticmethod
    def _target_window_matches(target_window: Dict[str, Any]) -> bool:
        try:
            import psutil
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            hwnd = int(target_window["hwnd"])
            user32.IsWindow.argtypes = (wintypes.HWND,)
            user32.IsWindow.restype = wintypes.BOOL
            user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
            return bool(user32.IsWindow(hwnd)) and int(pid.value) == int(target_window["pid"]) \
                and abs(psutil.Process(int(pid.value)).create_time() - float(target_window["create_time"])) < 0.01
        except Exception:  # noqa: BLE001 - identity cannot be verified, so fail closed
            return False

    def _validate_target_window(self, target_window: Dict[str, Any]) -> None:
        if not self._target_window_matches(target_window):
            raise RuntimeError("target HWND/PID/create_time is stale or no longer matches")


def _deepest_at(root: Any, x: int, y: int, limit: int = 3000) -> Any:
    """The smallest control of ``root``'s tree that contains a screen point (later siblings are drawn on top)."""
    best = None
    stack = [root]
    seen = 0
    while stack and seen < limit:
        node = stack.pop()
        seen += 1
        try:
            rect = node.rectangle()
            inside = rect.left <= x < rect.right and rect.top <= y < rect.bottom
        except Exception:  # noqa: BLE001 - a control that vanished
            continue
        if not inside:
            continue
        area = (rect.right - rect.left) * (rect.bottom - rect.top)
        if node is not root and (best is None or area <= best[0]):
            best = (area, node)
        try:
            stack.extend(node.children())
        except Exception:  # noqa: BLE001
            continue
    return best[1] if best else None


def _foreground_and_cursor():
    import ctypes
    from ctypes import wintypes
    class POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.argtypes = ()
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
    user32.GetCursorPos.restype = wintypes.BOOL
    point = POINT()
    if not user32.GetCursorPos(ctypes.byref(point)):
        raise OSError(ctypes.get_last_error(), "GetCursorPos failed")
    return int(user32.GetForegroundWindow()), (int(point.x), int(point.y))


def _read_value(ctrl) -> Optional[str]:
    for attr in ("get_value", "texts"):
        fn = getattr(ctrl, attr, None)
        if fn is None:
            continue
        try:
            value = fn()
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, (list, tuple)):
            return value[0] if value else None
        return str(value)
    return None


def _find_by_identity(ctrl, element: Any, path: Tuple[int, ...]):
    try:
        info = ctrl.element_info
        role = str(getattr(info, "control_type", "") or "")
        name = str(getattr(info, "name", "") or "")
        automation_id = str(getattr(info, "automation_id", "") or "")
    except Exception:  # noqa: BLE001
        return None
    if (role, name, automation_id, tuple(path)) == (
        element.role, element.name, element.automation_id, tuple(element.path)
    ):
        return ctrl
    try:
        children = ctrl.children()
    except Exception:  # noqa: BLE001
        children = []
    for i, child in enumerate(children):
        found = _find_by_identity(child, element, path + (i,))
        if found is not None:
            return found
    return None
