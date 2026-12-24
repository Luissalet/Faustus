# src/document_processor.py
"""Document processing: PDF/OCR extraction, text file handling, image VL analysis, user content building."""

import hashlib
import os
import re
import logging
import mimetypes
import base64
import tempfile
import zipfile
from itertools import islice
from typing import List, Dict, Any, Optional

from src.llm_core import llm_call
from src.contracts.tool import EvidenceLocator, EvidenceRef

logger = logging.getLogger(__name__)

MAX_INLINE_ATTACHMENT_CHARS = 24000
MIN_INLINE_ATTACHMENT_SLICE = 500
MAX_PDF_INLINE_CHARS = 15000
MAX_PDF_ATTACHMENT_PAGES = 100
MAX_PDF_ATTACHMENT_VISION_CALLS = 6
# IDX-04: past this, don't even try to open the file inline — report the
# size and point at the original instead of risking a slow/oversized parse.
MAX_PDF_FILE_BYTES = 200 * 1024 * 1024


def _is_text_file(path: str) -> bool:
    """Check if file has text extension."""
    return any(
        path.lower().endswith(ext)
        for ext in (".txt", ".py", ".html", ".htm", ".md", ".json", ".csv", ".log", ".js", ".nix")
    )


def _reads_as_text(path: str) -> bool:
    """Whether a file with no known extension (a mail, a drawing in SVG, a file with no extension) is text inside."""
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError:
        return False
    if not head:
        return False
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    return not any(b < 9 or 13 < b < 32 and b != 27 for b in head)


def _process_text_file(path: str, name: str = "") -> str:
    """Process text file with enhanced formatting and metadata. `name`: what the person calls it; the one on the disk is an id."""
    language_map = {
        ".py": "python", ".js": "javascript", ".html": "html", ".css": "css",
        ".json": "json", ".md": "markdown", ".txt": "text", ".csv": "csv",
        ".log": "log", ".sh": "bash", ".bash": "bash", ".nix": "nix",
        ".yml": "yaml", ".yaml": "yaml",
        ".xml": "xml", ".sql": "sql", ".cpp": "cpp", ".c": "c",
        ".java": "java", ".go": "go", ".rs": "rust", ".php": "php",
        ".rb": "ruby", ".ts": "typescript", ".jsx": "javascript", ".tsx": "typescript",
    }

    filename = " ".join(str(name or os.path.basename(path)).split())
    _, ext = os.path.splitext(path.lower())
    language = language_map.get(ext, "text")
    max_len = 30000 if ext != ".log" else 10000

    try:
        from src.personal_docs import read_text_file
        content = read_text_file(path)
    except Exception:
        try:
            with open(path, "rb") as f:
                raw_data = f.read()
            try:
                content = raw_data.decode("utf-8")
            except UnicodeDecodeError:
                from charset_normalizer import detect
                encoding = (detect(raw_data) or {}).get("encoding") or "utf-8"
                content = raw_data.decode(encoding, errors="replace")
        except Exception as e:
            logger.error(f"Failed to read file {path}: {e}")
            return "\n\n[Failed to read attached file]"

    try:
        file_size = os.path.getsize(path)
        size_str = f"{file_size:,}"
    except OSError:
        size_str = "unknown"

    # A plan-like text/markdown file is also kept whole under DATA_DIR and its
    # id goes into the header: the inline copy below is cut at 30000 characters
    # and again by the shared 24000-character attachment budget, but the plan
    # tracker (src/plan_tracker.py) must see every task.
    plan_id = ""
    if ext in (".md", ".markdown", ".txt") and len(content) >= 1500:
        try:
            from src.plan_tracker import stash_plan_text
            plan_id = stash_plan_text(content)
        except Exception:
            plan_id = ""

    lines = content.split("\n")
    line_count = len(lines)
    content_length = len(content)
    truncated = False

    if content_length > max_len:
        truncation_point = max_len
        search_range = min(100, content_length - max_len)
        for i in range(search_range):
            if truncation_point + i >= content_length:
                break
            if content[truncation_point + i] == "\n":
                truncation_point += i
                truncated = True
                break
        else:
            for i in range(min(100, truncation_point)):
                if content[truncation_point - i] == "\n":
                    truncation_point -= i
                    truncated = True
                    break
        content = content[:truncation_point]
        truncated = True

    header = f"\n=== File: {filename} ===\n"
    header += f"[Type: {language}, Lines: {line_count}, Size: {size_str} bytes"
    header += (f", Plan-Id: {plan_id}]" if plan_id else "]")

    code_extensions = {
        ".py", ".js", ".html", ".css", ".json", ".md", ".sh", ".bash", ".nix",
        ".yml", ".yaml", ".xml", ".sql", ".cpp", ".c", ".java", ".go", ".rs", ".php", ".rb",
        ".ts", ".jsx", ".tsx",
    }
    if ext in code_extensions:
        code_block = f"```{language}\n{content}"
        if truncated:
            code_block += "\n[Truncated]"
        code_block += "\n```"
        return header + "\n\n" + code_block
    else:
        result = header + "\n\n" + content
        if truncated:
            result += "\n[Truncated]"
        return result


ZIP_TEXT_EXTS = (".md", ".markdown", ".txt")
ZIP_MEMBER_MAX_BYTES = 2 * 1024 * 1024
ZIP_TEXT_TOTAL_BYTES = 8 * 1024 * 1024
ZIP_MAX_TEXT_MEMBERS = 40
ZIP_MAX_PLAN_BLOCKS = 3
ZIP_INLINE_MEMBER_CHARS = 30000
_ZIP_PLAN_NAME_RE = re.compile(
    r"plan|tarea|task|roadmap|todo|paso|step|fase|phase|spec|implement|backlog|checklist", re.I)


def _safe_zip_member_name(name: str) -> str | None:
    """A member name that cannot point outside an extraction root (nothing is
    ever written to disk here anyway): no absolute paths, drive letters, `..`
    or empty segments, no macOS resource forks. None when unsafe."""
    n = (name or "").replace("\\", "/")
    if not n or n.endswith("/") or n.startswith("/") or re.match(r"^[A-Za-z]:", n):
        return None
    parts = n.split("/")
    if any(p in ("", "..") for p in parts):
        return None
    if parts[0] == "__MACOSX" or parts[-1].startswith("._"):
        return None
    return "/".join(parts)


