"""The desktop tools with a model trained for computer use, and acting without taking the person's pointer.

Every window, control and capture here is made up: no display, no UI Automation, no real mouse.
"""
from __future__ import annotations

import asyncio
import threading
import types

import pytest

from src import desktop_semantics as ds
from src.agent_tools import desktop_semantic_tools as dst
from src.agent_tools import desktop_tools as dt
from src.desktop_semantics import model_profile as mp
from src.desktop_semantics import windows_uia as uia
from src.desktop_semantics.fake_backend import FakeDesktopSemanticBackend
from tests.test_desktop_tools import FakeBackend, _image, _run, _settings, backend  # noqa: F401 - fixtures

WINDOW = {"title": "Ledger - Movimientos", "handle": 7, "hwnd": 7, "pid": 4242, "create_time": 1.5,
          "rect": [100, 100, 1600, 900], "foreground": False}


class PressingSemantic(FakeDesktopSemanticBackend):
    """A semantic backend that also answers for a screen point, as the Windows one does."""

    def __init__(self, outcome):
        super().__init__()
        self.outcome = outcome
        self.pressed = []

    def press_at(self, x, y, *, target_window=None, timeout=3.0):
        self.pressed.append((x, y, target_window))
        return dict(self.outcome)


class DesktopWithWindow(FakeBackend):
    """One window that is not in front; ``covered_by`` is what is on top of it."""

    _WINDOWS = [WINDOW]

    def __init__(self, outcome=None, covered_by=None, drawing=True):
        super().__init__(2560, 1440)
        self._semantic = PressingSemantic(outcome) if outcome else None
        self.covered_by = covered_by
        self.drawing = drawing

    def semantic(self):
        return self._semantic

    def top_window_at(self, x, y):
        return self.covered_by or WINDOW["handle"]

    def grab_window(self, handle):
        self.calls.append(("grab_window", handle))
        return _image(1500, 800, (200, 30, 30)) if self.drawing else None


@pytest.fixture
def desktop(monkeypatch):
    def build(**kwargs):
        fake = DesktopWithWindow(**kwargs)
        monkeypatch.setattr(dt, "get_backend", lambda: fake)
        dt.reset_capture_state()
        return fake
    return build


@pytest.fixture
def prefs(monkeypatch):
    values = {"desktop_background_first": True, "desktop_model_profile": "auto"}
    monkeypatch.setattr(mp, "_setting", lambda name, default: values.get(name, default))
    return values


def _clicks(fake):
    return [c for c in fake.calls if c[0] == "click"]


# -- which profile ------------------------------------------------------------------------------

@pytest.mark.parametrize("name, profile", [
    ("deepseek-v4.1-flash", "computer_use"),
    ("deepseek-ai/DeepSeek-V4.1-Flash-1214", "computer_use"),
    ("DeepSeek-V4.1-Flash-1017", "generic"),
    ("deepseek-flash", "computer_use"),
    ("deepseek-v4-pro", "generic"),
    ("qwen3.8-flash-next", "generic"),
    ("", "generic"),
])
def test_profile_comes_from_the_served_name_and_its_release(name, profile):
    assert mp.profile_for_model(name).id == profile


def test_the_setting_wins_over_the_model_name(prefs):
    prefs["desktop_model_profile"] = "generic"
    assert mp.active_profile("deepseek-v4.1-flash").id == "generic"
    prefs["desktop_model_profile"] = "computer_use"
    assert mp.active_profile("anything").id == "computer_use"


# -- captures -----------------------------------------------------------------------------------

def test_a_trained_model_gets_every_pixel_its_encoder_keeps_and_no_more(desktop, prefs):
    desktop()
    _, plain = _run("desktop_screenshot")
    assert plain["image"]["width"] == 1280
    prefs["desktop_model_profile"] = "computer_use"
    _, trained = _run("desktop_screenshot")
    size = trained["image"]
    assert 1_650_000 < size["width"] * size["height"] <= 1300 * 1300
    assert "0-999" in trained["output"] and "0-999" not in plain["output"]


def test_a_window_that_fits_is_not_shrunk(desktop, prefs):
    prefs["desktop_model_profile"] = "computer_use"
    desktop()
    _, result = _run("desktop_screenshot", {"window": "ledger"})
    assert result["scale"] == 1.0 and result["image"] == {"width": 1500, "height": 800}


