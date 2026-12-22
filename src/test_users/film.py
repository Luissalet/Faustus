"""A visit as a short film: the screens they saw, the pointer going where they went, and the snag marked.

Drawn from the diary's own pictures, so it shows exactly what the visitor saw. Always under 40 seconds.
"""
from __future__ import annotations

import io
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from src.process_hidden import popen_hidden, run_hidden

FPS = 15
MAX_SECONDS = 38.0
INK, PAPER, QUIET, MARK = (240, 238, 232), (27, 27, 25), (166, 163, 154), (233, 163, 59)
_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans{}.ttf", "/usr/share/fonts/truetype/liberation/LiberationSans-{}.ttf",
          "/usr/share/fonts/truetype/noto/NotoSans-{}.ttf", "C:/Windows/Fonts/segoeui{}.ttf", "/System/Library/Fonts/Supplemental/Arial{}.ttf")

WORDS = {
    "es": {"click": "Pulsa {}", "type": "Escribe «{text}» en {}", "select": "Elige «{text}» en {}", "key": "Pulsa la tecla {text}", "scroll": "Mira más abajo",
           "back": "Vuelve atrás", "wait": "Espera", "done": "Lo da por hecho", "give_up": "Lo deja", "expects": "Espera: {}", "nothing": "No pasa nada",
           "end_ok": "Hecho", "end_no": "Queda sin hacer", "end_wrong": "Cree que está hecho, y no lo está", "steps": "{} pasos", "over": "{} de más", "dead": "{} sin efecto",
           "backs": "{} vueltas atrás", "snag": "El atasco", "icon": "un icono", "field": "un campo", "skipped": "… {} pasos después"},
    "en": {"click": "Presses {}", "type": "Types «{text}» in {}", "select": "Picks «{text}» in {}", "key": "Presses the {text} key", "scroll": "Looks further down",
           "back": "Goes back", "wait": "Waits", "done": "Takes it for done", "give_up": "Gives up", "expects": "Expects: {}", "nothing": "Nothing happens",
           "end_ok": "Done", "end_no": "Left undone", "end_wrong": "They think it is done, and it is not", "steps": "{} steps", "over": "{} more than needed", "dead": "{} with no effect",
           "backs": "{} times back", "snag": "The snag", "icon": "an icon", "field": "a field", "skipped": "… {} steps later"},
}


def recorder() -> str:
    """The small ffmpeg the test browser brings to record itself: it only reads JPEG and only writes WebM."""
    homes = [os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""), Path.home() / ".cache/ms-playwright", Path.home() / "Library/Caches/ms-playwright",
             Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"]
    for home in homes:
        for found in sorted(Path(home).glob("ffmpeg-*/ffmpeg-*"), reverse=True) if str(home) not in ("", ".") else []:
            if found.is_file() and os.access(found, os.X_OK):
                return str(found)
    return ""


def _webm(ffmpeg: str) -> List[str]:
    """What this ffmpeg writes a WebM with: the recorder of one browser brings VP9 and that of another only VP8."""
    has = run_hidden([ffmpeg, "-hide_banner", "-encoders"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30).stdout.decode("utf-8", "replace")
    return ["-c:v", "libvpx-vp9", "-crf", "36", "-b:v", "0", "-row-mt", "1"] if "libvpx-vp9" in has else ["-c:v", "libvpx", "-crf", "12", "-b:v", "2M"]


def _font(size: int, bold: bool = False) -> Any:
    for pattern in _FONTS:
        for style in (("-Bold", "Bold", "b", " Bold") if bold else ("", "Regular")):
            path = Path(pattern.format(style))
            if path.is_file():
                return ImageFont.truetype(str(path), size)
    return ImageFont.load_default(size)


def step_words(step: Dict[str, Any], lang: str) -> str:
    words = WORDS[lang]
    label = step.get("label") or ""
    name = f"«{label[:48] + ('…' if len(label) > 48 else '')}»" if label else (words["icon"] if step["action"] == "click" else words["field"])
    text = step.get("text") or ""
    return words[step["action"]].format(name, text=text[:44] + ("…" if len(text) > 44 else ""))


def _wrap(draw: Any, text: str, font: Any, width: int, lines: int) -> List[str]:
    out, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= width:
            line = trial
            continue
        out.append(line)
        line = word
        if len(out) == lines:
            break
    if len(out) < lines:
        out.append(line)
    elif line:
        out[-1] = out[-1].rstrip(".,;") + "…"
    return [row for row in out if row]


def _pointer(image: Image.Image, x: float, y: float, press: float = 0.0) -> None:
    draw = ImageDraw.Draw(image, "RGBA")
    if press > 0:
        radius = 10 + 20 * press
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], outline=(*MARK, int(255 * (1 - press * 0.7))), width=4)
    shape = [(0, 0), (0, 25), (6, 19.5), (10.5, 29.5), (15, 27.5), (10.6, 18), (18.5, 17.5)]
    draw.polygon([(x + a, y + b) for a, b in shape], fill=(255, 255, 255, 255), outline=(20, 20, 20, 255), width=2)


