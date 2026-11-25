"""agent_tools/image_inspect_tool.py — the `inspect_image` tool.

One tool, `{action, ...}` (same shape `pdf_ops`/`git_tools` use for a
multi-action surface), so a single schema covers a targeted look at one image
region instead of trusting the generic "Describe this image in detail"
caption a configured Vision model produces for a text-only main model. See
`src.image_inspection` for the pure crop/rotate/zoom/enhance/grid/shapes
logic this wrapper drives, and `src.document_processor.
analyze_image_with_vl_prompt` for the model call itself.

Actions: ``ask`` (default, a specific question about the processed image),
``count`` (how many of something, tile by tile and in one look),
``view`` (just return the crop), ``shapes`` (local, model-free circle/
rectangle/line detection), ``compare`` (two images, one question),
``grid_locate`` (overlay a lettered/numbered grid and ask which cells match).

Every action that can reach a model chooses one of two paths: when the
model running THIS turn can already see images, the processed image is
attached to the tool result directly (the main model examines it on its own
next turn, same as `read_file` on a picture); otherwise the configured
Vision model is asked the caller's own question via
`analyze_image_with_vl_prompt` — never the generic caption. Every result
also carries the local "measurements" (region used, rotation, grid, whether
the image was downscaled) regardless of which path answered.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from src import image_inspection as ii

logger = logging.getLogger(__name__)

_LITERAL_INSTRUCTIONS = (
    "You are examining a SPECIFIC image closely, not writing a general caption. "
    "Be literal about exactly what you see; say \"unclear\" rather than guessing "
    "when something is ambiguous or you cannot tell. When you describe where "
    "something is, give its position as a fraction of the shown image (e.g. "
    "\"about 30% from the left, 50% from the top\"), or by the labelled grid "
    "cell it falls in if a grid is overlaid."
)


def _args(content: Any) -> Dict[str, Any]:
    raw = (content or "").strip() if isinstance(content, str) else content
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_image(args: Dict[str, Any], *, suffix: str = "") -> "ii.LoadedImage":
    path = args.get(f"path{suffix}")
    url = args.get(f"url{suffix}")
    if path and url:
        raise ii.InspectImageError(f"inspect_image: provide either `path{suffix}` or `url{suffix}`, not both")
    if url:
        return ii.load_from_url(str(url))
    if path:
        page = args.get(f"page{suffix}")
        dpi = args.get(f"dpi{suffix}") or ii.DEFAULT_PDF_DPI
        return ii.load_from_path(str(path), page=int(page) if page else None, dpi=int(dpi))
    raise ii.InspectImageError(f"inspect_image: `path{suffix}` or `url{suffix}` is required")


def _process_args(args: Dict[str, Any], *, suffix: str = "") -> Dict[str, Any]:
    return {
        "region": args.get(f"region{suffix}"),
        "units": args.get(f"units{suffix}") or args.get("units") or "fraction",
        "rotate": float(args.get(f"rotate{suffix}") or 0.0),
        # Image B of a `compare` is magnified like A unless `zoom_b` says otherwise.
        "zoom": args.get(f"zoom{suffix}") if f"zoom{suffix}" in args else args.get("zoom"),
        "max_side": args.get(f"max_side{suffix}"),
        "enhance": args.get(f"enhance{suffix}"),
    }


def _measurements(loaded: "ii.LoadedImage", proc: "ii.ProcessResult") -> Dict[str, Any]:
    out = {
        "source": loaded.source,
        "engine": loaded.engine,
        "region_used": list(proc.region_used),
        "rotate": proc.rotate,
        "zoom": proc.zoom,
        "enhanced": proc.enhanced,
        "grid": list(proc.grid) if proc.grid else None,
        "original_size": list(proc.original_size),
        "output_size": list(proc.output_size),
        "downscaled": proc.downscaled,
        "mapping_note": proc.mapping_note,
    }
    if loaded.page:
        out["page"] = loaded.page
    return out


def _downscale_warning(proc: "ii.ProcessResult") -> str:
    if not proc.downscaled:
        return ""
    return (f" [note: the image was downscaled to {proc.output_size[0]}x{proc.output_size[1]}px "
            "to stay within the size limit]")


def _vision_max_side_limit() -> int:
    """The most a caller may ask for with max_side when the Vision model
    answers (vision_max_side_limit, 1600 px by default)."""
    try:
        from src.settings import get_setting
        return max(_vision_max_side(), min(int(get_setting("vision_max_side_limit", 1600) or 1600), 4096))
    except Exception:  # noqa: BLE001
        return 1600


def _vision_min_side() -> int:
    """Longest side a crop is enlarged to before the Vision model sees it
    (vision_min_side, 1024 px by default; 0 = never)."""
    try:
        from src.settings import get_setting
        return max(0, min(int(get_setting("vision_min_side", 1024) or 0), 4096))
    except Exception:  # noqa: BLE001
        return 1024


def _vision_runs_locally(model_override: Optional[str]) -> bool:
    """Whether the vision model that will answer is served from this machine
    (a loopback URL). A local vision model pays for every extra pixel in
    prefill time (a CPU-only one reads ~35 tokens/s), and the local Qwen-VL
    family already resamples small images itself: measured on the same 453 px
    crop it read the words at native size, while 3x cost it ~40 s more per
    question. So enlargement is for remote and client-route models only."""
    try:
        from urllib.parse import urlparse
        from src.document_processor import _load_vl_settings, _resolve_vl_model
        name = model_override or str(_load_vl_settings().get("vision_model") or "")
        url = str(_resolve_vl_model(name)[0] or "")
        if url.startswith("faustus-cli://"):
            return False
        host = (urlparse(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
    except Exception:  # noqa: BLE001 - unknown: treat as remote (enlarge)
        return False


def _enlarge_small(image: Any, min_side: int, max_side: int) -> Tuple[Any, float]:
    """`image` scaled up so its longest side reaches `min_side` (never past
    `max_side`, never more than 4x), and the factor used (1.0 = unchanged).
    Vision encoders read small text badly at its native size: live, a
    453x288 crop of handwriting came back as invented words, and the same
    crop at 3x was read correctly."""
    try:
        w, h = image.size
    except Exception:  # noqa: BLE001
        return image, 1.0
    longest = max(w, h)
    if not min_side or longest <= 0 or longest >= min_side:
        return image, 1.0
    target = min(min_side, max_side or min_side)
    factor = min(target / float(longest), 4.0)
    if factor <= 1.05:
        return image, 1.0
    from PIL import Image as _PILImage
    return image.resize((max(1, round(w * factor)), max(1, round(h * factor))), _PILImage.LANCZOS), factor


def _vision_max_side() -> int:
    try:
        from src.settings import get_setting
        return max(256, min(int(get_setting("vision_max_side", 1280) or 1280), 4096))
    except Exception:  # noqa: BLE001
        return 1280


def _main_model_can_see(ctx: Dict[str, Any]) -> bool:
    """The same check the loop uses to decide whether a tool-result image is
    attached or described: the endpoint's reported capability first
    (`model_supports_vision`), the name only when there is no endpoint.

    The name alone was wrong live: a text-only 27B served by llama.cpp under
    a family name the heuristic counts as multimodal got the raw image
    "attached", which it could not see, instead of the Vision model's answer
    to the question.
    """
    model = str((ctx or {}).get("turn_model") or "").strip()
    if not model:
        return False
    endpoint = str((ctx or {}).get("turn_endpoint_url") or "").strip()
    try:
        if endpoint:
            from src.chat_helpers import model_supports_vision
            return bool(model_supports_vision(model, endpoint))
        from src.chat_helpers import is_vision_model
        return bool(is_vision_model(model))
    except Exception:  # noqa: BLE001
        return False


async def _ask_vision_model(images: List[Tuple[bytes, str]], prompt: str, owner: Optional[str],
                             model_override: Optional[str]) -> Dict[str, str]:
    from src.document_processor import analyze_image_with_vl_prompt
    return await asyncio.to_thread(analyze_image_with_vl_prompt, images, prompt, owner, model_override)


def _images_payload(*imgs_and_mimes: Tuple[str, str]) -> List[Dict[str, str]]:
    return [{"data": b64, "mimeType": mime} for b64, mime in imgs_and_mimes]


def _b64_to_bytes(b64: str) -> bytes:
    return base64.b64decode(b64)


# ---------------------------------------------------------------------------
# saving the crop that was shown (view / compare `save_to`)
# ---------------------------------------------------------------------------

_SAVED_BY = "inspect_image"


def _save_target(raw: Any) -> str:
    """The resolved absolute `save_to`, inside the roots the caller may write
    to (a confined worker: its declared write_paths or its workspace)."""
    from src.tool_execution import _resolve_tool_path
    try:
        return _resolve_tool_path(str(raw), write=True)
    except ValueError as exc:
        raise ii.InspectImageError(f"inspect_image: save_to: {exc}") from exc


def _crop_name(loaded: "ii.LoadedImage", proc: "ii.ProcessResult") -> str:
    """Stem naming the source, the crop box (fractions of the original, in
    thousandths) and the zoom, so the name alone says what was looked at."""
    base = os.path.splitext(os.path.basename(str(loaded.source).split("#", 1)[0]))[0]
    stem = re.sub(r"[^\w.-]+", "_", base) or "image"
    box = "-".join(f"{round(v * 1000):04d}" for v in proc.region_used)
    page = f"_p{loaded.page}" if loaded.page else ""
    return f"{stem[:60]}{page}_box{box}_z{proc.zoom:g}"


def _save_crop(target: str, name: str, image: Any, meta: Dict[str, Any], overwrite: bool) -> Dict[str, Any]:
    """Write `image` as PNG plus a `.json` next to it with what was looked at.
    `target` ending in .png is the exact file; anything else is a folder and
    `name` becomes the file name. An existing different file is never replaced
    unless `overwrite` is true."""
    png = target if target.lower().endswith(".png") else os.path.join(target, name + ".png")
    sidecar = os.path.splitext(png)[0] + ".json"
    b64, _mime = ii.image_to_b64(image)
    data = _b64_to_bytes(b64)
    digest = hashlib.sha256(data).hexdigest()
    # Check both files before writing either. The .json follows the PNG's rule and
    # one more: only a .json this tool wrote is ever replaced (a package.json
    # next to package.png is not ours, with or without overwrite).
    if os.path.exists(png) and not overwrite:
        with open(png, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != digest:
                raise ii.InspectImageError(
                    f"inspect_image: {png} already exists with other content; give another save_to "
                    "name or pass overwrite=true")
    if os.path.exists(sidecar):
        record = _read_sidecar(sidecar)
        if record is None:
            raise ii.InspectImageError(
                f"inspect_image: {sidecar} already exists and was not written by inspect_image; "
                "give another save_to name (overwrite never replaces it)")
        if not overwrite and record.get("sha256") != digest:
            raise ii.InspectImageError(
                f"inspect_image: {sidecar} describes another crop; give another save_to name or pass overwrite=true")
    os.makedirs(os.path.dirname(png), exist_ok=True)
    record = {"saved_by": _SAVED_BY, "sha256": digest, "size": list(image.size), **meta}
    with open(png, "wb") as fh:
        fh.write(data)
    with open(sidecar, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False, indent=2)
    return {"path": png, "json": sidecar, "sha256": digest, "size": list(image.size)}


def _read_sidecar(path: str) -> Optional[Dict[str, Any]]:
    """The record of a .json this tool wrote, or None for any other file."""
    try:
        with open(path, encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("saved_by") == _SAVED_BY else None


def _crop_meta(loaded: "ii.LoadedImage", proc: "ii.ProcessResult", **extra: Any) -> Dict[str, Any]:
    box_px = ii.fraction_to_px(proc.region_used, proc.original_size)
    return {"source": loaded.source, "region_used": list(proc.region_used), "box_px": list(box_px),
            "original_size": list(proc.original_size), "zoom": proc.zoom, "rotate": proc.rotate,
            "enhanced": proc.enhanced, "grid": list(proc.grid) if proc.grid else None,
            "downscaled": proc.downscaled, **extra}


def _saved_note(saved: List[Dict[str, Any]]) -> str:
    return " Saved: " + "; ".join(f"{s['path']} (+ {os.path.basename(s['json'])})" for s in saved) + "."


async def _action_unsave(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Undo `save_to`: delete a PNG this tool saved and its `.json`. Only a
    file whose sidecar says inspect_image wrote it, with the same hash."""
    raw = args.get("path")
    if not raw:
        raise ii.InspectImageError("inspect_image unsave: `path` of the saved PNG is required")
    png = _save_target(raw)
    sidecar = os.path.splitext(png)[0] + ".json"
    record = _read_sidecar(sidecar) or {}
    try:
        with open(png, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        digest = ""
    if record.get("sha256") != digest or not digest:
        raise ii.InspectImageError(
            f"inspect_image unsave: {raw} is not an unchanged crop saved by inspect_image; nothing deleted")
    os.remove(png)
    os.remove(sidecar)
    return {"output": f"inspect_image unsave: removed {png} and {os.path.basename(sidecar)}.",
            "exit_code": 0, "removed": [png, sidecar]}


# ---------------------------------------------------------------------------
# ask
# ---------------------------------------------------------------------------

async def _action_ask(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    owner = ctx.get("owner") if isinstance(ctx, dict) else None
    question = str(args.get("question") or "").strip() or (
        "Describe exactly what is visible in this image: any text, marks, symbols or "
        "annotations, and where each one is."
    )
    loaded = _load_image(args)
    pargs = _process_args(args)
    sees = await asyncio.to_thread(_main_model_can_see, ctx)
    if not sees and pargs.get("max_side"):
        # A caller may ask for more than the default, but not without bound:
        # live (exam run 21) max_side=2400 made every question on a CPU
        # vision model take three and a half minutes instead of one.
        limit = _vision_max_side_limit()
        try:
            if int(pargs["max_side"]) > limit:
                pargs["max_side"] = limit
        except (TypeError, ValueError):
            pargs["max_side"] = _vision_max_side()
    if not sees and not pargs.get("max_side"):
        # What goes to the Vision model is capped (vision_max_side, 1280 px
        # by default): a CPU-only vision model spent up to four minutes per
        # full scanned page. Crop a region for detail, or pass max_side.
        pargs["max_side"] = _vision_max_side()
    proc = ii.process(loaded.image, grid=args.get("grid"), **pargs)
    measurements = _measurements(loaded, proc)
    warn = _downscale_warning(proc)

    if sees:
        b64, mime = ii.image_to_b64(proc.image)
        text = (f"inspect_image: processed view of {loaded.source} attached "
                f"(region {measurements['region_used']} of the original) — "
                f"look at it to answer: {question}{warn}")
        return {"output": text, "exit_code": 0, "images": _images_payload((b64, mime)),
                "answered_by": "main_model", "measurements": measurements}

    model_override = str(args.get("model") or "").strip() or None
    min_side = 0 if await asyncio.to_thread(_vision_runs_locally, model_override) else _vision_min_side()
    vision_image, enlarged = _enlarge_small(proc.image, min_side,
                                            int(pargs.get("max_side") or _vision_max_side()))
    if enlarged > 1.0:
        measurements["enlarged_for_vision"] = round(enlarged, 2)
    b64, mime = ii.image_to_b64(vision_image)
    prompt = f"{_LITERAL_INSTRUCTIONS}\n\nQuestion: {question}"
    result = await _ask_vision_model([(_b64_to_bytes(b64), mime)], prompt, owner, model_override)
    text = str(result.get("text") or "")
    model_used = str(result.get("model") or "")
    if not model_used:
        # analyze_image_with_vl_prompt's own bracketed notes ("[No vision
        # model configured ...]", "[Vision is disabled ...]") already say
        # exactly what's wrong and how to fix it (Settings -> Vision).
        return {"output": f"{text}{warn}", "exit_code": 0, "answered_by": "none",
                "measurements": measurements}
    hint = _transcription_hint(loaded, question, args, text)
    session = str((ctx or {}).get("session_id") or "")
    region = tuple(measurements.get("region_used") or (0.0, 0.0, 1.0, 1.0))
    earlier = _earlier_on_region(session, str(loaded.source), region)
    _record_region(session, str(loaded.source), region, question, text)
    return {"output": f"[{model_used}] {text}{warn}{earlier}{hint}", "exit_code": 0,
            "answered_by": model_used, "measurements": measurements}


# What the vision model already said about (almost) the same region of the
# same image in this session. Live (exam run 25): across resumed legs the
# model asked again and again about the same four frames and the same table,
# worded differently each time (so the exact-repeat ledger never fired), and
# got different counts each time ("1 person" in The Last Supper, then 13).
# Putting the earlier answers next to the new one shows the repetition and
# the disagreement in one place.
_REGION_NOTES: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
_REGION_NOTES_MAX_SESSIONS = 64
_REGION_NOTES_PER_SESSION = 60


def _region_iou(a: Tuple[float, ...], b: Tuple[float, ...]) -> float:
    try:
        ax0, ay0, ax1, ay1 = (float(v) for v in a)
        bx0, by0, bx1, by1 = (float(v) for v in b)
    except (TypeError, ValueError):
        return 0.0
    ix = max(0.0, min(ax1, bx1) - max(ax0, bx0))
    iy = max(0.0, min(ay1, by1) - max(ay0, by0))
    inter = ix * iy
    union = (ax1 - ax0) * (ay1 - ay0) + (bx1 - bx0) * (by1 - by0) - inter
    return inter / union if union > 0 else 0.0


def _earlier_on_region(session: str, source: str, region: Tuple[float, ...], limit: int = 3) -> str:
    if not session:
        return ""
    notes = [n for n in _REGION_NOTES.get(session, [])
             if n["source"] == source and _region_iou(n["region"], region) >= 0.5]
    if not notes:
        return ""
    lines = []
    for n in reversed(notes[-limit:]):
        q = " ".join(n["question"].split())[:140]
        a = " ".join(n["answer"].split())[:240]
        lines.append(f"  - asked: {q}\n    answer: {a}")
    more = f" ({len(notes)} earlier questions in all)" if len(notes) > limit else ""
    return ("\n\n[inspect_image: earlier in this session, on (almost) the same region of this image"
            f"{more}:\n" + "\n".join(lines) + "\nIf these answers disagree with the one above, the "
            "vision model cannot settle it: stop asking about this region, take what the human "
            "transcription says, or mark it as uncertain and move on.]")


def _record_region(session: str, source: str, region: Tuple[float, ...], question: str, answer: str) -> None:
    if not session or not answer:
        return
    notes = _REGION_NOTES.pop(session, [])
    notes.append({"source": source, "region": tuple(region), "question": str(question or ""),
                  "answer": str(answer or "")})
    _REGION_NOTES[session] = notes[-_REGION_NOTES_PER_SESSION:]
    while len(_REGION_NOTES) > _REGION_NOTES_MAX_SESSIONS:
        _REGION_NOTES.popitem(last=False)


_TRANSCRIBE_Q_RE = re.compile(r"\btranscri|\bliteral|\bword by word|\bpalabra por palabra", re.IGNORECASE)


def _nearby_transcriptions(loaded: "ii.LoadedImage") -> List[str]:
    """Human transcriptions (*transcri*.md/.txt) in the image's folder or its
    parent, one level deep, sorted."""
    try:
        from src.image_inspection import resolve_path
        src_path = resolve_path(str(loaded.source))
    except Exception:  # noqa: BLE001 - a url or an unresolved path: none
        return []
    base = os.path.dirname(src_path)
    found = []
    from src.worker_file_scope import current

    scope = current()
    for root in {base, os.path.dirname(base)}:
        if scope and not scope.readable(root):
            continue
        try:
            for dirpath, dirs, files in os.walk(root):
                if scope:
                    dirs[:] = [name for name in dirs if scope.readable(os.path.join(dirpath, name))]
                if dirpath.count(os.sep) - root.count(os.sep) > 1:
                    if scope:
                        dirs.clear()
                    continue
                for name in files:
                    low = name.lower()
                    if ("transcri" in low or "transcript" in low) and low.endswith((".md", ".txt")):
                        candidate = os.path.join(dirpath, name)
                        if scope is None or scope.readable(candidate):
                            found.append(candidate)
        except Exception:  # noqa: BLE001
            continue
    return sorted(set(found))


_QUOTED_TERM_RE = re.compile(r"[\"\u201c\u00ab']([^\"\u201d\u00bb'\n]{2,40})[\"\u201d\u00bb']")
_CAP_WORD_RE = re.compile(r"(?<![.!?]\s)(?<!^)\b([A-Z\u00c0-\u00dd][a-z\u00e0-\u00ff]{3,})\b")


def _matching_transcription_lines(path: str, question: str, answer: str, limit: int = 8) -> List[str]:
    """Lines of the transcription that contain a term the question quotes
    (or a capitalised name it uses mid-sentence) or one the vision answer
    quotes. A term that matches more than 3 lines is too common to point
    at anything and is dropped."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = [ln.rstrip() for ln in fh.read(200_000).splitlines()]
    except OSError:
        return []
    terms = {t.strip() for t in _QUOTED_TERM_RE.findall(question or "") + _QUOTED_TERM_RE.findall(answer or "")}
    terms |= set(_CAP_WORD_RE.findall(question or ""))
    picked: List[str] = []
    for term in sorted(t for t in terms if len(t) >= 3):
        rx = re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE)
        idx = [i for i, ln in enumerate(lines) if ln.strip() and rx.search(ln)]
        if not idx or len(idx) > 3:
            continue
        for i in idx:
            # A table row brings its whole table: live (run 25) the question
            # named the column headers and only the header line was quoted.
            block = [i]
            if lines[i].lstrip().startswith("|"):
                j = i + 1
                while j < len(lines) and lines[j].lstrip().startswith("|"):
                    block.append(j)
                    j += 1
            for k in block:
                h = lines[k].strip()
                if h and h not in picked and not re.fullmatch(r"\|?[\s:|-]+\|?", h):
                    picked.append(h)
    return picked[:limit]


def _transcription_hint(loaded: "ii.LoadedImage", question: str, args: Dict[str, Any],
                        answer: str = "") -> str:
    """Point the model at the human transcription next to the image.

    Live (exam runs 13-21) a text-only model re-transcribed, crop by crop, a
    page whose transcription it had already read — minutes per crop on a
    CPU vision model, whose reading is the worse of the two. In run 24 it
    went further: the vision model miscounted the arrows of a line, and the
    deliverable declared the human transcription wrong. So when the
    transcription has the lines the question is about, they are quoted
    right under the vision answer; for any other transcription-like
    question the plain pointer is given."""
    if str(args.get("action") or "ask").lower() != "ask":
        return ""
    found = _nearby_transcriptions(loaded)
    if not found:
        return ""
    base = os.path.dirname(os.path.dirname(found[0]))
    rel = os.path.relpath(found[0], base) if base else found[0]
    transcribing = bool(_TRANSCRIBE_Q_RE.search(question or ""))
    lines = _matching_transcription_lines(found[0], question, answer, limit=30 if transcribing else 8)
    if lines and transcribing:
        quoted = "\n".join(f"  {ln[:200]}" for ln in lines)
        return (f"\n\n[inspect_image: this is already transcribed by a person ({rel}); the "
                f"matching part:\n{quoted}\nUse that text, not the vision reading above, for the "
                "wording. Ask inspect_image action=\"unlisted\" with text_path only for what it "
                "leaves out (marks, circles, symbols, positions).]")
    if lines:
        quoted = "\n".join(f"  {ln[:200]}" for ln in lines)
        return (f"\n\n[inspect_image: the human transcription ({rel}) has these lines for what "
                f"you asked:\n{quoted}\nWhere the vision reading above differs, trust the "
                "transcription for words and for counts of written signs (arrows, marks, letters); "
                "use the vision model only for what the transcription leaves out.]")
    if not _TRANSCRIBE_Q_RE.search(question or ""):
        return ""
    return (f"\n\n[inspect_image: a human transcription exists ({rel}). The vision model's reading "
            "above is less reliable than it for text; rely on the transcription for wording, and "
            "ask inspect_image action=\"unlisted\" with text_path for only what it leaves out "
            "(marks, circles, symbols, positions).]")


# ---------------------------------------------------------------------------
# view
# ---------------------------------------------------------------------------

async def _action_view(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    if args.get("save_to") and (ctx or {}).get("turn_model") and not await asyncio.to_thread(_main_model_can_see, ctx):
        # The Vision model answers instead; the crop is still kept as asked.
        saved = _view_save(args, _load_image(args))
        out = await _action_view({k: v for k, v in args.items() if k != "save_to"}, ctx)
        out["saved"] = saved
        out["output"] = str(out.get("output") or "") + _saved_note(saved)
        return out
    if (ctx or {}).get("turn_model") and not await asyncio.to_thread(_main_model_can_see, ctx):
        # The turn's model cannot see the crop it would be handed; the loop
        # would caption it with a generic prompt. Seen live: a text-only 27B
        # called `view` over and over on a scanned page, each time getting a
        # general description instead of an answer. Ask the Vision model the
        # literal question instead, and say how to do better.
        # The size a blind model asks for in `view` is meant for its own
        # eyes, not for the Vision model: live, max_side=2400 on a full page
        # kept a CPU-only vision model busy for over nine minutes.
        capped = min(int(args.get("max_side") or _vision_max_side()), _vision_max_side())
        out = await _action_ask({**args, "max_side": capped, "question": str(args.get("question") or "").strip() or (
            "Transcribe every piece of text in this region exactly, then list every drawing, "
            "mark, circle, arrow or symbol with its position as fractions of the image.")}, ctx)
        out["output"] = (
            "(Your model cannot see images, so `view` was answered by the Vision model. "
            "Ask it specific questions with action=\"ask\" and a small `region` for details; "
            "use action=\"shapes\" to measure where marks are.)\n" + str(out.get("output") or "")
        )
        return out
    loaded = _load_image(args)
    pargs = _process_args(args)
    proc = ii.process(loaded.image, grid=args.get("grid"), **pargs)
    measurements = _measurements(loaded, proc)
    warn = _downscale_warning(proc)
    b64, mime = ii.image_to_b64(proc.image)
    ow, oh = proc.output_size
    text = (f"inspect_image view: {loaded.source} — {ow}x{oh}px crop, region "
            f"{measurements['region_used']} of the original ({proc.original_size[0]}x"
            f"{proc.original_size[1]}px). {proc.mapping_note}{warn}")
    out = {"output": text, "exit_code": 0, "images": _images_payload((b64, mime)),
           "measurements": measurements}
    if args.get("save_to"):
        out["saved"] = _view_save(args, loaded, proc)
        out["output"] += _saved_note(out["saved"])
    return out


def _view_save(args: Dict[str, Any], loaded: "ii.LoadedImage",
               proc: Optional["ii.ProcessResult"] = None) -> List[Dict[str, Any]]:
    target = _save_target(args["save_to"])
    proc = proc or ii.process(loaded.image, grid=args.get("grid"), **_process_args(args))
    return [_save_crop(target, _crop_name(loaded, proc), proc.image, _crop_meta(loaded, proc, action="view"),
                       bool(args.get("overwrite")))]


# ---------------------------------------------------------------------------
# shapes
# ---------------------------------------------------------------------------

async def _action_shapes(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    loaded = _load_image(args)
    pargs = _process_args(args)
    result = ii.shapes_pipeline(
        loaded, frame=args.get("frame"), frame_units=args.get("frame_units") or "fraction",
        annotate=bool(args.get("annotate", True)), **pargs,
    )
    images = []
    annotated_mime = result.pop("annotated_mime", "image/png")
    annotated_b64 = result.pop("annotated_b64", None)
    if annotated_b64:
        images = _images_payload((annotated_b64, annotated_mime))
    n = len(result.get("shapes") or [])
    text = f"inspect_image shapes: {loaded.source} — {n} shape(s) found (engine: {result['engine']})."
    if result.get("warning"):
        text += f" {result['warning']}"
    out = {"output": text, "exit_code": 0, "answered_by": "local", "source": loaded.source,
           **result}
    if images:
        out["images"] = images
    return out


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------

async def _action_compare(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    owner = ctx.get("owner") if isinstance(ctx, dict) else None
    question = str(args.get("question") or "").strip() or (
        "Are the two marked/cropped objects the same kind of thing? Describe any difference."
    )
    loaded_a = _load_image(args)
    loaded_b = _load_image(args, suffix="_b")
    proc_a = ii.process(loaded_a.image, grid=args.get("grid"), **_process_args(args))
    proc_b = ii.process(loaded_b.image, grid=args.get("grid_b"), **_process_args(args, suffix="_b"))

    img_a, img_b = proc_a.image, proc_b.image
    point = args.get("point")
    if args.get("crosshair") and isinstance(point, (list, tuple)) and len(point) == 2:
        img_a = ii.draw_crosshair(img_a, (float(point[0]), float(point[1])))
        img_b = ii.draw_crosshair(img_b, (float(point[0]), float(point[1])))

    measurements = {"a": _measurements(loaded_a, proc_a), "b": _measurements(loaded_b, proc_b)}
    warn = _downscale_warning(proc_a) or _downscale_warning(proc_b)
    saved: List[Dict[str, Any]] = []
    if args.get("save_to"):
        target = _save_target(args["save_to"])
        crosshair = bool(args.get("crosshair") and point)
        names = {"a": _crop_name(loaded_a, proc_a) + "_a", "b": _crop_name(loaded_b, proc_b) + "_b"}
        if target.lower().endswith(".png"):
            targets = {"a": target[:-4] + "_a.png", "b": target[:-4] + "_b.png"}
        else:
            targets = {"a": target, "b": target}
        for side, loaded, proc, img in (("a", loaded_a, proc_a, img_a), ("b", loaded_b, proc_b, img_b)):
            saved.append(_save_crop(targets[side], names[side], img,
                                    _crop_meta(loaded, proc, action="compare", side=side.upper(),
                                               crosshair=crosshair),
                                    bool(args.get("overwrite"))))
    note = _saved_note(saved) if saved else ""

    if await asyncio.to_thread(_main_model_can_see, ctx):
        b64a, mimea = ii.image_to_b64(img_a)
        b64b, mimeb = ii.image_to_b64(img_b)
        text = (f"inspect_image compare: image A ({loaded_a.source}) and image B "
                f"({loaded_b.source}) attached — {question}{warn}{note}")
        return {"output": text, "exit_code": 0, "images": _images_payload((b64a, mimea), (b64b, mimeb)),
                "answered_by": "main_model", "measurements": measurements, **({"saved": saved} if saved else {})}

    b64a, mimea = ii.image_to_b64(img_a)
    b64b, mimeb = ii.image_to_b64(img_b)
    prompt = (
        f"{_LITERAL_INSTRUCTIONS}\n\nYou are shown TWO images, A first then B. "
        f"Question: {question}"
    )
    model_override = str(args.get("model") or "").strip() or None
    result = await _ask_vision_model(
        [(_b64_to_bytes(b64a), mimea), (_b64_to_bytes(b64b), mimeb)], prompt, owner, model_override,
    )
    text = str(result.get("text") or "")
    model_used = str(result.get("model") or "")
    extra = {"saved": saved} if saved else {}
    if not model_used:
        return {"output": f"{text}{warn}{note}", "exit_code": 0, "answered_by": "none",
                "measurements": measurements, **extra}
    return {"output": f"[{model_used}] {text}{warn}{note}", "exit_code": 0,
            "answered_by": model_used, "measurements": measurements, **extra}


# ---------------------------------------------------------------------------
# grid_locate
# ---------------------------------------------------------------------------

async def _action_grid_locate(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    owner = ctx.get("owner") if isinstance(ctx, dict) else None
    question = str(args.get("question") or "").strip()
    if not question:
        raise ii.InspectImageError("inspect_image: grid_locate needs `question` (what to find in the grid)")
    loaded = _load_image(args)
    grid = args.get("grid") or ii.DEFAULT_GRID_DIVISIONS
    proc = ii.process(loaded.image, grid=grid, **_process_args(args))
    if not proc.grid:
        raise ii.InspectImageError("inspect_image: grid_locate could not build a grid")
    cols, rows = proc.grid
    measurements = _measurements(loaded, proc)
    warn = _downscale_warning(proc)
    last_col = ii._column_letter(cols - 1)  # noqa: SLF001 - same module, deliberate reuse
    prompt = (
        f"{_LITERAL_INSTRUCTIONS}\n\nA labelled grid is overlaid on the image: {cols} columns "
        f"(A-{last_col}, left to right) and {rows} rows (1-{rows}, top to bottom). "
        f"Which grid cell(s) contain: {question}? Answer with the cell id(s) only "
        "(e.g. \"C4\" or \"C4, D4\"), or \"unclear\" if none match."
    )

    if await asyncio.to_thread(_main_model_can_see, ctx):
        b64, mime = ii.image_to_b64(proc.image)
        text = (f"inspect_image grid_locate: {cols}x{rows} grid overlaid on {loaded.source} attached — "
                f"{prompt}{warn}")
        return {"output": text, "exit_code": 0, "images": _images_payload((b64, mime)),
                "answered_by": "main_model", "measurements": measurements,
                "grid_cells": ii.grid_cells(cols, rows)}

    b64, mime = ii.image_to_b64(proc.image)
    model_override = str(args.get("model") or "").strip() or None
    result = await _ask_vision_model([(_b64_to_bytes(b64), mime)], prompt, owner, model_override)
    text = str(result.get("text") or "")
    model_used = str(result.get("model") or "")
    if not model_used:
        return {"output": f"{text}{warn}", "exit_code": 0, "answered_by": "none", "measurements": measurements}
    cell_ids = ii.parse_cell_ids(text, cols, rows)
    matches = []
    for cid in cell_ids:
        idx = ii.cell_id_to_index(cid)
        if idx is None:
            continue
        box = ii.grid_cell_fraction_box(idx[0], idx[1], cols, rows)
        original_box = ii.remap_box_to_original(box, proc)
        matches.append({"cell": cid, "box": list(box),
                         "box_in_original": list(original_box) if original_box else None})
    return {"output": f"[{model_used}] {text}{warn}", "exit_code": 0, "answered_by": model_used,
            "measurements": measurements, "cells": matches}


_UNLISTED_PROMPT = (
    "Below is a text transcription of this image, made by someone else. Your job "
    "is the DIFFERENCE: list every visible element that the transcription does "
    "NOT capture, or gets wrong. Think of hand-drawn marks (circles, ellipses, "
    "arrows, underlines, crosses), drawings and figures, symbols and signs "
    "(including unusual numerals or glyphs), numbers, stamps, and any text it "
    "omits or misreads. For each element say what it is, where it is (fractions "
    "of the image), and what it touches or points at. Do not repeat what the "
    "transcription already says correctly.\n\nTRANSCRIPTION:\n"
)


async def _action_unlisted(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """What the image shows that a given transcription leaves out -- the
    check a transcription invites ("drawings and signs not transcribed must
    be read in the original"). One question instead of re-transcribing the
    whole page region by region, which is what a text-only model did live."""
    text = str(args.get("text") or "").strip()
    text_path = str(args.get("text_path") or "").strip()
    if not text and text_path:
        # Same workspace-confined resolution the image path gets.
        resolved = str(ii.resolve_path(text_path))
        try:
            with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            raise ii.InspectImageError(f"inspect_image: cannot read text_path {text_path!r}: {exc}")
    if not text:
        raise ii.InspectImageError(
            "inspect_image unlisted: give the transcription as `text` or `text_path`")
    question = _UNLISTED_PROMPT + text[:12000]
    extra = str(args.get("question") or "").strip()
    if extra:
        question += f"\n\nAlso: {extra}"
    return await _action_ask({**args, "question": question}, ctx)


# ---------------------------------------------------------------------------
# count
# ---------------------------------------------------------------------------

_COUNT_TILE_PROMPT = (
    "Count {what} in this picture. A red box is drawn on it: count ONLY the ones whose "
    "centre is inside the red box, and ignore every one whose centre is outside it, even "
    "if part of it shows. Count partly hidden ones too. Answer with the number alone on "
    "the first line; on the second line say in a few words what you counted."
)
_COUNT_WHOLE_PROMPT = (
    "Count {what} in this picture. Count partly hidden ones too. Answer with the number "
    "alone on the first line; on the second line say in a few words what you counted."
)
#: Tile questions in flight at once: the main llama-server has a few slots
#: and a turn is already using one of them.
_COUNT_CONCURRENCY = 3


def _fit_side(image: Any, max_side: int) -> Any:
    w, h = image.size
    if max(w, h) <= max_side:
        return image
    scale = max_side / float(max(w, h))
    return image.resize((max(1, int(w * scale)), max(1, int(h * scale))))


async def _action_count(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """How many of something a region holds, asked tile by tile (see
    `ii.count_tiles`) and once for the whole region, so the model gets two
    numbers and where they disagree instead of one guess."""
    what = str(args.get("what") or args.get("question") or "").strip()
    if not what:
        return {"error": "inspect_image count: say what to count in `what` (e.g. \"people\", "
                         "\"red circles\", \"windows\")", "exit_code": 1}
    owner = ctx.get("owner") if isinstance(ctx, dict) else None
    try:
        tiles_n = int(args.get("tiles") or 2)
    except (TypeError, ValueError):
        tiles_n = 2
    tiles_n = max(1, min(tiles_n, 3))
    loaded = _load_image(args)
    pargs = _process_args(args)
    pargs.pop("max_side", None)  # tiles are cut from the full-resolution region
    proc = ii.process(loaded.image, **pargs)
    measurements = _measurements(loaded, proc)

    sees = await asyncio.to_thread(_main_model_can_see, ctx)
    model_override = str(args.get("model") or "").strip() or None
    if not model_override and sees:
        # The turn's own model can see: it is on the GPU and much faster than
        # a CPU vision helper, and five short questions are a lot for one.
        model_override = str((ctx or {}).get("turn_model") or "").strip() or None
    max_side = _vision_max_side()
    min_side = 0 if await asyncio.to_thread(_vision_runs_locally, model_override) else _vision_min_side()

    def _prepared(image: Any) -> Tuple[bytes, str]:
        image, _ = _enlarge_small(image, min_side, max_side)
        b64, mime = ii.image_to_b64(_fit_side(image, max_side))
        return _b64_to_bytes(b64), mime

    jobs: List[Tuple[str, Tuple[bytes, str], str]] = [
        ("whole", _prepared(proc.image), _COUNT_WHOLE_PROMPT.format(what=what))]
    plan = ii.count_tiles(tiles_n) if tiles_n > 1 else []
    for spec in plan:
        jobs.append((spec["cell"], _prepared(ii.tile_with_core_box(proc.image, spec["tile"], spec["core"])),
                     _COUNT_TILE_PROMPT.format(what=what)))

    gate = asyncio.Semaphore(_COUNT_CONCURRENCY)

    async def _one(image: Tuple[bytes, str], prompt: str) -> Dict[str, str]:
        async with gate:
            return await _ask_vision_model([image], prompt, owner, model_override)

    answers = await asyncio.gather(*(_one(image, prompt) for _, image, prompt in jobs))
    model_used = next((str(a.get("model") or "") for a in answers if a.get("model")), "")
    if not model_used:
        return {"output": str(answers[0].get("text") or "No vision model answered."), "exit_code": 0,
                "answered_by": "none", "measurements": measurements}

    whole_text = str(answers[0].get("text") or "")
    whole = ii.parse_count(whole_text)
    per_tile: List[Dict[str, Any]] = []
    for (cell, _, _), answer, spec in zip(jobs[1:], answers[1:], plan):
        text = str(answer.get("text") or "")
        per_tile.append({"cell": cell, "count": ii.parse_count(text), "core": spec["core"],
                         "said": text.strip()[:160]})
    lines = [f"[{model_used}] Counting {what} in {loaded.source}, region "
             f"{measurements['region_used']} of the original."]
    lines.append(f"One look at the whole region: {whole if whole is not None else 'no number'}"
                 f" ({whole_text.strip()[:160]})")
    total: Optional[int] = None
    if per_tile:
        known = [t["count"] for t in per_tile if t["count"] is not None]
        total = sum(known) if len(known) == len(per_tile) else None
        parts = ", ".join(f"{t['cell']}={t['count'] if t['count'] is not None else '?'}" for t in per_tile)
        lines.append(f"By {tiles_n}x{tiles_n} tiles (each counts only what is centred in its own cell; "
                     f"A1 is top-left): {parts} -> total {total if total is not None else 'incomplete'}.")
        unclear = [t for t in per_tile if t["count"] is None]
        for t in unclear:
            lines.append(f"Tile {t['cell']} gave no number: {t['said']}")
        if total is not None and whole is not None and total != whole:
            lines.append("The two counts differ. For many small or crowded things the tile total is "
                         "usually closer; for a few large things that the tiles cut into pieces, the "
                         "whole look is. Check the tile that looks off with action=\"ask\" and its region.")
    return {"output": "\n".join(lines), "exit_code": 0, "answered_by": model_used,
            "count": total if total is not None else whole, "whole_count": whole,
            "tile_total": total, "tiles": per_tile, "measurements": measurements}


async def _action_measure(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    operation = args.get("measure")
    if operation not in ("statistics", "difference", "homography", "color_count"):
        raise ii.InspectImageError('Set "measure" to statistics, difference, homography or color_count. '
                                   '/ Usa statistics, difference, homography o color_count en "measure".')
    if operation == "color_count":
        path = args.get("path")
        if (not isinstance(path, str) or args.get("url")
                or os.path.splitext(path.strip())[1].lower() not in ii.SUPPORTED_IMAGE_EXTS):
            raise ii.InspectImageError("Use a local image file for color_count. "
                                       "/ Usa un fichero de imagen local para color_count.")
    image = await asyncio.to_thread(_load_image, args)
    units = args.get("units") or "fraction"
    images = []
    if operation == "statistics":
        rows = await asyncio.to_thread(ii.region_statistics, image.image, args.get("regions"), units)
    elif operation == "color_count":
        rows = [await asyncio.to_thread(ii.region_color_count, image.image, args.get("region"), units,
                                        args.get("color"), args.get("tolerance", 0))]
    else:
        reference = await asyncio.to_thread(_load_image, args, suffix="_b")
        threshold = args.get("threshold", 0)
        if operation == "difference":
            stats = await asyncio.to_thread(ii.masked_difference, image.image, reference.image,
                                            args.get("exclude", []), units, threshold, region=args.get("region"))
        else:
            stats, rectified, baseline = await asyncio.to_thread(
                ii.compare_homography, image.image, reference.image, args.get("points"), args.get("points_b"),
                units, args.get("units_b") or units, args.get("output_size"), threshold,
            )
            if args.get("annotate"):
                for photo in (rectified, baseline):
                    preview = ii.process(photo, max_side=1024)
                    images.append(ii.image_to_b64(preview.image))
        rows = [stats]
    result = {"output": json.dumps(rows, ensure_ascii=False), "exit_code": 0,
              "answered_by": "local_measurement", "measurements": rows}
    if images:
        result["images"] = _images_payload(*images)
    return result


_ACTIONS = {
    "measure": _action_measure,
    "ask": _action_ask,
    "count": _action_count,
    "unlisted": _action_unlisted,
    "view": _action_view,
    "shapes": _action_shapes,
    "compare": _action_compare,
    "grid_locate": _action_grid_locate,
    "unsave": _action_unsave,
}


# ---------------------------------------------------------------------------
# repeat ledger
# ---------------------------------------------------------------------------
#
# Exam runs showed a text-only model asking the Vision model the SAME
# question about the SAME crop two, three, four times in a row (the second
# answer then comes from the vision cache in a second, identical to the
# first). The loop breaker only escalates after several identical calls,
# and by then the turn has burnt rounds re-reading one paragraph. The
# ledger below remembers, per session, which exact (action, path, region,
# zoom, question...) the model already asked and says so in the result:
# the second time with the answer still attached, from the third time on
# with only its start, so re-asking stops paying off and the model moves to
# the next open step of its plan.

_REPEAT_LEDGER: "OrderedDict[Tuple[str, str], int]" = OrderedDict()
_REPEAT_LEDGER_MAX = 512
_REPEAT_EXCERPT_CHARS = 400


def _repeat_key(args: Dict[str, Any], ctx: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    session = str((ctx or {}).get("session_id") or "").strip()
    if not session:
        return None
    try:
        norm = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - unserializable args just skip the ledger
        return None
    return session, hashlib.sha256(norm.encode("utf-8")).hexdigest()


#: Per session: how many calls IN A ROW were exact repeats. Live (exam run
#: 14) a model that got the repeat note went round the same seven questions
#: again and again — a cycle too long for the loop breaker's periods. The
#: agent loop reads this (``consecutive_repeats``) and pauses the evidence
#: tools once it reaches a few.
_CONSECUTIVE_REPEATS: "OrderedDict[str, int]" = OrderedDict()


def consecutive_repeats(session_id: Optional[str]) -> int:
    return _CONSECUTIVE_REPEATS.get(str(session_id or ""), 0)


def reset_consecutive_repeats(session_id: Optional[str]) -> None:
    _CONSECUTIVE_REPEATS.pop(str(session_id or ""), None)


def _note_repeat(key: Optional[Tuple[str, str]]) -> int:
    """Record one more call for ``key``; return how many times it was seen
    INCLUDING this call (1 = first time)."""
    if key is None:
        return 1
    count = _REPEAT_LEDGER.pop(key, 0) + 1
    _REPEAT_LEDGER[key] = count
    while len(_REPEAT_LEDGER) > _REPEAT_LEDGER_MAX:
        _REPEAT_LEDGER.popitem(last=False)
    session = key[0]
    streak = _CONSECUTIVE_REPEATS.pop(session, 0) + 1 if count >= 2 else 0
    if not streak:
        _CONSECUTIVE_REPEATS.pop(session, None)
    else:
        _CONSECUTIVE_REPEATS[session] = streak
        while len(_CONSECUTIVE_REPEATS) > _REPEAT_LEDGER_MAX:
            _CONSECUTIVE_REPEATS.popitem(last=False)
    return count


def _repeat_note(count: int) -> str:
    return (f"[inspect_image: you already made this EXACT call {count - 1} time(s) in "
            "this session — same image, region and question — so the answer cannot "
            "change. Do not ask it again. Use what you already have: write down the "
            "facts it gives, then move to the next open step of your plan (a "
            "different region, a different question, a calculation, or the answer "
            "itself).]")


def _with_repeat_note(result: Dict[str, Any], count: int) -> Dict[str, Any]:
    if count < 2 or not isinstance(result, dict) or result.get("error"):
        return result
    out = str(result.get("output") or "")
    if count >= 3 and len(out) > _REPEAT_EXCERPT_CHARS:
        out = out[:_REPEAT_EXCERPT_CHARS].rstrip() + " … [rest identical to your earlier call]"
    result = dict(result)
    result["output"] = f"{_repeat_note(count)}\n\n{out}"
    result["repeat_count"] = count
    return result


# ---------------------------------------------------------------------------
# looks per image
# ---------------------------------------------------------------------------
#
# The repeat ledger catches the SAME question; exam runs also showed a model
# asking thirty DIFFERENT questions about one map over hours without writing
# a line of its answer (research, 26-09-2026: an inspection cap per source
# that forces "write your current best answer now" beats more looking).
# Per session and image, count the questions since the last successful
# write; every ``vision_write_every`` of them the answer carries a note.
# The agent loop calls ``note_written`` when a write tool succeeds.

_LOOKS: "OrderedDict[Tuple[str, str], int]" = OrderedDict()


def _image_source(args: Dict[str, Any]) -> str:
    for key in ("path", "url"):
        value = str(args.get(key) or "").strip()
        if value:
            page = args.get("page")
            return value + (f"#p{page}" if page else "")
    return ""


def _write_every() -> int:
    try:
        from src.settings import get_setting
        return max(0, min(int(get_setting("vision_write_every", 6) or 0), 100))
    except Exception:  # noqa: BLE001 - settings unavailable: default
        return 6


def _note_look(args: Dict[str, Any], ctx: Dict[str, Any]) -> int:
    """One more question about this image; return the count since the last
    write (0 when there is no session or image to key on)."""
    session = str((ctx or {}).get("session_id") or "").strip()
    source = _image_source(args)
    if not session or not source:
        return 0
    key = (session, source)
    count = _LOOKS.pop(key, 0) + 1
    _LOOKS[key] = count
    while len(_LOOKS) > _REPEAT_LEDGER_MAX:
        _LOOKS.popitem(last=False)
    return count


def looks_since_write(session_id: Optional[str], source: str) -> int:
    return _LOOKS.get((str(session_id or ""), source), 0)


def note_written(session_id: Optional[str]) -> None:
    """A write tool succeeded in this session: the counts start again."""
    session = str(session_id or "")
    for key in [k for k in _LOOKS if k[0] == session]:
        _LOOKS.pop(key, None)


def _write_note(looks: int, source: str) -> str:
    name = os.path.basename(source.split("#", 1)[0]) or source
    return (f"[inspect_image: this is question {looks} about {name} with nothing written since. "
            "Stop looking for a moment: write your current best answer now — into the file the "
            "task asks for, or your notes if it names none — with what you have established and "
            "what is still uncertain. Then ask only about the specific gaps that could change "
            "that answer.]")


def _with_write_note(result: Dict[str, Any], looks: int, source: str) -> Dict[str, Any]:
    every = _write_every()
    if not every or looks < every or looks % every or not isinstance(result, dict) or result.get("error"):
        return result
    result = dict(result)
    result["output"] = f"{str(result.get('output') or '')}\n\n{_write_note(looks, source)}"
    result["looks_since_write"] = looks
    return result


class InspectImageTool:
    """`inspect_image`: ask/count/view/shapes/compare/grid_locate — see module
    docstring."""

    async def execute(self, content: str, ctx: dict) -> dict:
        args = _args(content)
        action = str(args.get("action") or "ask").strip().lower()
        handler = _ACTIONS.get(action)
        if handler is None:
            return {"error": f"inspect_image: unknown action '{action}' — one of "
                              f"{', '.join(sorted(_ACTIONS))}", "exit_code": 1}
        count = _note_repeat(_repeat_key({**args, "action": action}, ctx or {}))
        looks = _note_look(args, ctx or {})
        try:
            return _with_write_note(_with_repeat_note(await handler(args, ctx or {}), count),
                                    looks, _image_source(args))
        except ii.InspectImageError as exc:
            return {"error": str(exc), "exit_code": 1, "error_class": "inspect_image.invalid"}
        except Exception as exc:  # noqa: BLE001 - a bad image/model call is data, not a crash
            logger.warning("inspect_image(%s) failed: %s", action, exc)
            return {"error": f"inspect_image({action}): {exc}", "exit_code": 1,
                     "error_class": "inspect_image.error"}