def _zip_text_members(archive: "zipfile.ZipFile", infos) -> list[tuple[str, str]]:
    """(safe name, text) of the small .md/.txt members. Bounded by member size,
    member count and total size; encrypted members are skipped; the bytes are
    read in memory only (never extracted, never executed)."""
    out: list[tuple[str, str]] = []
    total = 0
    for info in infos:
        if len(out) >= ZIP_MAX_TEXT_MEMBERS or total >= ZIP_TEXT_TOTAL_BYTES:
            break
        try:
            if info.is_dir() or (info.flag_bits & 0x1):
                continue
            name = _safe_zip_member_name(info.filename)
            if not name or not name.lower().endswith(ZIP_TEXT_EXTS):
                continue
            if info.file_size > ZIP_MEMBER_MAX_BYTES:
                continue
            with archive.open(info) as fh:
                data = fh.read(ZIP_MEMBER_MAX_BYTES + 1)
            if len(data) > ZIP_MEMBER_MAX_BYTES:
                continue
            total += len(data)
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1252", errors="replace")
            out.append((name, text.replace("\r\n", "\n")))
        except Exception as exc:  # noqa: BLE001 - one bad member never breaks the rest
            logger.debug("ZIP member skipped (%s): %s", getattr(info, "filename", "?"), exc)
    return out


def _zip_plan_blocks(display_name: str, members: list[tuple[str, str]]) -> list[str]:
    """`=== File: <zip>/<member> ===` blocks for the members that are plans
    (>= 3 tasks), so the plan tracker finds them like a plain attachment.
    Not every README: the member must be named like a plan, hold a checklist
    / "Paso N" list, or be the only text file in the archive."""
    try:
        from src.plan_tracker import stash_plan_text, _split_sections_ex, _normalize
    except Exception:
        return []
    blocks: list[str] = []
    for name, text in members:
        if len(blocks) >= ZIP_MAX_PLAN_BLOCKS:
            break
        plan_id = stash_plan_text(text)
        if not plan_id:
            continue
        kind = _split_sections_ex(_normalize(text))[0]
        if not (_ZIP_PLAN_NAME_RE.search(name) or kind in ("checkbox", "step") or len(members) == 1):
            continue
        shown = text if len(text) <= ZIP_INLINE_MEMBER_CHARS else text[:ZIP_INLINE_MEMBER_CHARS] + "\n[Truncated]"
        ext = os.path.splitext(name.lower())[1]
        lang = "text" if ext == ".txt" else "markdown"
        blocks.append(
            f"\n\n=== File: {display_name}/{name} ===\n"
            f"[Type: {lang}, Lines: {text.count(chr(10)) + 1}, Size: {len(text.encode('utf-8', 'ignore')):,} bytes, "
            f"Plan-Id: {plan_id}]\n\n{shown}"
        )
    return blocks


