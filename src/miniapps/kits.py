"""src/miniapps/kits.py -- the kit a mini app is written with, kept build by build.

`kit/` holds the kit of today: vendor.js (Preact and htm), icons.js, kit.js, theme.css (the house theme), studio.css (Studio's colours over it) and kit.css.
A *build* is the hash of all of them. Every app records the build it was last tested with, and that build is copied to
DATA_DIR/panels/_kits/<build>/ the first time an app uses it. The page of the app is always served with its own build,
so a later kit can change under the apps without changing any of them; `health.py` moves an app to the current build
once it has passed its test with it.
"""
from __future__ import annotations

import base64
import hashlib
import re
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

HERE = Path(__file__).resolve().parent / "kit"
VERSION = 1
JS, CSS, FONTS = ("vendor.js", "icons.js", "kit.js"), ("theme.css", "studio.css", "kit.css"), "fonts"
BUILD_RE = re.compile(r"^[0-9a-f]{12}$")
_lock = threading.Lock()
_current: Optional[Tuple[tuple, str, bytes, bytes]] = None


def _read() -> Tuple[str, bytes, bytes]:
    global _current
    files = [HERE / n for n in JS + CSS]
    key = tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files)
    with _lock:
        if _current is None or _current[0] != key:
            js = b"\n".join((HERE / n).read_bytes().replace(b"\r\n", b"\n") for n in JS)
            css = b"\n".join((HERE / n).read_bytes().replace(b"\r\n", b"\n") for n in CSS)
            _current = (key, hashlib.sha256(js + b"\0" + css).hexdigest()[:12], js, css)
        return _current[1:]


def current() -> str:
    """The build of the kit in this copy of Faustus."""
    return _read()[0]


def _store() -> Path:
    from src import panels
    return panels.root() / "_kits"


def pin(build: Optional[str] = None) -> str:
    """Keep a copy of the current build beside the apps, and return its name."""
    now, js, css = _read()
    if build and build != now:
        return build
    d = _store() / now
    if not (d / "kit.css").is_file():
        d.mkdir(parents=True, exist_ok=True)
        (d / "kit.js").write_bytes(js)
        (d / "kit.css").write_bytes(css)
    return now


def body(build: str, name: str) -> Optional[Tuple[bytes, str]]:
    """`(bytes, media type)` of kit.js, kit.css or a font of a build; `1` and an unknown build give the current one."""
    if name.startswith("fonts/"):
        f = HERE / FONTS / Path(name).name
        return (f.read_bytes(), "font/woff2") if f.suffix == ".woff2" and f.is_file() else None
    if name not in ("kit.js", "kit.css"):
        return None
    kind = "text/javascript; charset=utf-8" if name == "kit.js" else "text/css; charset=utf-8"
    if BUILD_RE.match(build or ""):
        f = _store() / build / name
        if f.is_file():
            return f.read_bytes(), kind
    _, js, css = _read()
    return (js if name == "kit.js" else css), kind


def exists(build: Optional[str]) -> bool:
    return bool(build) and BUILD_RE.match(build or "") is not None and (build == current() or (_store() / build / "kit.js").is_file())


def inline(build: Optional[str]) -> Dict[str, str]:
    """`{js, css}` of a build as text that can go inside one HTML file: the interface font travels in it."""
    js = body(build or "1", "kit.js")[0].decode("utf-8")
    css = body(build or "1", "kit.css")[0].decode("utf-8")
    font = base64.b64encode((HERE / FONTS / "radio-canada.woff2").read_bytes()).decode("ascii")
    css = re.sub(r'url\("fonts/radio-canada\.woff2"\)', f'url("data:font/woff2;base64,{font}")', css)
    css = re.sub(r'@font-face\{font-family:"Literata"[^}]*\}\n?', "", css)
    return {"js": re.sub(r"</(script)", r"<\\/\1", js, flags=re.I), "css": re.sub(r"</(style)", r"<\\/\1", css, flags=re.I)}
