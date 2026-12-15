"""Interrupt an automatic inspection before SQLite can discard damaged input."""
from __future__ import annotations

import asyncio
from pathlib import Path
import re


_RECOVERY = re.compile(
    r"\b(?:recover(?:y|ing)?|repair|restore|salvage|forensic|damaged|corrupt\w*|"
    r"recuper\w*|repar\w*|restaur\w*|dañad\w*|forense)\b", re.I,
)
_OPEN = re.compile(
    r"""(?:^|[;&|\n])\s*(?:[\w./-]+/)?sqlite3\s+(?:-(?:batch|bail|header|noheader|csv|json)\s+)*"""
    r"""(?:"([^"\n]+)"|'([^'\n]+)'|([^\s;&|<>'"-][^\s;&|<>'"]*))"""
    r"""|\bsqlite3\.connect\s*\(\s*(?:database\s*=\s*)?["']([^"'\n]+)["']"""
    r"""|(?:^|[;&|\n])\s*cd\s+(?P<directory>"[^"\n]+"|'[^'\n]+'|[^\s;&|]+)""",
    re.I,
)
_WAL_MAGIC = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")


def _damaged_sources(root: Path, command: str):
    """Only sample local, regular files. Never ask SQLite to validate its own input."""
    cwd = root
    for match in _OPEN.finditer(command):
        if match["directory"]:
            cwd = cwd / match["directory"].strip("'\"")
            continue
        name = next(part for part in match.groups() if part)
        if name.startswith(("file:", ":")):
            continue
        try:
            db = cwd / name
            wal = db.with_name(db.name + "-wal")
            if not db.is_relative_to(root) or not db.resolve().is_relative_to(root):
                continue
            if db.is_symlink() or wal.is_symlink() or not wal.is_file() or not db.is_file():
                continue
            with db.open("rb") as stream:
                if stream.read(16) != b"SQLite format 3\x00":
                    continue
            with wal.open("rb") as stream:
                magic = stream.read(4)
            if magic and magic not in _WAL_MAGIC:
                yield wal, wal.stat().st_size
        except (OSError, RuntimeError, ValueError):
            continue


class RecoverySource:
    """Defer the first risky batch per source. Later decisions stay with the agent."""

    def __init__(self, request: str, workspace: str | None):
        self.workspace = workspace if workspace and isinstance(request, str) and _RECOVERY.search(request) else None
        self._warned = {}

    async def notice(self, tool: str, command: str, round_num: int) -> str | None:
        if not self.workspace or tool not in {"bash", "python"} or "sqlite3" not in (command or "").lower():
            return None
        return await asyncio.to_thread(self._check, command, round_num)

    def _check(self, command: str, round_num: int) -> str | None:
        try:
            root = Path(self.workspace).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
        for wal, size in _damaged_sources(root, command):
            if self._warned.setdefault(wal, round_num) == round_num:
                return (
                    f"Command not run: {wal.name!r} ({size} bytes) has an invalid SQLite WAL header. "
                    "Even a schema query or SELECT on the original can discard that file on close. "
                    "Preserve the offline database and its sidecars together before opening it. "
                    "Inspect raw bytes or work on a separate copy. For a read-only query use "
                    "sqlite3 -readonly or a file: URI with mode=ro and uri=True in Python."
                )
        return None
