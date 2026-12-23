"""src/miniapps/host.py -- the window of an app (/apps/<id>): its page, its name and icon on a phone, its address there."""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from src import panels

from . import kits, shell, store

logger = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent / "host"
ALIAS = {"bar-chart-3": "chart-column", "line-chart": "chart-line", "layout-dashboard": "layout-grid", "trash": "trash-2", "home": "house", "gamepad": "gamepad-2", "dice": "dices", "washer": "washing-machine", "suitcase": "luggage"}


@lru_cache(maxsize=1)
def icons() -> Dict[str, str]:
    text = (kits.HERE / "icons.js").read_text(encoding="utf-8")
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def icon_paths(name: Optional[str]) -> str:
    have = icons()
    return have.get(str(name or "")) or have.get(ALIAS.get(str(name or ""), "")) or have["layout-grid"]


def hue(app_id: str) -> int:
    return int(hashlib.sha1(app_id.encode("utf-8")).hexdigest()[:4], 16) % 360


def icon_svg(app_id: str, name: Optional[str], *, size: int = 512) -> str:
    """The app's icon: its drawing on a key of the house, with its own mark of colour."""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" width="{size}" height="{size}">'
            f'<rect width="48" height="48" fill="#191c21"/><rect x="0" y="0" width="48" height="1" fill="#fff" opacity=".13"/>'
            f'<rect x="8" y="38" width="32" height="2" rx="1" fill="oklch(.74 .08 {hue(app_id)})"/>'
            f'<g transform="translate(12 9)" fill="none" stroke="#ecebe8" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{icon_paths(name)}</g></svg>')


def icon_png(app_id: str, name: Optional[str], folder: Optional[Path] = None) -> Optional[bytes]:
    """The same icon as a picture (some phones take nothing else), drawn once by the browser that tests the apps."""
    svg = icon_svg(app_id, name)
    f = (folder or store._folder(app_id)) / f"icon-{hashlib.sha1(svg.encode('utf-8')).hexdigest()[:10]}.png"  # noqa: SLF001
    if f.is_file():
        return f.read_bytes()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 512, "height": 512})
                page.set_content(f"<style>*{{margin:0}}svg{{display:block}}</style>{svg}")
                page.screenshot(path=str(f))
            finally:
                browser.close()
        return f.read_bytes()
    except Exception as exc:  # noqa: BLE001 - without a browser the drawing itself is served
        logger.info("miniapps: no picture for the icon of %s: %s", app_id, str(exc)[:200])
        return None


def manifest(app_id: str) -> Dict[str, Any]:
    m = _meta(app_id)
    return {"id": f"/apps/{app_id}", "name": m["name"], "short_name": m["name"][:14], "description": m.get("description") or "", "lang": (m.get("app") or {}).get("lang") or "es",
            "start_url": f"/apps/{app_id}", "scope": f"/apps/{app_id}", "display": "standalone", "display_override": ["window-controls-overlay", "standalone"], "background_color": "#121418", "theme_color": "#191c21",
            "icons": [{"src": f"/apps/{app_id}/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}, {"src": f"/apps/{app_id}/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]}


def home_png() -> Optional[bytes]:
    folder = panels.root() / "_kits"
    folder.mkdir(parents=True, exist_ok=True)
    return icon_png("apps", "layout-grid", folder)


def home_manifest() -> Dict[str, Any]:
    return {"id": "/apps/", "name": "Miniapps", "short_name": "Miniapps", "start_url": "/apps/", "scope": "/apps/", "display": "standalone", "display_override": ["window-controls-overlay", "standalone"], "background_color": "#121418", "theme_color": "#191c21",
            "icons": [{"src": "/apps/icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}, {"src": "/apps/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]}


def home() -> str:
    return (HERE / "home.html").read_text(encoding="utf-8")


def _meta(app_id: str) -> Dict[str, Any]:
    return panels._read_meta(store._folder(app_id))  # noqa: SLF001


def page(app_id: str, *, job: Optional[Dict[str, Any]] = None) -> str:
    """The window. A panel written by hand opens in it too, without what only a mini app can do."""
    m = _meta(app_id)
    kit = isinstance(m.get("app"), dict)
    app = store.public(m) if kit else {**store.public(m), "state": "saved"}
    data = {"app": app, "icon": icon_paths(m.get("icon")), "kit": kit, "first": shell.line_offset(panels.get(app_id)["html"]) if kit else 0, "job": job}
    out = (HERE / "host.html").read_text(encoding="utf-8")
    for key, value in {"lang": html.escape(app["lang"], quote=True), "theme": "dark", "title": html.escape(m.get("name") or app_id), "id": app_id,
                       "data": json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")}.items():
        out = out.replace("{" + key + "}", value)
    return out


def asset(name: str) -> Optional[Tuple[bytes, str]]:
    if name == "theme.css":
        return b"\n".join((kits.HERE / n).read_bytes() for n in ("theme.css", "studio.css")), "text/css; charset=utf-8"
    if name in ("host.css", "host.js", "home.js"):
        return (HERE / name).read_bytes(), "text/css; charset=utf-8" if name.endswith("css") else "text/javascript; charset=utf-8"
    m = re.fullmatch(r"fonts/([\w-]+\.woff2)", name)
    return kits.body("1", name) if m else None


def phone(app_id: str, origin: str) -> Dict[str, Any]:
    """Where a phone opens the app: this Faustus' own address when it is not only for this machine, else the private one the Hub knows."""
    from urllib.parse import urlsplit
    host = (urlsplit(origin).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1", ""):
        return {"ok": True, "url": f"{origin.rstrip('/')}/apps/{app_id}"}
    try:
        from . import house
        found = house._get("/api/placement", timeout=6)  # noqa: SLF001
        url = str((found.get("urls") or {}).get("faustus") or "")
        if url.startswith("http"):
            return {"ok": True, "url": f"{url.rstrip('/')}/apps/{app_id}"}
    except panels.PanelError:
        pass
    return {"ok": True, "url": "", "why": "Este Faustus solo se puede abrir desde este ordenador. En el Hub, Dónde corre, se le da una dirección para el móvil."}


def qr_svg(url: str) -> str:
    import qrcode
    q = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(url)
    q.make(fit=True)
    rows = q.get_matrix()
    path = "".join(f"M{x} {y}h1v1h-1z" for y, row in enumerate(rows) for x, on in enumerate(row) if on)
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {len(rows)} {len(rows)}" shape-rendering="crispEdges"><path d="{path}" fill="#000"/></svg>'