def test_a_window_is_captured_from_its_own_drawing(desktop, prefs):
    fake = desktop(covered_by=99)
    _, result = _run("desktop_screenshot", {"window": "ledger"})
    assert result["own_drawing"] is True and ("grab_window", 7) in fake.calls
    assert not [c for c in fake.calls if c[0] == "grab"]
    fake = desktop(drawing=False)
    _, result = _run("desktop_screenshot", {"window": "ledger"})
    assert result["own_drawing"] is False and ("grab", (100, 100, 1500, 800)) in fake.calls


# -- coordinates and vocabulary -----------------------------------------------------------------

def test_relative_points_land_on_the_captured_window(desktop, prefs):
    fake = desktop()
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 500, "y": 250, "coords": "relative"})
    assert result["exit_code"] == 0, result
    assert _clicks(fake) == [("click", 850, 300, "left")]


def test_relative_points_need_a_capture_and_stay_on_the_grid(desktop, prefs):
    fake = desktop()
    _, result = _run("desktop_click", {"x": 500, "y": 250, "coords": "relative"})
    assert "desktop_screenshot first" in result["error"]
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 1200, "y": 250, "coords": "relative"})
    assert "0 to 999" in result["error"]
    assert _clicks(fake) == []


@pytest.mark.parametrize("tool, written, read", [
    ("desktop_click", {"coordinate": [10, 20]}, {"x": 10, "y": 20}),
    ("desktop_click", {"point": {"x": 5, "y": 6}, "relative": True}, {"x": 5, "y": 6, "coords": "relative"}),
    ("desktop_click", {"bbox": [0, 0, 100, 40]}, {"x": 50, "y": 20}),
    ("desktop_click", {"x": 1, "y": 2, "clickCount": 2}, {"button": "double"}),
    ("desktop_scroll", {"direction": "up", "amount": 4}, {"dy": -4}),
    ("desktop_scroll", {"direction": "down"}, {"dy": 3}),
    ("desktop_scroll", {"deltaY": 360}, {"dy": 3}),
    ("desktop_key", {"key": "s", "modifiers": ["ctrl", "shift"]}, {"combo": "ctrl+shift+s"}),
    ("desktop_key", {"keys": ["ctrl", "c"]}, {"combo": "ctrl+c"}),
])
def test_the_trained_vocabulary_is_read_as_the_tools_own(tool, written, read):
    got = mp.normalize_args(tool, written)
    assert {k: got.get(k) for k in read} == read


def test_documented_arguments_win_over_the_trained_ones():
    got = mp.normalize_args("desktop_click", {"x": 1, "y": 2, "coordinate": [9, 9], "coords": "screen", "relative": True})
    assert (got["x"], got["y"], got["coords"]) == (1, 2, "screen")


# -- pressing without the pointer ---------------------------------------------------------------

def test_a_click_goes_to_the_control_and_the_mouse_stays_put(desktop, prefs):
    fake = desktop(outcome={"delivery": "delivered", "role": "Button", "name": "Guardar"}, covered_by=99)
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 10, "y": 10})
    assert result["exit_code"] == 0, result
    assert result["channel"] == "native_a11y" and "without moving the mouse" in result["output"]
    # 1500 px of window came back as 1280: 10 px of the picture are 12 of the screen.
    assert fake._semantic.pressed == [(112, 112, {"hwnd": 7, "pid": 4242, "create_time": 1.5})]
    assert _clicks(fake) == []


def test_a_press_that_has_not_answered_is_never_repeated_with_the_mouse(desktop, prefs):
    fake = desktop(outcome={"delivery": "unknown", "role": "Button", "name": "Abrir"})
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 10, "y": 10})
    assert result["delivery"] == "unknown" and "check before repeating" in result["output"]
    assert _clicks(fake) == []


def test_the_mouse_is_the_fallback_but_not_on_a_covered_window(desktop, prefs):
    fake = desktop(outcome={"delivery": "not_delivered"})
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 10, "y": 10})
    assert result["channel"] == "pixels" and _clicks(fake) == [("click", 112, 112, "left")]
    fake = desktop(outcome={"delivery": "not_delivered"}, covered_by=99)
    _run("desktop_screenshot", {"window": "ledger"})
    _, result = _run("desktop_click", {"x": 10, "y": 10})
    assert "covers" in result["error"] and _clicks(fake) == []


def test_switched_off_or_another_button_uses_the_mouse(desktop, prefs):
    fake = desktop(outcome={"delivery": "delivered"})
    _run("desktop_click", {"x": 10, "y": 10, "coords": "screen", "button": "right"})
    _run("desktop_click", {"x": 9, "y": 9, "coords": "screen", "mouse": True})
    prefs["desktop_background_first"] = False
    _run("desktop_click", {"x": 11, "y": 11, "coords": "screen"})
    assert fake._semantic.pressed == []
    assert _clicks(fake) == [("click", 10, 10, "right"), ("click", 9, 9, "left"), ("click", 11, 11, "left")]