class _Film:
    def __init__(self, target: Path, diary: Dict[str, Any], ffmpeg: str, lang: str):
        self.diary, self.lang, self.words = diary, lang, WORDS[lang]
        size = diary["size"]
        self.scale = 1.0 if size["width"] >= 1000 else 540 / size["width"]
        self.width = int(size["width"] * self.scale) // 2 * 2
        self.view = int(size["height"] * self.scale)
        self.bar = 104 if self.width > 1000 else 150
        self.height = (self.view + self.bar) // 2 * 2
        self.big, self.small = _font(25 if self.width > 1000 else 22, True), _font(19 if self.width > 1000 else 18)
        self.title = _font(44 if self.width > 1000 else 32, True)
        self.frames = 0
        self.poster: Optional[Image.Image] = None
        self.pictures = target.suffix == ".webm"
        if self.pictures:
            shape = ["-f", "image2pipe", "-c:v", "mjpeg", "-framerate", str(FPS), "-i", "pipe:0", "-an", "-r", str(FPS), *_webm(ffmpeg), "-deadline", "realtime", "-cpu-used", "7", "-threads", "4"]
        else:
            shape = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{self.width}x{self.height}", "-r", str(FPS), "-i", "-",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "25", "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
        self.process = popen_hidden([ffmpeg, "-y", "-loglevel", "error", *shape, str(target)], stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    def put(self, image: Image.Image, seconds: float) -> None:
        if self.pictures:
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=88)
            raw = buffer.getvalue()
        else:
            raw = image.tobytes()
        for _ in range(max(1, round(seconds * FPS))):
            self.process.stdin.write(raw)
            self.frames += 1

    def close(self) -> str:
        self.process.stdin.close()
        error = self.process.stderr.read().decode("utf-8", "replace")
        return error if self.process.wait(timeout=60) else ""

    def screen(self, folder: Path, name: str) -> Image.Image:
        with Image.open(folder / name) as picture:
            return picture.convert("RGB").resize((self.width, self.view))

    def frame(self, picture: Image.Image, head: str, body: str = "", *, snag: bool = False, number: str = "") -> Image.Image:
        frame = Image.new("RGB", (self.width, self.height), PAPER)
        frame.paste(picture, (0, 0))
        draw = ImageDraw.Draw(frame)
        if snag:
            draw.rectangle([0, self.view, self.width, self.view + 5], fill=MARK)
        left, top = 28, self.view + 18
        if number:
            draw.text((left, top), number, font=self.big, fill=MARK if snag else QUIET)
            left += int(draw.textlength(number, font=self.big)) + 16
        room = self.width - left - 28
        heads = _wrap(draw, head, self.big, room, 2 if self.width < 1000 else 1)
        for row in heads:
            draw.text((left, top), row, font=self.big, fill=INK)
            top += 33 if self.width > 1000 else 28
        for row in _wrap(draw, body, self.small, room, 2):
            draw.text((left, top), row, font=self.small, fill=QUIET)
            top += 25
        return frame

    def card(self, head: str, lines: List[str], mark: bool = False) -> Image.Image:
        frame = Image.new("RGB", (self.width, self.height), PAPER)
        draw = ImageDraw.Draw(frame)
        left = 72 if self.width > 1000 else 36
        rows = [(row, self.title, INK) for row in _wrap(draw, head, self.title, self.width - 2 * left, 5)]
        rows += [(row, self.big if self.width > 1000 else self.small, QUIET) for line in lines for row in _wrap(draw, line, self.big if self.width > 1000 else self.small, self.width - 2 * left, 5)]
        top = (self.height - sum(58 if font is self.title else 38 for _, font, _ in rows)) // 2
        if mark:
            draw.rectangle([left, top - 26, left + 64, top - 20], fill=MARK)
        for text, font, colour in rows:
            draw.text((left, top), text, font=font, fill=colour)
            top += 58 if font is self.title else 38
        return frame