def _process_zip_file(path: str, display_name: str) -> str:
    """Expose a ZIP as a compact actionable reference. Nothing is extracted to
    disk; the small .md/.txt members are read in memory so a plan inside the
    archive reaches the plan tracker as an `=== File: <zip>/<member> ===` block."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            lines = [
                f"\n\n=== ZIP archive: {display_name} ===",
                f"Owner-checked path: {os.path.realpath(path)}",
                f"Members: {len(infos)}; uncompressed bytes: "
                f"{sum(max(0, info.file_size) for info in infos)}",
                "Use Python zipfile or PowerShell to inspect/read specific members. "
                "Do not call read_file on the ZIP binary itself. Extract only inside the active workspace.",
            ]
            blocks: list[str] = []
            try:
                blocks = _zip_plan_blocks(display_name, _zip_text_members(archive, infos))
            except Exception as exc:  # noqa: BLE001
                logger.debug("ZIP text members unavailable for %s: %s", path, exc)
            return "\n".join(lines) + "".join(blocks)
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        logger.warning("ZIP attachment inspection failed for %s: %s", path, exc)
        return f"\n\n[ZIP attachment could not be inspected: {display_name} ({exc})]"


def _now_iso() -> str:
    from src.contracts.base import now_iso
    return now_iso()


def pdf_page_evidence_ref(path: str, page_num: int, page_text: str, *,
                          owner_id: str = "system", project_id: str | None = None,
                          derived_from: tuple = ()) -> EvidenceRef:
    """IDX-05: an ``EvidenceRef`` pointing at exactly one PDF page, so a
    citation can jump to the page a claim came from instead of "somewhere in
    this file". ``content_sha256`` hashes the extracted text of THAT page —
    the same "hash exactly what was read, not the whole document" contract
    ``context_ledger.evidence_for_read`` already uses for a file window — so
    a later re-extraction that changes only page 3 does not invalidate the
    evidence captured for page 1.

    ``derived_from`` links a vision-derived capture (an image inside the
    page, read by the VL model) back to the page's own evidence id — IDX-05's
    "capturas derivadas conservan origen" requirement — without this module
    needing a second identity scheme for "this text came from that picture".
    """
    digest = hashlib.sha256((page_text or "").encode("utf-8", "replace")).hexdigest()
    evidence_id = "evi_pdf_" + hashlib.sha256(
        f"{path}:{page_num}:{digest}".encode("utf-8", "replace")).hexdigest()[:24]
    return EvidenceRef(
        evidence_id=evidence_id, owner_id=owner_id or "system", project_id=project_id,
        source_type="file", source_ref=str(path), source_revision=digest[:16],
        content_sha256=digest, captured_at=_now_iso(),
        locator=EvidenceLocator(kind="page", value=str(int(page_num))),
        derived_from=tuple(derived_from), retention="task",
    )


def _process_pdf(path: str, owner: str | None = None,
                 evidence_out: Optional[List[EvidenceRef]] = None,
                 allow_vision: bool = True) -> str:
    """Bounded PDF preview, not complete corpus ingestion or exhaustive OCR.

    Stop work before producing text we would discard. The original uploaded
    file remains available for explicit page inspection/full indexing.

    IDX-04: a huge, corrupted or password-protected file gets a LOCALIZED
    error naming the file and the reason — never the generic
    ``[PDF processing failed: ...]`` this function used to fall back to for
    every failure mode alike, and never a silently empty result presented as
    "read". A scanned page with no extractable text still falls back to
    vision (unchanged from before); the returned text now also carries a
    ``[PDF summary: pages=N, text_pages=M, needs_ocr=true/false]`` line so a
    caller can tell "this PDF has no text at all" from "some pages were
    skipped for budget" without re-parsing the preview.

    ``allow_vision=False`` skips the per-image OCR fallback entirely — used
    by :func:`pdf_ingestion_signal` to get a fast queued/ready/partial/failed
    verdict at upload time without paying for a VL model call per image on
    every scanned page of every upload.
    """
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            file_size = os.path.getsize(path)
        except OSError:
            file_size = 0
        if file_size > MAX_PDF_FILE_BYTES:
            return (
                f"\n\n[PDF too large to process inline: {os.path.basename(path)} "
                f"({file_size:,} bytes, limit {MAX_PDF_FILE_BYTES:,}). Inspect the "
                "original file directly instead of relying on this preview.]"
            )

        try:
            reader = PdfReader(path)
        except PdfReadError as e:
            return (f"\n\n[PDF appears corrupted and could not be parsed: "
                    f"{os.path.basename(path)} ({e})]")
        except Exception as e:
            # Malformed/truncated PDFs can raise other exception types deep
            # inside the parser (ValueError, struct.error, KeyError, …). A
            # PDF that cannot be opened at all is a corruption to report, not
            # a document to skip in silence.
            return (f"\n\n[PDF appears corrupted and could not be parsed: "
                    f"{os.path.basename(path)} ({e})]")

        # Encryption is checked BEFORE any `.pages` access: pypdf raises
        # FileNotDecryptedError (a PdfReadError) from page/xref access on a
        # still-locked reader, which would otherwise be reported as generic
        # corruption instead of the specific "needs a password" reason.
        if getattr(reader, "is_encrypted", False):
            unlocked = False
            try:
                # Many "protected" PDFs only restrict permissions/printing
                # and open with an empty user password; try that once before
                # reporting it as unreadable.
                unlocked = bool(reader.decrypt(""))
            except Exception:
                unlocked = False
            if not unlocked:
                return (
                    f"\n\n[PDF is password-protected and could not be read: "
                    f"{os.path.basename(path)}. Provide the password or an "
                    "unlocked copy.]"
                )

        try:
            total_pages = len(reader.pages)  # forces xref/structure parsing now
        except PdfReadError as e:
            return (f"\n\n[PDF appears corrupted and could not be parsed: "
                    f"{os.path.basename(path)} ({e})]")
        except Exception as e:
            return (f"\n\n[PDF appears corrupted and could not be parsed: "
                    f"{os.path.basename(path)} ({e})]")

        pdf_text = ""
        vision_calls = 0
        limits = set()
        text_pages = 0
        used_vision = False
        used_family_ocr = False
        family_ocr_pages = None

        for page_num, page in enumerate(reader.pages):
            if len(pdf_text) >= MAX_PDF_INLINE_CHARS:
                limits.add('text')
                break
            if page_num >= MAX_PDF_ATTACHMENT_PAGES:
                limits.add('pages')
                break
            page_text = (page.extract_text() or "").strip()
            page_evidence_id = ""
            if page_text:
                pdf_text += f"\n\n[Page {page_num + 1} text]:\n{page_text}"
                text_pages += 1
                if evidence_out is not None:
                    page_ref = pdf_page_evidence_ref(path, page_num + 1, page_text,
                                                     owner_id=owner or "system")
                    page_evidence_id = page_ref.evidence_id
                    evidence_out.append(page_ref)

            if len(pdf_text) >= MAX_PDF_INLINE_CHARS:
                limits.add('text')
                break
            # Do not decode embedded images on already-readable pages.
            if len(page_text) >= 50:
                continue
            if not allow_vision:
                continue
            if not page_text:
                if family_ocr_pages is None:
                    family_ocr_pages = {}
                    try:
                        from src import family_services
                        shared = family_services.extract(path, ocr="auto", max_pages=min(total_pages, MAX_PDF_ATTACHMENT_VISION_CALLS),
                                                         timeout_s=30, local_fallback=False)
                        if shared.get("ok"):
                            family_ocr_pages = {int(u["number"]): str(u.get("text") or "").strip()
                                                for u in shared.get("units", []) if u.get("kind") == "page" and u.get("number")}
                    except Exception as exc:
                        logger.debug("Family OCR unavailable: %s", exc)
                recovered = family_ocr_pages.get(page_num + 1, "")
                if recovered:
                    used_family_ocr = True
                    pdf_text += f"\n\n[Page {page_num + 1} OCR via Kafka]:\n{recovered}"
                    if evidence_out is not None:
                        evidence_out.append(pdf_page_evidence_ref(path, page_num + 1, recovered, owner_id=owner or "system"))
                    continue
            if vision_calls >= MAX_PDF_ATTACHMENT_VISION_CALLS:
                limits.add('vision')
                continue
            try:
                images = islice(page.images, min(3, MAX_PDF_ATTACHMENT_VISION_CALLS - vision_calls))
            except Exception:
                images = []
            try:
                for img_index, img in enumerate(images):
                    if len(pdf_text) >= MAX_PDF_INLINE_CHARS:
                        limits.add('text')
                        break
                    vision_calls += 1  # Failed attempts consume the budget too.
                    try:
                        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                            temp_img_path = tmp.name
                        try:
                            img.image.save(temp_img_path, "PNG")  # pypdf -> PIL image
                            ocr_text = analyze_image_with_vl(temp_img_path, owner=owner)
                            if ocr_text and "unavailable" not in ocr_text.lower():
                                pdf_text += f"\n\n[Page {page_num + 1} image {img_index + 1} text]: {ocr_text}"
                                used_vision = True
                                if evidence_out is not None:
                                    # IDX-05: a vision-derived capture keeps
                                    # its origin — linked to the page's own
                                    # evidence rather than standing alone.
                                    derived_from = (page_evidence_id,) if page_evidence_id else ()
                                    evidence_out.append(pdf_page_evidence_ref(
                                        path, page_num + 1, ocr_text, owner_id=owner or "system",
                                        derived_from=derived_from))
                        finally:
                            try:
                                os.unlink(temp_img_path)
                            except OSError:
                                pass
                    except Exception as e:
                        logger.warning(f"Failed to analyze image in PDF: {e}")
                        continue
            except Exception as e:
                logger.warning("Failed to decode PDF page images: %s", e)

        if len(pdf_text) > MAX_PDF_INLINE_CHARS:
            limits.add('text')
        pdf_text = pdf_text[:MAX_PDF_INLINE_CHARS]
        if 'text' in limits:
            pdf_text += "\n[PDF content truncated]"
        if limits:
            reasons = []
            if 'text' in limits:
                reasons.append(f"{MAX_PDF_INLINE_CHARS:,}-character text limit")
            if 'pages' in limits:
                reasons.append(f"{MAX_PDF_ATTACHMENT_PAGES}-page preview limit")
            if 'vision' in limits:
                reasons.append(f"{MAX_PDF_ATTACHMENT_VISION_CALLS}-attempt image analysis limit")
            pdf_text += (
                "\n[Partial PDF preview: " + "; ".join(reasons)
                + ". Not all content was inspected. Inspect the original PDF's "
                "specific pages or index it explicitly for broader coverage.]"
            )
        # IDX-04: never let a textless PDF pass as "read" without saying so.
        # `needs_ocr` is the QA-40 signal — a scanned page with no extractable
        # text — independent of whether vision actually recovered anything.
        needs_ocr = total_pages > 0 and text_pages == 0
        pdf_limitations: List[str] = []
        if needs_ocr and not used_vision and not used_family_ocr:
            pdf_limitations.append(
                "no extractable text on any page and no vision reading succeeded "
                "(OCR unavailable or failed)"
            )
        if used_vision:
            pdf_limitations.append(
                "scanned/image content was read via vision, not OCR; tables inside "
                "images are listed as plain text, not extracted as structured data"
            )
        summary = (f"\n[PDF summary: pages={total_pages}, text_pages={text_pages}, "
                   f"needs_ocr={'true' if needs_ocr else 'false'}]")
        if pdf_limitations:
            summary += " Limitations: " + "; ".join(pdf_limitations) + "."

        if pdf_text:
            return f"\n\n[PDF content]:{pdf_text}{summary}"
        else:
            return f"\n\n[PDF processed but no readable content found]{summary}"

    except Exception as e:
        return f"\n\n[PDF processing failed: {str(e)}]"


_PDF_SUMMARY_RE = re.compile(
    r"\[PDF summary: pages=(\d+), text_pages=(\d+), needs_ocr=(true|false)\]"
)


def pdf_ingestion_signal(path: str, owner: str | None = None) -> Dict[str, Any]:
    """IDX-04: an upload-time verdict on how much of a PDF is actually usable.

    Runs the same bounded extraction :func:`_process_pdf` uses for chat
    (never a second parser, never a different page/char budget) with
    ``allow_vision=False`` — this only needs to know "did we get text",
    not spend a VL model call OCRing a scanned page at upload time — and
    turns the result into the ``queued/uploading/extracting/ready/partial/
    failed`` vocabulary the upload response carries:

    * ``failed`` — the file could not be opened at all (encrypted, corrupted,
      truncated, or past ``MAX_PDF_FILE_BYTES``). ``reason`` names why.
    * ``partial`` — it opened, but what we got back is not a fair reading of
      the document: no page had extractable text (``reason="scanned"``, the
      whole thing needs OCR/vision the caller has not run yet), or only the
      first page did while the file has more (``reason="cover_only"`` — a
      scanned book with a text cover page is the textbook case). Never
      reported as ``ready``: a scanned PDF must not "figure as read" on a
      portada alone.
    * ``ready`` — every page had text, or the file is a single page that had
      text (nothing left to call partial).
    """
    text = _process_pdf(path, owner=owner, allow_vision=False)
    if text.startswith("\n\n[PDF too large"):
        return {"status": "failed", "partial": False, "reason": "too_large"}
    if text.startswith("\n\n[PDF appears corrupted"):
        return {"status": "failed", "partial": False, "reason": "corrupted"}
    if text.startswith("\n\n[PDF is password-protected"):
        return {"status": "failed", "partial": False, "reason": "encrypted"}
    if text.startswith("\n\n[PDF processing failed"):
        return {"status": "failed", "partial": False, "reason": "unreadable"}

    m = _PDF_SUMMARY_RE.search(text)
    if not m:
        # No summary line at all means _process_pdf hit a path this function
        # does not know about yet — fail safely closed rather than claim ready.
        return {"status": "failed", "partial": False, "reason": "unreadable"}
    pages, text_pages, needs_ocr = int(m.group(1)), int(m.group(2)), m.group(3) == "true"
    base = {"pages": pages, "text_pages": text_pages, "needs_ocr": needs_ocr}
    if needs_ocr:
        return {"status": "partial", "partial": True, "reason": "scanned", **base}
    if text_pages == 1 and pages > 1:
        return {"status": "partial", "partial": True, "reason": "cover_only", **base}
    return {"status": "ready", "partial": False, "reason": None, **base}


def _truncate_inline(text: str, limit: int = 15000) -> tuple[str, str]:
    """Cap inline document text so a huge file can't blow the model's context."""
    text = (text or "").strip()
    if len(text) > limit:
        return text[:limit], "\n[…truncated for inline context.]"
    return text, ""


def _fit_inline_attachment_text(
    text: str,
    remaining: int,
    display_name: str,
) -> tuple[str, int]:
    """Fit extracted attachment text into the shared inline attachment budget.

    Individual processors already cap single files, but multi-file batches can
    still add N capped bodies to one user turn. Keep the first files readable,
    keep later files visible by name, and mark exactly where inline content was
    reduced so the model does not silently miss attachments.
    """
    text = text or ""
    if len(text) <= remaining:
        return text, remaining - len(text)

    name = os.path.basename(display_name or "attachment")
    if remaining < MIN_INLINE_ATTACHMENT_SLICE:
        return (
            f"\n\n[Attachment omitted from inline context: {name}. "
            f"The {MAX_INLINE_ATTACHMENT_CHARS:,}-character shared inline "
            "attachment budget was already used by earlier attachments. Ask "
            "to inspect this file specifically if more detail is needed.]",
            0,
        )
    marker = (
        f"\n\n[Attachment content truncated: {name}. "
        f"Only {remaining:,} characters of this attachment fit within "
        f"the {MAX_INLINE_ATTACHMENT_CHARS:,}-character shared inline "
        "attachment budget. Ask to inspect this file specifically if more "
        "detail is needed.]"
    )
    return text[:remaining] + marker, 0


def _process_office_document(
    path: str,
    display_name: str,
    session_id: str | None = None,
    auto_opened_docs: list[Dict[str, Any]] | None = None,
    owner: str | None = None,
) -> str:
    """Extract an Office/EPUB document to Markdown via the optional markitdown dep.

    Falls back to a friendly banner when markitdown is unavailable or finds no
    text, so a missing optional dependency never breaks the chat path. When a
    session_id is provided AND the extraction succeeded, the FULL text is also
    saved as a Document so the agent can page through it via
    `manage_documents action=read offset=…` after the inline copy is capped.
    """
    from src.markitdown_runtime import (
        is_markitdown_format,
        convert_to_markdown,
        load_markitdown,
    )

    if not is_markitdown_format(path):
        return "\n\n[Attached document file]"

    markdown = convert_to_markdown(path)
    if markdown and markdown.strip():
        title = os.path.splitext(os.path.basename(display_name or path))[0]
        body, marker = _truncate_inline(markdown)

        # Persist the full extracted text as a Document. The agent's existing
        # manage_documents tool can then read past the inline cap with offset.
        doc_id = None
        if session_id:
            try:
                from src.office_doc import create_office_document
                doc_id = create_office_document(
                    session_id=session_id,
                    upload_id=os.path.basename(path),
                    title=title,
                    body_text=markdown,
                )
                if doc_id and auto_opened_docs is not None:
                    from src.database import SessionLocal, Document
                    _db = SessionLocal()
                    try:
                        _d = _db.query(Document).filter(Document.id == doc_id).first()
                        if _d:
                            auto_opened_docs.append({
                                "doc_id": _d.id,
                                "title": _d.title,
                                "language": _d.language,
                                "content": _d.current_content,
                                "version": _d.version_count,
                            })
                    finally:
                        _db.close()
            except Exception as e:
                logger.warning("Office auto-doc creation failed for %s: %s", path, e)

        # Upgrade the truncation marker with a hint pointing at the full doc so
        # the agent knows it can read the rest.
        if doc_id and marker:
            marker = (
                f"\n[…truncated for inline context — full {len(markdown):,} chars "
                f"saved as document `{doc_id}`. Use `manage_documents` with "
                f"action=read, document_id={doc_id}, offset=<N> to page through.]"
            )

        return f"\n\n[Document content — {title}]:\n{body}{marker}"

    # No content: tell the user whether to install the optional dep or whether
    # the document simply had no extractable text.
    if path.lower().endswith((".docx", ".xlsx")):                          # these are read with or without the optional dep
        return f"\n\n[Attached document: {display_name} — it could not be read: the file is empty or damaged.]"
    try:
        load_markitdown()
        return f"\n\n[Attached document: {display_name} — no extractable text found.]"
    except RuntimeError as exc:
        return f"\n\n[Attached document: {display_name} — {exc}]"


# Marker that _process_pdf prepends to extracted text.
_PDF_CONTENT_MARKER = "\n\n[PDF content]:"


def strip_pdf_content_marker(text: str) -> str:
    """Remove the leading ``[PDF content]:`` wrapper that ``_process_pdf`` adds.

    Uses ``str.removeprefix`` rather than ``str.lstrip(chars)``: ``lstrip``
    treats its argument as a *set of characters*, so ``lstrip("\\n[PDF content]:")``
    keeps chewing into the page text that follows the marker. For example
    ``"\\n\\n[PDF content]:\\n\\n[Page 1 text]:\\nto the board"`` would lose the
    leading "to" because 't' and 'o' are in the marker's character set.
    """
    return (text or "").removeprefix(_PDF_CONTENT_MARKER).strip()


def _load_vl_settings() -> dict:
    """Load admin settings from disk."""
    try:
        from src.settings import load_settings
        return load_settings()
    except Exception:
        return {}


def _vision_unavailable_text(configured: str, exc: Exception) -> str:
    """Why no vision model answered, in words that point at the real cause.

    Live (25-09): the vision model's server had stopped; resolving the
    configured model failed and the answer said "No vision model
    configured", so the agent told the user vision was not set up and gave
    up on the images, when one start of that server would have fixed it."""
    if configured:
        reason = str(exc).strip()[:200] or "its endpoint did not list it"
        return (f"[Vision model '{configured}' is configured but not reachable right now "
                f"({reason}) — is its server running? Check Settings → Vision / Local models]")
    return "[No vision model configured — set one in Settings → Vision]"


def _resolve_vl_model(configured: str, owner: str | None = None) -> tuple:
    """Resolve the vision model to (url, model_id, headers).

    `configured` (the admin/user `vision_model`, or an explicit override)
    wins; empty means auto-detection. Both go through
    `src.vision_routing.resolve_vision_route` — `vision_endpoint_id`, local
    vision-capable models first, then known vision model names, never an
    endpoint the `ocr_vision` privacy gate would refuse — so chat
    attachments, tool images and every other caller get the same answer.
    """
    from src.vision_routing import resolve_vision_route

    route = resolve_vision_route(owner=owner, configured=configured or "")
    if not route.get("model") or not route.get("url"):
        raise ValueError(route.get("error") or "No vision model available")
    return route["url"], route["model"], route["headers"]


def analyze_image_with_vl_result(image_path: str, owner: str | None = None) -> dict:
    """Analyze an image and return both text and the model that produced it."""
    logger.info(f"Analyzing image with VL model: {image_path}")
    try:
        settings = _load_vl_settings()
        if not settings.get("vision_enabled", True):
            return {"text": "[Vision is disabled — enable it in Settings → Vision]", "model": ""}
        vl_model = settings.get("vision_model", "")

        try:
            url, model_id, headers = _resolve_vl_model(vl_model, owner=owner)
        except ValueError as exc:
            # No model answered: an empty "model" is how callers tell a note
            # about vision from a vision answer (inspect_image, the cache).
            return {"text": _vision_unavailable_text(vl_model, exc), "model": "", "unavailable": True}

        with open(image_path, "rb") as f:
            img_data = base64.b64encode(f.read()).decode("utf-8")

        ext = os.path.splitext(image_path)[1].lower()
        mime_map = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".gif": "gif", ".webp": "webp"}
        img_format = mime_map.get(ext, "jpeg")

        vl_messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image in detail"},
                    {"type": "image_url", "image_url": {"url": f"data:image/{img_format};base64,{img_data}"}},
                ],
            }
        ]
        # Vision-specific fallback chain (Settings → Vision → Fallbacks). A
        # downed vision endpoint can fall through to the next configured model
        # — same shape as task/chat but its own list (`vision_model_fallbacks`).
        try:
            from src.endpoint_resolver import resolve_vision_fallback_candidates
            _vl_candidates = [(url, model_id, headers)] + resolve_vision_fallback_candidates(owner=owner)
        except Exception:
            _vl_candidates = [(url, model_id, headers)]

        last_err = None
        for i, (_url, _model, _headers) in enumerate([c for c in _vl_candidates if c and c[0] and c[1]]):
            try:
                # SEC-04: OCR/vision is an auxiliary like the reranker or the
                # compaction summarizer — the active privacy profile gets a
                # say before this candidate's endpoint is actually reached.
                from src.privacy_policy import assert_outbound
                assert_outbound("ocr_vision", _url, owner=owner)
                description = collapse_vision_repetition(
                    llm_call(_vision_call_url(_url), _model, vl_messages, headers=_headers,
                             timeout=_vision_timeout_seconds(),
                             max_tokens=_vision_max_tokens(),
                             num_ctx=_vision_num_ctx(_url)))
                logger.info("VL analysis complete with model %s", _model)
                return {"text": description, "model": _model}
            except Exception as e:
                last_err = e
                tag = "primary" if i == 0 else "candidate"
                logger.warning(f"[vision fallback] {tag} {_model} failed ({type(e).__name__}); trying next")
                continue
        raise last_err if last_err else RuntimeError("No vision model endpoint configured")

    except Exception as e:
        logger.error(f"VL model unavailable: {e}")
        return {"text": "[VL model unavailable - image not analyzed]", "model": ""}


def analyze_image_with_vl_prompt(
    images: list[tuple[bytes, str]],
    prompt: str,
    owner: str | None = None,
    model_override: str | None = None,
) -> dict:
    """Like `analyze_image_with_vl_result`, but for a caller-supplied prompt
    and already-loaded image bytes instead of a fixed "Describe this image in
    detail" caption read from a path.

    `images` is `[(raw_bytes, mime), ...]` — one entry for a single-image
    question, several for `inspect_image`'s `compare` action (a multi-image
    ``image_url`` message, the same shape the OpenAI-compatible vision APIs
    this project already targets accept). `model_override` picks a specific
    vision model instead of the admin-configured one (still falls through
    `vision_model_fallbacks` on failure).

    This is a deliberate sibling of `analyze_image_with_vl_result`, not a
    replacement it delegates to: that function's own source is pinned by
    `tests/test_l68_sec04_ocr_tts_stt_egress_audit.py` to contain its
    `assert_outbound("ocr_vision", ...)` / `llm_call(` calls directly (a
    source-inspection SEC-04 audit), so its body must keep doing its own
    resolve-and-dispatch rather than calling out to a shared helper. This
    function duplicates that same resolve/fallback/privacy-gate/dispatch
    shape for a custom prompt and image set; `analyze_image_with_vl_result`
    itself is untouched and behaves exactly as before.
    """
    if not images:
        return {"text": "[No image to analyze]", "model": ""}
    try:
        settings = _load_vl_settings()
        if not settings.get("vision_enabled", True):
            return {"text": "[Vision is disabled — enable it in Settings → Vision]", "model": ""}
        vl_model = model_override or settings.get("vision_model", "")

        try:
            url, model_id, headers = _resolve_vl_model(vl_model, owner=owner)
        except ValueError as exc:
            # No model answered: an empty "model" is how callers tell a note
            # about vision from a vision answer (inspect_image, the cache).
            return {"text": _vision_unavailable_text(vl_model, exc), "model": "", "unavailable": True}

        from src import vision_cache as _vcache
        _vkey = _vcache.key_for(model_id, prompt, images)
        _vhit = _vcache.get(_vkey)
        if _vhit:
            logger.info("VL custom-prompt answer served from the vision cache (%s)", model_id)
            return {"text": _vhit["text"], "model": _vhit["model"] or model_id}

        content: list = [{"type": "text", "text": prompt}]
        for raw, mime in images:
            img_data = base64.b64encode(raw).decode("utf-8")
            img_format = (mime or "image/png").split("/")[-1] or "png"
            content.append({"type": "image_url",
                             "image_url": {"url": f"data:image/{img_format};base64,{img_data}"}})
        vl_messages = [{"role": "user", "content": content}]

        try:
            from src.endpoint_resolver import resolve_vision_fallback_candidates
            _vl_candidates = [(url, model_id, headers)] + resolve_vision_fallback_candidates(owner=owner)
        except Exception:
            _vl_candidates = [(url, model_id, headers)]

        last_err = None
        for i, (_url, _model, _headers) in enumerate([c for c in _vl_candidates if c and c[0] and c[1]]):
            try:
                # SEC-04, same gate as analyze_image_with_vl_result above.
                from src.privacy_policy import assert_outbound
                assert_outbound("ocr_vision", _url, owner=owner)
                answer = collapse_vision_repetition(
                    llm_call(_vision_call_url(_url), _model, vl_messages, headers=_headers,
                             timeout=_vision_timeout_seconds(),
                             max_tokens=_vision_max_tokens(),
                             num_ctx=_vision_num_ctx(_url)))
                logger.info("VL custom-prompt analysis complete with model %s", _model)
                _vcache.put(_vkey, answer, _model)
                return {"text": answer, "model": _model}
            except Exception as e:
                last_err = e
                tag = "primary" if i == 0 else "candidate"
                logger.warning(f"[vision fallback] {tag} {_model} failed ({type(e).__name__}); trying next")
                continue
        raise last_err if last_err else RuntimeError("No vision model endpoint configured")

    except Exception as e:
        logger.error(f"VL model unavailable: {e}")
        # Say why: "unavailable" after exactly the timeout reads as a dead
        # model when it was a slow one (a CPU-only vision model on a full
        # page took longer than the old fixed 120 s).
        reason = f"{type(e).__name__}: {str(e)[:160]}".strip().rstrip(":")
        return {"text": f"[VL model unavailable - image not analyzed ({reason}); "
                        f"timeout is vision_timeout_seconds={_vision_timeout_seconds()}s]",
                "model": ""}


def _vision_timeout_seconds() -> int:
    """How long one targeted vision question may take. A vision model on the
    CPU needs minutes for a full scanned page; 120 s cut it off live."""
    try:
        from src.settings import get_setting
        value = int(get_setting("vision_timeout_seconds", 600) or 600)
    except Exception:  # noqa: BLE001
        value = 600
    return max(30, min(value, 3600))


def _vision_call_url(url: str) -> str:
    """A local Ollama reached through its OpenAI-compatible /v1 route is
    called on the native /api/chat instead, the only route where a request
    can size its own context window (`vision_num_ctx`)."""
    try:
        from src.chat_helpers import _is_local_ollama_url
        from src.llm_core import _is_ollama_native_url
        if url and _is_local_ollama_url(url) and not _is_ollama_native_url(url) and _vision_num_ctx(url):
            from urllib.parse import urlparse
            p = urlparse(url)
            return f"{p.scheme}://{p.netloc}/api/chat"
    except Exception:  # noqa: BLE001
        pass
    return url


def _vision_num_ctx(url: str = "") -> int:
    """Context window for a vision helper call on a local Ollama (setting
    `vision_num_ctx`, default 8192; 0 = the server's own default). A caption
    needs the image plus a short prompt; without this Ollama loaded an 8B
    vision model with the chat model's 64k window (21 GB instead of ~7)."""
    try:
        from src.settings import get_setting
        value = int(get_setting("vision_num_ctx", 8192) or 0)
    except Exception:  # noqa: BLE001
        value = 8192
    return max(0, min(value, 262144))


def _vision_max_tokens() -> int:
    """Longest answer one vision question may produce (0 = no limit)."""
    try:
        from src.settings import get_setting
        value = int(get_setting("vision_max_tokens", 1536) or 0)
    except Exception:  # noqa: BLE001
        value = 1536
    return max(0, min(value, 16384))


_REPEAT_NOTE = "[the vision model started repeating itself here; the repetition was cut]"


def collapse_vision_repetition(text: str, min_repeats: int = 3) -> str:
    """Cut a vision answer where it falls into a loop.

    Two shapes seen live: the same line over and over, and one short chunk
    ("[___] [___] [___] ...") repeated inside a line. Keeps the first
    occurrence and says the rest was cut, so the caller knows the answer is
    partial rather than reading a wall of repeats as content."""
    if not isinstance(text, str) or not text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    run = 0
    for line in lines:
        key = line.strip()
        if key and out and key == out[-1].strip():
            run += 1
            if run >= min_repeats - 1:
                del out[len(out) - (run - 1):]  # keep the first occurrence only
                out.append(_REPEAT_NOTE)
                return "\n".join(out)
            out.append(line)
            continue
        run = 0
        out.append(line)
    collapsed = "\n".join(out)
    # A chunk of 2-80 characters repeated back to back many times.
    m = re.search(r"(.{2,80}?)(?:\s*\1){%d,}" % (max(min_repeats, 2) * 3), collapsed, re.DOTALL)
    if m and len(m.group(0)) >= 120:
        return collapsed[: m.start() + len(m.group(1))].rstrip() + " " + _REPEAT_NOTE
    return collapsed


def analyze_image_with_vl(image_path: str, owner: str | None = None) -> str:
    """Analyze an image using the admin-configured Vision-Language model."""
    return analyze_image_with_vl_result(image_path, owner=owner).get("text", "")


def build_user_content(
    text: str,
    attachment_ids: list[str] | None,
    upload_dir: str,
    upload_handler,
    session_id: str | None = None,
    auto_opened_docs: list[Dict[str, Any]] | None = None,
    owner: str | None = None,
    resolved_uploads: dict[str, Dict[str, Any]] | None = None,
) -> str | List[Dict[str, Any]]:
    """Build user content with attachments (text, images, audio, documents).

    If session_id is provided and an attached PDF contains AcroForm fields,
    a markdown Document is auto-created so the user can edit the form in the
    editor. When `auto_opened_docs` is supplied, an entry is appended for each
    such doc so the chat route can emit a `doc_update` SSE event and the
    frontend can switch to the new doc immediately.
    """
    content = [{"type": "text", "text": text}]
    inline_attachment_remaining = MAX_INLINE_ATTACHMENT_CHARS

    for fid in attachment_ids or []:
        upload_info = (resolved_uploads or {}).get(fid)
        if upload_info is None and hasattr(upload_handler, "resolve_upload"):
            upload_info = upload_handler.resolve_upload(fid, owner=owner)
        if upload_info is None:
            logger.warning(f"Attachment {fid} not found or not authorized")
            continue

        path = upload_info.get("path")
        if not path or not os.path.exists(path):
            logger.warning(f"Attachment {fid} path is missing")
            continue
        if hasattr(upload_handler, "_inside_upload_dir") and not upload_handler._inside_upload_dir(path):
            logger.warning(f"Attachment {fid} path is outside upload directory: {path}")
            continue
        if not hasattr(upload_handler, "_inside_upload_dir") and not upload_handler.inside_base_dir(path):
            logger.warning(f"Attachment {fid} path is outside base directory: {path}")
            continue

        _, ext = os.path.splitext(path.lower())
        mime = upload_info.get("mime") or mimetypes.guess_type(path)[0] or "application/octet-stream"
        display_name = upload_info.get("name") or upload_info.get("original_name") or path

        if upload_handler.is_image_file(display_name, mime):
            from src.attachment_refs import gallery_image_reference
            reference = gallery_image_reference(upload_info)
            if reference:
                content[0]["text"] += "\n\n" + reference
            try:
                with open(path, "rb") as image_file:
                    encoded_string = base64.b64encode(image_file.read()).decode("utf-8")
                # Extensionless uploads (e.g. a pasted screenshot) have no ext,
                # so fall back to the resolved MIME subtype rather than emitting
                # an invalid "data:image/;base64," with an empty subtype.
                image_format = ext[1:] or (mime.split("/", 1)[1] if mime.startswith("image/") else "png")
                content.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:image/{image_format};base64,{encoded_string}"},
                })
            except Exception as e:
                logger.error(f"Failed to encode image {fid}: {e}")
                if content and content[0]["type"] == "text":
                    content[0]["text"] += "\n\n[Image attached but could not be processed]"
                else:
                    content.insert(0, {"type": "text", "text": "[Image attached but could not be processed]"})

        elif upload_handler.is_audio_file(display_name, mime):
            try:
                with open(path, "rb") as audio_file:
                    encoded_string = base64.b64encode(audio_file.read()).decode("utf-8")
                audio_format = ext[1:] or (mime.split("/", 1)[1] if mime.startswith("audio/") else "mpeg")
                content.append({
                    "type": "audio",
                    "audio": {"url": f"data:audio/{audio_format};base64,{encoded_string}"},
                })
            except Exception as e:
                logger.error(f"Failed to encode audio {fid}: {e}")
                if content and content[0]["type"] == "text":
                    content[0]["text"] += "\n\n[Audio attached but could not be processed]"
                else:
                    content.insert(0, {"type": "text", "text": "[Audio attached but could not be processed]"})

        elif ext == ".zip" or mime in {"application/zip", "application/x-zip-compressed"}:
            extracted_text = _process_zip_file(path, display_name)
            extracted_text, inline_attachment_remaining = _fit_inline_attachment_text(
                extracted_text,
                inline_attachment_remaining,
                display_name,
            )
            if content and content[0]["type"] == "text":
                content[0]["text"] += extracted_text
            else:
                content.insert(0, {"type": "text", "text": extracted_text.lstrip()})

        elif upload_handler.is_document_file(display_name, mime):
            if mime == "application/pdf":
                extracted_text = None
                if session_id:
                    try:
                        from src.pdf_forms import has_form_fields, extract_fields
                        from src.pdf_form_doc import (
                            save_field_sidecar,
                            create_form_markdown_document,
                            create_plain_pdf_document,
                        )
                        title = os.path.splitext(os.path.basename(display_name))[0]
                        # Pull the PDF prose once — used as either intro_text
                        # (form path) or the doc body (plain path).
                        try:
                            pdf_body_text = strip_pdf_content_marker(_process_pdf(path, owner=owner))
                        except Exception:
                            pdf_body_text = None

                        is_form = False
                        try:
                            is_form = has_form_fields(path)
                        except Exception as e:
                            logger.warning(f"PDF form detection failed for {path}: {e}")

                        # Inline the PDF body in the chat content too. Without
                        # this, the assistant only saw the "PDF attached"
                        # banner and had no idea what was inside — even though
                        # the sidebar Document held the extracted preview.
                        # Cap the inline copy so a multi-hundred-page PDF
                        # doesn't blow the model's context. The sidebar carries
                        # the same bounded extraction, not a complete OCR pass.
                        _MAX_INLINE_CHARS = 15000
                        body_for_chat = (pdf_body_text or "").strip()
                        truncated_marker = ""
                        if body_for_chat and len(body_for_chat) > _MAX_INLINE_CHARS:
                            body_for_chat = body_for_chat[:_MAX_INLINE_CHARS]
                            truncated_marker = (
                                "\n[…truncated for inline context — extracted preview "
                                "available in the document viewer; inspect the original "
                                "PDF for complete coverage.]"
                            )

                        if is_form:
                            fields = extract_fields(path)
                            save_field_sidecar(path, fields)
                            doc_id = create_form_markdown_document(
                                session_id=session_id,
                                fields=fields,
                                upload_id=os.path.basename(path),
                                title=title,
                                intro_text=pdf_body_text,
                            )
                            if doc_id:
                                extracted_text = (
                                    f"\n\n[Form attached: {title} — {len(fields)} fields. "
                                    f"Opened in editor — edit the values there and use "
                                    f"the Export PDF button when done.]"
                                )
                                if body_for_chat:
                                    extracted_text += (
                                        f"\n\n[PDF content — {title}]:\n{body_for_chat}{truncated_marker}"
                                    )
                        else:
                            doc_id = create_plain_pdf_document(
                                session_id=session_id,
                                upload_id=os.path.basename(path),
                                title=title,
                                body_text=pdf_body_text,
                            )
                            if doc_id:
                                extracted_text = (
                                    f"\n\n[PDF attached: {title} — opened in document viewer.]"
                                )
                                if body_for_chat:
                                    extracted_text += (
                                        f"\n\n[PDF content — {title}]:\n{body_for_chat}{truncated_marker}"
                                    )

                        if doc_id and auto_opened_docs is not None:
                            from src.database import SessionLocal, Document
                            _db = SessionLocal()
                            try:
                                _d = _db.query(Document).filter(
                                    Document.id == doc_id
                                ).first()
                                if _d:
                                    auto_opened_docs.append({
                                        "doc_id": _d.id,
                                        "title": _d.title,
                                        "language": _d.language,
                                        "content": _d.current_content,
                                        "version": _d.version_count,
                                    })
                            finally:
                                _db.close()
                    except Exception as e:
                        logger.warning(f"PDF auto-doc creation failed for {path}: {e}")
                if extracted_text is None:
                    extracted_text = _process_pdf(path, owner=owner)
            elif mime.startswith("text/") or _is_text_file(path):
                extracted_text = _process_text_file(path, display_name)
            else:
                # IDX-04: a bad file must not take the rest of the attachments
                # down with it. _process_pdf/_process_text_file already
                # contain their own failures; _process_office_document calls
                # into the optional markitdown dependency, which is not
                # guaranteed to raise only the RuntimeError it documents —
                # catch anything here so one broken document still leaves the
                # user's other attachments (and message) intact.
                try:
                    extracted_text = _process_office_document(
                        path,
                        display_name,
                        session_id=session_id,
                        auto_opened_docs=auto_opened_docs,
                        owner=owner,
                    )
                except Exception as e:
                    logger.warning("Office document processing failed for %s: %s", path, e)
                    extracted_text = f"\n\n[Failed to process attachment: {display_name} ({e})]"

            extracted_text, inline_attachment_remaining = _fit_inline_attachment_text(
                extracted_text,
                inline_attachment_remaining,
                display_name,
            )
            if content and content[0]["type"] == "text":
                content[0]["text"] += extracted_text
            else:
                content.insert(0, {"type": "text", "text": extracted_text.lstrip()})
        else:
            if _reads_as_text(path):
                said, inline_attachment_remaining = _fit_inline_attachment_text(
                    _process_text_file(path, display_name), inline_attachment_remaining, display_name)
            else:
                said = f"\n\n[Attached non-text file: {display_name}]"
            if content and content[0]["type"] == "text":
                content[0]["text"] += said
            else:
                content.insert(0, {"type": "text", "text": said.strip()})

    has_media = any(item.get("type") in ["image_url", "audio"] for item in content if isinstance(item, dict))
    if not has_media and content:
        combined_text = ""
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                combined_text += item.get("text", "")
        return combined_text.strip()

    return content
