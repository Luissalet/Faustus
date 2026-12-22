"""A change for the snag, tried before anybody sees it.

The model reads the pieces of source that draw what the visitor had in front of them and proposes a few exact
replacements. They go into a copy of the app, the copy is compiled, and a visitor with the same errand opens it.
Only a change that makes that second visit clearly better is delivered; the app itself is never touched here.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src.process_hidden import run_hidden
from src.test_users import apps

logger = logging.getLogger(__name__)

_SOURCE = {".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".html", ".css", ".vue", ".svelte", ".json"}
_SKIP = re.compile(r"(^|/)(node_modules|\.venv|\.git|dist|build|assets|vendor|tests?|docs|hoard_link|hoard-commons|legacy_tests)(/|$)|\.min\.|\.test\.|package-lock|faustus-plugin")
MAX_EDITS = 6
MAX_CONTEXT = 26_000

ASK = """You fix interface problems in a local app. A person who had never seen it tried one errand and got stuck. You get what they did, where
they got stuck and the parts of the source that draw that screen.

Propose the smallest change that would have got them through: a clearer label, a message where they were looking, a default, a control that
works, focus where it belongs. Keep the app's own style and helpers. Every visible text exists in Spanish and in English: change both.
Never remove or hide a function, add dependencies or touch stored data.

Answer with one JSON object:
{"possible": true|false, "why": "what was wrong, one sentence", "summary_es": "…", "summary_en": "…",
 "edits": [{"file": "path as given", "find": "exact text that appears once in that file", "replace": "…"}]}
If the source you see is not enough to be sure, answer possible: false and say what is missing."""


class NoMend(Exception):
    """There is no change to offer; the message says why."""


def _files(folder: Path) -> List[Path]:
    out = run_hidden(["git", "-C", str(folder), "ls-files"], capture_output=True, text=True, timeout=30)
    rows = [folder / name for name in out.stdout.splitlines() if Path(name).suffix in _SOURCE and not _SKIP.search(name)]
    return [path for path in rows if path.is_file() and path.stat().st_size < 600_000]


def sources(folder: Path, diary: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The pieces of source around the texts of the snag: ``(file, excerpt)``, the most telling first."""
    snag = diary["snag"]
    steps = [step for step in diary["steps"] if snag["first"] - 1 <= step["n"] <= snag["last"]]
    wanted: Dict[str, float] = {}
    contents = {}
    for path in _files(folder):
        try:
            contents[path.relative_to(folder).as_posix()] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    everything = "\n".join(contents.values())
    for step in steps:
        near = 3.0 if step["n"] == snag["focus"] else 1.0
        for text, weight in [(step.get("label") or "", near), *((item, 3.0) for item in step.get("unclear") or [])]:
            for part in re.split(r"\s{2,}|[·›|«»]", text):
                part = part.strip()
                while len(part) >= 8 and part not in everything and " " in part:
                    part = part.rsplit(" ", 1)[0]            # a label and its hint are read together and written apart
                if len(part) >= 4:
                    wanted[part] = max(wanted.get(part, 0), weight)
    keys: Dict[str, float] = {}
    for text, weight in wanted.items():                      # the label lives in a table of texts: follow its key
        for body in contents.values():
            for match in re.finditer(r"['\"]?([\w.$-]{3,60})['\"]?\s*:\s*['\"`]" + re.escape(text), body):
                keys[match[1]] = max(keys.get(match[1], 0), weight)
    spots: List[Tuple[float, str, int]] = []
    for text, weight in [*wanted.items(), *((key, weight * 1.5) for key, weight in keys.items())]:
        rare = max(1, everything.count(text)) ** 0.5         # a word that is everywhere tells little
        for name, body in contents.items():
            spots += [(weight / rare, name, match.start()) for match in list(re.finditer(re.escape(text), body))[:4]]
    spots.sort(key=lambda spot: -spot[0])
    out: List[Tuple[str, str]] = []
    seen: Dict[str, List[range]] = {}
    room = MAX_CONTEXT
    for _, name, at in spots:
        lines = contents[name].split("\n")
        row = contents[name].count("\n", 0, at)
        if any(row in span for span in seen.get(name, [])):
            continue
        span = range(max(0, row - 35), min(len(lines), row + 45))
        text = "\n".join(line[:400] for line in lines[span.start:span.stop])
        if len(text) > room:
            continue
        room -= len(text)
        seen.setdefault(name, []).append(span)
        out.append((name, text))
        if room < 1500 or len(out) >= 9:
            break
    return out


def _story(diary: Dict[str, Any]) -> str:
    from src.test_users.film import step_words
    lines = [f"App: {diary['app_name']}. Errand: {diary['errand']['text']}", f"Snag: {diary['snag']['text']['en']}", "", "Steps:"]
    for step in diary["steps"]:
        mark = ">>" if diary["snag"]["first"] <= step["n"] <= diary["snag"]["last"] else "  "
        lines.append(f"{mark} {step['n']}. {step_words(step, 'en')} on {step['url']}. Expected: {step.get('expects') or '-'}. "
                     + ("Something changed." if step.get("effect") else "Nothing happened.") + (f" Did not understand: {step['unclear']}" if step.get("unclear") else ""))
    return "\n".join(lines)


