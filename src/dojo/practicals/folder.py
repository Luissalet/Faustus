"""The folder of a practice house: its manifests, its token and its addresses."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
from typing import Optional

from .house import House, HouseError

BROKEN = "import sys; sys.stderr.write('sqlite3.DatabaseError: database disk image is malformed\\n'); sys.exit(1)"


class Folder:
    """``apps/<app>/faustus-plugin.json`` is what the Hub of the house reads to open each app."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def manifest(self, app: str) -> Path:
        for found in sorted((self.path / "apps").glob("*/faustus-plugin.json")):
            try:
                if json.loads(found.read_text(encoding="utf-8")).get("id") == app:
                    return found
            except (OSError, ValueError):
                continue
        raise HouseError(f"The house has no app called {app}")

    # -- the data every errand starts from ------------------------------------------------------------------------------
    def data(self, app: str) -> Path:
        return self.path / "datos" / self.manifest(app).parent.name

    def photo(self, app: str) -> Path:
        return self.path / "foto" / self.manifest(app).parent.name

    def take_photo(self, app: str) -> None:
        """Keep the data of a closed app as the state every errand starts from."""
        kept = self.photo(app)
        shutil.rmtree(kept, ignore_errors=True)
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self.data(app), kept, symlinks=True, ignore=shutil.ignore_patterns("logs", "*.log"))

    def put_back(self, app: str) -> bool:
        """Leave a closed app as in its photo. False when there is none."""
        kept, data = self.photo(app), self.data(app)
        if not kept.is_dir():
            return False
        for row in list(data.iterdir()):
            shutil.rmtree(row, ignore_errors=True) if row.is_dir() and not row.is_symlink() else row.unlink(missing_ok=True)
        shutil.copytree(kept, data, symlinks=True, dirs_exist_ok=True)
        return True

    def break_app(self, app: str) -> None:
        path = self.manifest(app)
        kept = path.with_name("faustus-plugin.json.kept")
        text = path.read_text(encoding="utf-8")
        kept.write_text(text, encoding="utf-8")
        data = json.loads(text)
        data["app"].setdefault("launch_hint", {}).update(executable=sys.executable, argv=["-c", BROKEN])
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    def mend_app(self, app: str) -> None:
        path = self.manifest(app)
        kept = path.with_name("faustus-plugin.json.kept")
        if kept.is_file():
            kept.replace(path)


def open_folder(path: str | Path, *, name: str = "") -> House:
    """A house that somebody started, by its folder: ``familia.json`` says the first port, ``hub/mcp-token`` is its token."""
    folder = Path(path)
    try:
        base = int(json.loads((folder / "familia.json").read_text(encoding="utf-8"))["base"])
        token = (folder / "hub" / "mcp-token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError, KeyError) as exc:
        raise HouseError(f"{folder} is not the folder of a practice house") from exc
    return House(f"http://127.0.0.1:{base}", token, f"http://127.0.0.1:{base + 2}", name=name or folder.name.strip("-"), keeper=Folder(folder))


def model_of(path: Optional[str | Path]) -> str:
    """The address of the model that answers inside the house."""
    base = int(json.loads((Path(path) / "familia.json").read_text(encoding="utf-8"))["base"])
    return f"http://127.0.0.1:{base + 1}/v1/chat/completions"