def _chosen(steps: List[Dict[str, Any]], snag: Optional[Dict[str, Any]], room: int) -> List[Tuple[Dict[str, Any], int]]:
    """The steps that fit, with how many were skipped before each. The snag and what leads to it stay."""
    if len(steps) <= room:
        return [(step, 0) for step in steps]
    focus = snag["focus"] if snag else steps[-1]["n"]
    keep = sorted(sorted((step["n"] for step in steps), key=lambda n: (n not in (steps[0]["n"], steps[-1]["n"], focus), abs(n - focus) + (3 if n > focus else 0)))[:room])
    out, last = [], 0
    for step in steps:
        if step["n"] in keep:
            out.append((step, step["n"] - last - 1))
            last = step["n"]
    return out


def make(diary: Dict[str, Any], folder: Path, target: Path, ffmpeg: str = "", *, lang: str = "") -> Dict[str, Any]:
    """Write ``target`` (.mp4; .webm when all there is is the browser's own recorder) and a poster. Returns their names and the length."""
    if not ffmpeg:
        ffmpeg, target = recorder(), target.with_suffix(".webm")
        if not ffmpeg:
            raise RuntimeError("There is no ffmpeg to make the video")
    lang = lang or diary["lang"]
    film = _Film(target, diary, ffmpeg, lang)
    words, snag, steps = film.words, diary.get("snag"), diary["steps"]
    measured = diary["measures"]
    try:
        film.put(film.card(diary["errand"]["text"], [diary["app_name"]]), 2.2)
        chosen = _chosen(steps, snag, 19)
        pace = min(1.75, (MAX_SECONDS - 2.2 - 3.2 - 2.8) / max(1, len(chosen)))
        x, y = film.width * 0.5, film.view * 0.55
        for step, skipped in chosen:
            picture = film.screen(folder, step["shot"])
            stuck = bool(snag and snag["first"] <= step["n"] <= snag["last"])
            focus = bool(snag and step["n"] == snag["focus"])
            head = step_words(step, lang)
            body = words["expects"].format(step["expects"]) if step.get("expects") else ""
            if step["action"] in ("click", "type", "select", "key") and not step.get("effect"):
                body = words["nothing"] + (". " + body if body else "")
            if skipped:
                head = words["skipped"].format(skipped) + "  " + head
            base = film.frame(picture, head, body, snag=stuck, number=str(step["n"]))
            to_x, to_y = (step["x"] * film.scale, step["y"] * film.scale) if step.get("x") is not None else (x, y)
            if stuck and step.get("w"):
                ImageDraw.Draw(base).rectangle([to_x - step["w"] * film.scale / 2 - 6, to_y - step["h"] * film.scale / 2 - 6,
                                                to_x + step["w"] * film.scale / 2 + 6, to_y + step["h"] * film.scale / 2 + 6], outline=MARK, width=3)
            glide = max(2, round(pace * 0.38 * FPS))
            for index in range(glide):
                part = (index + 1) / glide
                eased = part * part * (3 - 2 * part)
                shot = base.copy()
                _pointer(shot, x + (to_x - x) * eased, y + (to_y - y) * eased)
                film.put(shot, 1 / FPS)
            x, y = to_x, to_y
            if step["action"] in ("click", "type", "select"):
                for index in range(4):
                    shot = base.copy()
                    _pointer(shot, x, y, (index + 1) / 4)
                    film.put(shot, 1 / FPS)
            shot = base.copy()
            _pointer(shot, x, y)
            film.put(shot, max(0.2, pace * 0.62 - 4 / FPS))
            if focus:
                told = film.frame(picture, words["snag"], snag["text"][lang], snag=True, number=str(step["n"]))
                if step.get("w"):
                    ImageDraw.Draw(told).rectangle([x - step["w"] * film.scale / 2 - 6, y - step["h"] * film.scale / 2 - 6,
                                                    x + step["w"] * film.scale / 2 + 6, y + step["h"] * film.scale / 2 + 6], outline=MARK, width=3)
                _pointer(told, x, y)
                film.put(told, 2.8)
                film.poster = told
        result = words["end_ok"] if measured["done"] else words["end_wrong"] if measured["wrong_belief"] else words["end_no"]
        counts = [words["steps"].format(measured["steps"])]
        counts += [words[key].format(measured[field]) for key, field in (("over", "extra"), ("dead", "dead"), ("backs", "back")) if measured[field]]
        closing = film.card(result, [", ".join(counts) + "."], mark=not measured["done"])
        film.put(closing, 3.2)
    except BrokenPipeError:
        pass
    error = film.close()
    if error:
        raise RuntimeError(f"ffmpeg: {error[:300]}")
    poster = target.with_name(target.stem + "-poster.jpg")
    (film.poster or closing).save(poster, quality=85)
    return {"video": target.name, "poster": poster.name, "seconds": round(film.frames / FPS, 1)}
