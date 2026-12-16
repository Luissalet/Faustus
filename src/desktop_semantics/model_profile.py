"""How the chat model in use looks at a screen and names a point on it.

A model trained for computer use expects three things the generic desktop tools
do not give it:

* a capture no larger than what its image encoder keeps. Above that size the
  model server shrinks the picture again, and small labels are lost twice;
* its own action vocabulary (``pressKey`` with ``modifiers``, ``typeText``,
  ``relative: true``...). Refusing it costs a round per call;
* coordinates either in pixels of the last capture or on a grid of integers
  from 0 to 999, where ``value / 1000`` is the fraction of the captured area.

`DesktopProfile` holds those facts per model family and the functions below
apply them. Nothing here touches the desktop: `src/agent_tools/desktop_tools.py`
and `desktop_semantic_tools.py` do, after asking this module.

The profile is picked from the model of the conversation, or fixed with the
setting ``desktop_model_profile`` (auto | computer_use | generic).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional, Tuple

#: The grid of a relative coordinate: integers 0..GRID-1, read as value/GRID.
GRID = 1000


@dataclass(frozen=True)
class DesktopProfile:
    id: str
    label: str
    #: Trained to operate applications from captures and control trees.
    trained: bool
    #: The image encoder's budget: a larger picture is shrunk by the model server. 0 = unknown.
    max_pixels: int
    #: Below this side the server enlarges the picture, so a crop gains nothing from being smaller.
    min_side: int
    #: One paragraph for the model, added to what a capture or a snapshot returns.
    guidance: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


GENERIC = DesktopProfile("generic", "Any model", False, 0, 0)

COMPUTER_USE = DesktopProfile(
    "computer_use", "Trained for computer use", True, 1300 * 1300, 544,
    "Work in this order: desktop_act on a ref of this window (no pointer, no focus change), then "
    "desktop_click with `text` or x,y, and only then bring the window to the front. Check every action "
    "with a fresh desktop_snapshot or desktop_screenshot: delivered is not the same as done.",
)

PROFILES = {p.id: p for p in (GENERIC, COMPUTER_USE)}

# The served name of a checkpoint usually carries its release (…-1214). A family that only gained the
# ability in a given release lists the first one that has it; a name without a release is the rolling alias.
_FAMILIES: Tuple[Tuple[re.Pattern, int], ...] = (
    (re.compile(r"deepseek[-_ ]?v?4[._]1[-_ ]?flash(?:[-_ ](\d{4}))?", re.I), 1214),
    (re.compile(r"\bdeepseek[-_ ]flash(?:[-_ ](\d{4}))?\b", re.I), 1214),
)


def profile_for_model(model: Any) -> DesktopProfile:
    """The profile of a served model name. A dated release older than the first capable one is generic."""
    name = str(model or "")
    for pattern, first in _FAMILIES:
        found = pattern.search(name)
        if found:
            release = found.group(1)
            return COMPUTER_USE if release is None or int(release) >= first else GENERIC
    return GENERIC


def _setting(name: str, default: Any) -> Any:
    try:
        from src.settings import get_setting
        return get_setting(name, default)
    except Exception:  # noqa: BLE001 - settings unavailable: the default
        return default


def background_first() -> bool:
    """The person's switch: act through the accessibility tree without moving their pointer when possible."""
    return bool(_setting("desktop_background_first", True))


def active_profile(model: Any = None) -> DesktopProfile:
    """The profile in force: the setting when it names one, else the one of ``model`` (the running chat's)."""
    chosen = str(_setting("desktop_model_profile", "auto") or "auto").strip().lower()
    if chosen in PROFILES:
        return PROFILES[chosen]
    if model is None:
        try:
            from src.agent_tools import document_tools
            model = document_tools._active_model  # noqa: SLF001 - the model of the turn being served
        except Exception:  # noqa: BLE001
            model = None
    return profile_for_model(model)


def capture_max_side(width: int, height: int, configured: int, profile: DesktopProfile) -> int:
    """Longest side for a capture of ``width`` x ``height``.

    A profile with a pixel budget uses all of it: a wide window gets a longer side than a square one for the same
    number of pixels, and nothing is sent that the server would shrink again. Without one, the configured cap."""
    if not profile.max_pixels or width <= 0 or height <= 0:
        return configured
    if width * height <= profile.max_pixels:
        return 0  # fits whole: no downscale at all
    ratio = (profile.max_pixels / float(width * height)) ** 0.5
    return max(1, int(max(width, height) * ratio))