def propose(ask: Callable[[str, str], str], checkout: apps.Checkout, diary: Dict[str, Any]) -> Dict[str, Any]:
    """The model's edits, checked against the files. Raises :class:`NoMend`."""
    found = sources(checkout.folder, diary)
    if not found:
        raise NoMend("The texts of that screen are not in the app's source")
    allowed = {name for name, _ in found}
    prompt = _story(diary) + "\n\n" + "\n\n".join(f"=== {name}\n{text}" for name, text in found)
    wrong = ""
    for _ in range(2):
        raw = ask(ASK, prompt + (f"\n\nYour last answer could not be used: {wrong}" if wrong else ""))
        match = re.search(r"\{.*\}", raw or "", re.S)
        try:
            data = json.loads(match[0]) if match else {}
        except ValueError:
            wrong = "it was not one JSON object"
            continue
        if data.get("possible") is False:
            raise NoMend(str(data.get("why") or "The model does not see a safe change")[:300])
        wrong = _check(checkout.folder, data.get("edits"), allowed)
        if not wrong:
            return {"why": str(data.get("why") or "")[:300], "summary": {"es": str(data.get("summary_es") or "")[:300], "en": str(data.get("summary_en") or "")[:300]},
                    "edits": [{key: str(edit[key]) for key in ("file", "find", "replace")} for edit in data["edits"]]}
    raise NoMend(f"The proposed change could not be applied: {wrong}")


def _check(folder: Path, edits: Any, allowed: set) -> str:
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        return f"edits must be a list of 1 to {MAX_EDITS}"
    for edit in edits:
        if not isinstance(edit, dict) or not all(isinstance(edit.get(key), str) for key in ("file", "find", "replace")):
            return "each edit needs file, find and replace"
        if edit["file"] not in allowed:
            return f"{edit['file']} is not one of the files given"
        if not edit["find"].strip() or edit["find"] == edit["replace"]:
            return "find is empty or equal to replace"
        times = (folder / edit["file"]).read_text(encoding="utf-8").count(edit["find"])
        if times != 1:
            return f"find appears {times} times in {edit['file']}"
    return ""


def copy_with(checkout: apps.Checkout, edits: List[Dict[str, str]], target: Path) -> apps.Checkout:
    """A copy of the app with the edits in and compiled."""
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(checkout.folder, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    for edit in edits:
        path = target / edit["file"]
        body = path.read_text(encoding="utf-8")
        path.write_text(body.replace(edit["find"], edit["replace"], 1), encoding="utf-8", newline="")
    copied = apps.read_checkout(target)
    if copied is None:
        raise NoMend("The copy of the app is not readable")
    try:
        apps.prepare(copied, target.parent / "mend.log", rebuild=any(Path(edit["file"]).suffix != ".py" for edit in edits))
    except apps.AppError as exc:
        raise NoMend(f"With the change the app does not compile: {exc}"[:300]) from exc
    return copied


def patch(copied: apps.Checkout) -> str:
    """What changed, compiled page included when the app keeps it in its repository."""
    git = ["git", "-C", str(copied.folder), "-c", "core.autocrlf=false"]
    run_hidden([*git, "add", "-A"], check=True, capture_output=True, timeout=60)
    out = run_hidden([*git, "diff", "--cached", "--binary", "HEAD"], check=True, capture_output=True, timeout=60)
    return out.stdout.decode("utf-8", "surrogateescape")


def better(before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """The second visit gets there, and hurts clearly less than the first."""
    if not after.get("done") or after["measures"]["wrong_belief"]:
        return False
    first, second = (before.get("snag") or {}).get("points", 0), (after.get("snag") or {}).get("points", 0)
    return not before.get("done") or second <= first - 3


def mend(ask: Callable[[str, str], str], again: Callable[[apps.Checkout], Dict[str, Any]], checkout: apps.Checkout, diary: Dict[str, Any], work: Path) -> Dict[str, Any]:
    """Propose, try and measure. ``again(copy)`` repeats the visit and returns its record."""
    offer = propose(ask, checkout, diary)
    try:
        copied = copy_with(checkout, offer["edits"], work / "app")
        second = again(copied)
        if second.get("state") != "done" or not second.get("diary"):
            raise NoMend(f"The app with the change could not be visited: {second.get('error') or second.get('state')}"[:300])
        if not better(diary, second["diary"]):
            raise NoMend("With the change, the second visitor got stuck as well")
        return {**offer, "patch": patch(copied), "second": second["id"], "second_measures": second["measures"]}
    finally:
        shutil.rmtree(work, ignore_errors=True)
