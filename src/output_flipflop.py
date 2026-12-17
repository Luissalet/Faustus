"""Record bounded fingerprints of explicitly requested outputs after writes.

Why it exists. Live, 16-12-2026 (terminal task mteb-retrieve, three times): the run computed
the ranking the way the named library does, wrote the right line to
result.txt, then computed it another way, got a different line and
overwrote the file with it; the closing check then confirmed the file
matched the second computation. Nothing in the audit showed that two of
the run's own results disagreed. The ledger keeps a fingerprint of each output
the request names after a write, and the closing audit names one that was
revised between rounds.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

MAX_BYTES = 64 * 1024
MAX_OUTPUTS = 12
_OUTPUT = re.compile(
    r"(?:^|[.!?]\s+)\s*(?:please\s+)?(?:write|save|deliver|export|output|put|guarda|escribe|exporta|entrega)"
    r"\s+(?:(?:[^,;\n]{1,90}?\s+)?(?:to|as|in|into|en|como)\s+)?"
    r"(?:[`'\"]([^`'\"\n]+)[`'\"]|([^\s,;]+))", re.I | re.M,
)
_REDIRECT = re.compile(r"(?:^|\s)1?>{1,2}\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s;|&]+))")


def redirect_targets(command: str) -> list[str]:
    return [next(p for p in match.groups() if p) for match in _REDIRECT.finditer(command)]


def snapshot(versions: dict, paths, workspace: str, round_num: int, request: str) -> None:
    """Fingerprint the requested outputs among ``paths``. ``paths=None`` is an
    operation that can write without naming where (a script): every output
    the request names is looked at, and one that did not change adds nothing."""
    if not workspace or not request or (paths is not None and not paths):
        return
    root = Path(workspace).resolve()
    outputs = set()
    for match in _OUTPUT.finditer(request):
        target = Path(match[1] or match[2].rstrip(".!)"))
        if target.suffix.lower() in {".txt", ".json", ".csv", ".tsv", ".md", ".xml", ".yaml", ".yml"}:
            outputs.add(root / target)
    for raw in (sorted(outputs)[:MAX_OUTPUTS] if paths is None else paths):
        path = root / raw
        if path not in outputs:
            continue
        try:
            if not path.resolve().is_relative_to(root) or not path.is_file():
                continue
            key = path.relative_to(root).as_posix()
            if key not in versions and len(versions) >= MAX_OUTPUTS:
                continue
            with path.open("rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        except (OSError, ValueError):
            continue
        if not data.strip() or len(data) > MAX_BYTES:
            continue
        digest = hashlib.sha256(data).digest()
        seen = versions.setdefault(key, [])
        if not seen or seen[-1][1] != digest:
            seen.append((round_num, digest))
            del seen[:-2]


def changed_answers(versions: dict) -> list:
    return [(path, seen) for path, seen in sorted(versions.items()) if len(seen) > 1]


def audit_addendum(changed: list) -> str:
    if not changed:
        return ""
    files = ", ".join(f"`{path}` (rounds {seen[-2][0]} and {seen[-1][0]})" for path, seen in changed[:3])
    return (
        f"\n- Requested outputs revised during the run: {files}. "
        "Check that the latest revision is covered by your verification. A revision alone is not an error."
    )