# -- the accessibility patterns -----------------------------------------------------------------

class Control:
    def __init__(self, name="", role="Button", rect=(0, 0, 10, 10), children=(), **patterns):
        self.element_info = types.SimpleNamespace(name=name, control_type=role)
        self._rect = types.SimpleNamespace(left=rect[0], top=rect[1], right=rect[2], bottom=rect[3])
        self._children, self._parent = list(children), None
        for child in self._children:
            child._parent = self
        for key, value in patterns.items():
            setattr(self, "iface_" + key, value)

    def rectangle(self):
        return self._rect

    def children(self):
        return self._children

    def parent(self):
        return self._parent


class Recorder:
    def __init__(self, log, name, **attrs):
        self._log, self._name = log, name
        self.__dict__.update(attrs)

    def __getattr__(self, method):
        if method.startswith("Current"):
            raise AttributeError(method)
        return lambda *args: self._log.append((self._name, method, *args))


def test_press_uses_what_the_control_offers():
    log = []
    assert uia.press(Control(invoke=Recorder(log, "i"), toggle=Recorder(log, "t"))) == "invoke"
    assert uia.press(Control(toggle=Recorder(log, "t"))) == "toggle"
    assert uia.press(Control(selection_item=Recorder(log, "s"))) == "select"
    assert uia.press(Control(expand_collapse=Recorder(log, "e", CurrentExpandCollapseState=0))) == "expand"
    assert uia.press(Control(expand_collapse=Recorder(log, "leaf", CurrentExpandCollapseState=3))) is None
    assert uia.press(Control()) is None
    assert log == [("i", "Invoke"), ("t", "Toggle"), ("s", "Select"), ("e", "Expand")]


def test_scroll_climbs_to_the_list_that_scrolls():
    log = []
    row = Control("fila")
    Control("lista", "List", children=[row], scroll=Recorder(log, "list"))
    assert uia._scroll(row, "down", "page") == "scroll"
    assert uia._scroll(row, "up", "line") == "scroll"
    assert log == [("list", "Scroll", 2, 3), ("list", "Scroll", 2, 1)]
    assert uia._scroll(Control("suelta"), "down", "page") is None


def test_choosing_in_a_combo_box_opens_it_and_closes_it():
    log = []
    option = Control("Noviembre", "ListItem", selection_item=Recorder(log, "nov"))
    combo = Control("Mes", "ComboBox", children=[Control("Octubre", "ListItem"), option],
                    expand_collapse=Recorder(log, "combo", CurrentExpandCollapseState=0))
    assert uia._select_value(combo, "noviembre") == "select"
    assert log == [("combo", "Expand"), ("nov", "Select"), ("combo", "Collapse")]


def test_the_control_at_a_point_is_the_innermost_one():
    icon = Control("icono", "Image", (10, 10, 20, 20))
    button = Control("Guardar", "Button", (5, 5, 60, 25), children=[icon])
    root = Control("ventana", "Window", (0, 0, 200, 100), children=[button, Control("otro", "Button", (70, 5, 90, 25))])
    assert uia._deepest_at(root, 12, 12) is icon
    assert uia._deepest_at(root, 40, 12) is button
    assert uia._deepest_at(root, 150, 90) is None


def test_a_call_that_never_returns_is_unknown_not_a_hang():
    release = threading.Event()
    try:
        with pytest.raises(TimeoutError):
            uia._in_com_thread(lambda: release.wait(20), 0.1)
    finally:
        release.set()
    with pytest.raises(ValueError):
        uia._in_com_thread(lambda: int("x"), 5)


def _fake_uia(monkeypatch, from_point):
    """A `pywinauto` that only knows what is at a point."""
    import sys

    module = types.ModuleType("pywinauto")
    module.Desktop = lambda backend: types.SimpleNamespace(from_point=from_point)
    monkeypatch.setitem(sys.modules, "pywinauto", module)
    host = uia.WindowsUiaSemanticBackend()
    monkeypatch.setattr(host, "available", lambda: (True, ""))
    return host