def relative_to_image(x: Any, y: Any, image_size: Tuple[int, int]) -> Tuple[float, float]:
    """A grid point (integers 0..999) as pixels of the captured image, kept inside it."""
    width, height = image_size
    px = float(x) / GRID * width
    py = float(y) / GRID * height
    return min(max(px, 0.0), max(width - 1, 0)), min(max(py, 0.0), max(height - 1, 0))


# -- the trained vocabulary, read as the desktop tools' own arguments -----------------------------

_MODIFIER_KEYS = ("modifiers", "mods")
_BUTTON_WORDS = {"primary": "left", "secondary": "right", "wheel": "middle", "double_left": "double"}


def _point(value: Any) -> Optional[Tuple[Any, Any]]:
    if isinstance(value, dict) and "x" in value and "y" in value:
        return value["x"], value["y"]
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return value[0], value[1]
    if isinstance(value, (list, tuple)) and len(value) == 4:  # a box: its centre
        try:
            return (float(value[0]) + float(value[2])) / 2, (float(value[1]) + float(value[3])) / 2
        except (TypeError, ValueError):
            return None
    return None


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def normalize_args(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """``args`` as the tool documents them, from the shapes a computer-use model also writes.

    An argument the tool already knows always wins; the rest is only filled in when it is missing."""
    out = dict(args)
    if tool in ("desktop_click", "desktop_scroll"):
        if out.get("x") in (None, "") and out.get("y") in (None, ""):
            for key in ("coordinate", "coordinates", "point", "position", "target", "bbox", "box"):
                point = _point(out.get(key))
                if point:
                    out["x"], out["y"] = point
                    break
        if not out.get("coords") and _truthy(out.get("relative")):
            out["coords"] = "relative"
    if tool == "desktop_click":
        button = str(out.get("button") or "").strip().lower()
        if button in _BUTTON_WORDS:
            out["button"] = _BUTTON_WORDS[button]
        clicks = out.get("clicks", out.get("count", out.get("clickCount")))
        if str(clicks) == "2" and str(out.get("button") or "left") == "left":
            out["button"] = "double"
    elif tool == "desktop_scroll":
        if out.get("dy") in (None, ""):
            delta = out.get("deltaY", out.get("scroll_y", out.get("amount", out.get("clicks"))))
            direction = str(out.get("direction") or "").strip().lower()
            try:
                notches = abs(int(float(delta))) if direction else int(float(delta))
            except (TypeError, ValueError):
                notches = 3 if direction else 0
            if abs(notches) > 100:  # a wheel delta in pixels or in 120ths of a notch
                notches = max(1, round(abs(notches) / 120)) * (1 if notches > 0 else -1)
            if direction in ("up", "down"):
                notches = -abs(notches) if direction == "up" else abs(notches)
            if notches:
                out["dy"] = notches
    elif tool == "desktop_key":
        key = out.get("combo") or out.get("keys") or out.get("key")
        mods = next((out[k] for k in _MODIFIER_KEYS if out.get(k)), None)
        if isinstance(key, (list, tuple)):
            key = "+".join(str(k) for k in key)
        if mods:
            mods = [mods] if isinstance(mods, str) else list(mods)
            key = "+".join([*(str(m) for m in mods), str(key or "")])
        if key:
            out["combo"] = key
    elif tool == "desktop_type":
        if out.get("text") is None and out.get("content") is not None:
            out["text"] = out["content"]
    return out


def capture_note(profile: DesktopProfile) -> str:
    """What a capture's answer adds for this model ("" for a generic one)."""
    if not profile.trained:
        return ""
    return ("Points may also be given on a 0-999 grid over this capture with coords=\"relative\" "
            "(500,500 is its centre). " + profile.guidance)


def status(model: Any = None) -> Dict[str, Any]:
    """What is in force, for the settings screen and the tools' diagnostics."""
    profile = active_profile(model)
    return {"profile": profile.to_dict(), "background_first": background_first(), "grid": GRID,
            "setting": str(_setting("desktop_model_profile", "auto") or "auto")}


__all__ = ["COMPUTER_USE", "DesktopProfile", "GENERIC", "GRID", "PROFILES", "active_profile", "background_first",
           "capture_max_side", "capture_note", "normalize_args", "profile_for_model", "relative_to_image", "status"]