def test_pressing_at_a_point_reaches_the_button_behind_its_label(monkeypatch):
    log = []
    label = Control("Guardar", "Text")
    Control("Guardar", "Button", children=[label], invoke=Recorder(log, "save"))
    host = _fake_uia(monkeypatch, lambda x, y: label)
    done = host.press_at(5, 5)
    assert (done["delivery"], done["role"], log) == ("delivered", "Button", [("save", "Invoke")])
    # A text field has no press: the click that places the caret is the mouse's.
    host = _fake_uia(monkeypatch, lambda x, y: Control("Nota", "Edit", invoke=Recorder(log, "edit")))
    assert host.press_at(5, 5)["delivery"] == "not_delivered" and len(log) == 1


def test_an_old_control_is_pressed_by_its_default_action(monkeypatch):
    import sys

    log = []
    _fake_uia(monkeypatch, None)
    sys.modules["pywinauto"].uia_defines = types.SimpleNamespace(
        get_elem_interface=lambda element, pattern: Recorder(log, pattern, CurrentDefaultAction=element))
    old = Control("Imprimir", "Custom")
    old.element_info.element = "Press"
    assert uia.press(old) == "default_action" and log == [("LegacyIAccessible", "DoDefaultAction")]
    old.element_info.element = ""
    assert uia.press(old) is None and len(log) == 1


def test_a_late_window_is_left_to_the_mouse_and_a_late_button_is_not(monkeypatch):
    log, gate = [], threading.Event()
    button = Control("Abrir", "Button", invoke=Recorder(log, "open"))

    def slow(x, y):
        gate.wait(20)
        return button

    host = _fake_uia(monkeypatch, slow)
    assert host.press_at(5, 5, timeout=0.1)["delivery"] == "not_delivered"
    gate.set()
    for thread in [t for t in threading.enumerate() if t.name == "uia-action"]:
        thread.join(5)
    assert log == []  # called off: it must not press after the mouse already did

    hold = threading.Event()
    modal = Control("Abrir", "Button", invoke=types.SimpleNamespace(Invoke=lambda: hold.wait(20)))
    host = _fake_uia(monkeypatch, lambda x, y: modal)
    try:
        assert host.press_at(5, 5, timeout=0.1)["delivery"] == "unknown"
    finally:
        hold.set()


# -- a window by its title, read and used in the background --------------------------------------

class TargetedSemantic(FakeDesktopSemanticBackend):
    def snapshot(self, *, session_id, target_window=None, **kwargs):
        raw = super().snapshot(session_id=session_id, **kwargs)
        return {**raw, "target_window": target_window} if target_window else raw


def test_a_window_named_by_title_is_used_without_coming_to_the_front(monkeypatch, prefs):
    import src.desktop_control_session as control

    async def _indicator():
        return None

    semantic = TargetedSemantic("Ledger", "Ledger - Movimientos")
    save = semantic.add_control("Button", "Guardar", path=(0,))
    host = object.__new__(dt.WindowsBackend)
    host.available = lambda: (True, "")
    host.list_windows = lambda: [dict(WINDOW), {"title": "otra", "hwnd": 1, "pid": 1, "create_time": 1.0}]
    host.semantic = lambda: semantic
    monkeypatch.setattr(dst, "get_backend", lambda: host)
    monkeypatch.setattr(dst, "desktop_control_mode", lambda: "ask_task")
    monkeypatch.setattr(control, "ensure_indicator", _indicator)
    ds.reset_state()
    ctx = {"session_id": "chat-1"}

    _, snap = asyncio.run(dst.DesktopSnapshotTool().execute({"window": "ledger"}, ctx))
    assert snap["exit_code"] == 0, snap
    assert snap["target_window"] == {"hwnd": 7, "pid": 4242, "create_time": 1.5}
    ref = snap["elements"][0]["ref"]
    _, done = asyncio.run(dst.DesktopActTool().execute({"ref": ref, "op": "invoke"}, ctx))
    assert done["delivery"] == "delivered" and save.click_count == 1
    _, refused = asyncio.run(dst.DesktopActTool().execute({"ref": ref, "op": "focus"}, ctx))
    assert refused["error_class"] == "desktop_semantics.unsupported_operation"
    _, missing = asyncio.run(dst.DesktopSnapshotTool().execute({"window": "nope"}, ctx))
    assert "no visible window" in missing["error"]


def test_defaults_and_screen_settings():
    from src.agent_settings_schema import coerce_setting_value
    from src.settings import DEFAULT_SETTINGS

    assert DEFAULT_SETTINGS["desktop_background_first"] is True
    assert DEFAULT_SETTINGS["desktop_model_profile"] == "auto"
    assert coerce_setting_value("desktop_model_profile", "computer_use") == "computer_use"
