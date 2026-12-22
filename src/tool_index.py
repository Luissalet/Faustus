"""
RAG-based tool selection for agent mode.

Instead of injecting all tool descriptions into the system prompt,
embed them in a vector collection and retrieve only the top-K
relevant ones per user message.

The collection lives in ChromaDB when the service is reachable. When it is
not (the container is down — a normal state on a desktop PC) the index falls
back to an in-process cosine lane over the same fastembed vectors
(``src.tool_index_memory``) with an on-disk embedding cache, so tool
selection keeps working, at full quality, without Chroma.

Under BOTH of those is a third floor: when no vector lane can answer at all —
no lane was built, every lane is empty, or every lane raised — ``retrieve()``
falls back to :mod:`src.two_tier_search` over the same tool descriptions,
which needs no model and no network. That path used to return an empty list,
which silently dropped every agent turn to keyword-only tool selection. It is
worse than a real embedder and says so (``degraded``), and it is measurably
much better than nothing: 10/20 top-1 on the benchmark in
``src/two_tier_search.py``'s docstring, against 0/20 for the empty list.
"""

import logging
import math
import hashlib
import os
import re
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import replace
from functools import lru_cache
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import src.embedding_lanes as _lanes_mod
from src import tool_router
from src.tool_index_examples import EXAMPLES as _TOOL_EXAMPLES
from src.embedding_lanes import (
    LANE_CUSTOM,
    LANE_FASTEMBED,
    build_embedding_lanes,
    dedupe_results,
    migrate_legacy_collection,
)

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore

logger = logging.getLogger(__name__)

# Tools that are ALWAYS included regardless of retrieval results.
# Keep this deliberately tiny. Domain tools (web, documents, email,
# cookbook/model serving, files, settings, etc.) are injected by retrieval or
# keyword intent so a trivial agent prompt like "test" does not carry every
# domain's schemas and rules.
ALWAYS_AVAILABLE = frozenset({
    # Memory is ambient — "remember this" can follow any message regardless
    # of topic. Without this, RAG drops it and the agent falls back to
    # app_api /api/memory/add which fails with 422 on first attempt.
    "manage_memory",
    # Ask the user a multiple-choice question for a decision/clarification.
    # Always reachable so the agent can pause and ask at any point.
    "ask_user",
    # Write back to the active plan (tick steps done / revise) during execution.
    "update_plan",
    # Search/serve the tool catalog so a turn can load schemas on demand
    # instead of dumping every domain's schemas into the window.
    "lookup_tools",
    # A model should be able to decide to search even when no keyword/
    # freshness heuristic fired ("did Madrid win?" phrased in a way nothing
    # else matches) instead of claiming it has no live access. web_fetch
    # stays retrieval-based (it needs a concrete URL, which is a much
    # stronger signal that it was actually asked for).
    "web_search",
})

# Tools that the Personal Assistant always has access to during scheduled
# check-ins and proactive tasks, in addition to RAG-selected tools.
ASSISTANT_ALWAYS_AVAILABLE = frozenset({
    "list_email_accounts", "list_emails", "read_email", "scan_email_unsubscribes", "unsubscribe_email", "send_email", "reply_to_email",
    "bulk_email", "archive_email", "delete_email", "mark_email_read",
    "manage_calendar", "manage_notes", "manage_tasks",
    "manage_memory", "web_search", "read_file",
    "create_document", "update_document",
    "resolve_contact", "search_chats",
    "api_call",  # For Miniflux/Gitea/Linkding/etc. integrations
    "lookup_tools",
    # Core UI control (toggles, open panels, switch model/mode, themes).
    # Always available so vague follow-ups ("now make it playful", "make it
    # darker") that don't repeat a theme/UI keyword still keep the tool in
    # reach — without it the model narrates instead of acting.
    "ui_control",
})

COLLECTION_NAME = "odysseus_tool_index"
#: New tool descriptions embedded (and saved) per step.
MCP_INDEX_BATCH = 256


def _instance_collection_suffix() -> str:
    """A short, stable suffix so different Faustus instances never share a
    tool-index collection (PENDIENTES 23-09 noche).

    All instances used the SAME collection (``odysseus_tool_index_fastembed``)
    on the same Chroma server, each with its own tool catalogue. That is
    actively destructive, not just wasteful: `index_mcp_tools` deletes EVERY
    ``tool_type == "mcp"`` row in the shared collection (not only its own)
    before re-adding its own set, so instance A reindexing its MCP tools
    erases instance B's MCP tools from the shared collection until B happens
    to reindex again — and two instances whose catalogues both use a plain
    tool name (``mcp_<name>`` ids, no server/instance in the id) silently
    overwrite each other's document on `upsert` even without a delete.

    `tool_index_collection_suffix` names it explicitly (e.g. to keep two
    instances intentionally sharing one collection, or to pin a name across
    a data-dir move). Left unset, the suffix is derived from a stable hash of
    this instance's own data directory (`src.constants.DATA_DIR`, itself
    ``ODYSSEUS_DATA_DIR`` when set) — different data dirs (the normal way to
    run more than one instance) get different collections automatically,
    with no configuration required.

    Returns "" only when neither an override nor a usable data dir exists
    (e.g. in a unit test with no app config loaded), in which case the
    caller keeps today's unsuffixed, shared collection name -- worse than an
    isolated one, but no worse than before this fix.
    """
    try:
        from src.settings import get_setting
        override = str(get_setting("tool_index_collection_suffix", "") or "").strip()
    except Exception:
        override = ""
    if override:
        return re.sub(r"[^A-Za-z0-9_]+", "_", override).strip("_")[:32]
    try:
        from src.constants import DATA_DIR
        data_dir = os.path.abspath(str(DATA_DIR or "")) if DATA_DIR else ""
    except Exception:
        data_dir = ""
    if not data_dir:
        return ""
    return hashlib.sha256(data_dir.encode("utf-8")).hexdigest()[:10]


#: The tool index's own embedder: tool descriptions are English, the requests
#: mostly Spanish. Measured on the real catalogue (12 requests, both
#: languages): the default English model ranked `upcoming`/`world_search`
#: above everything for a recipe and never put `manage_calendar` first for
#: «Mira mi calendario»; this bilingual one put the right tool first for
#: calendar, mail, WhatsApp, notes, tasks, web and PDF, and scored unrelated
#: requests (a recipe, a percentage) below 0.2. 18 ms per query on CPU.
DEFAULT_TOOL_EMBED_MODEL = "jinaai/jina-embeddings-v2-base-es"

#: Below this cosine score a vector hit is noise for that model, not a
#: candidate (the lexical lane still votes). Only models measured get one.
TOOL_SCORE_FLOOR = {DEFAULT_TOOL_EMBED_MODEL: 0.3}

#: From this score on, a request is about the app whose subject it resembles
#: (`ToolIndex.app_scores`), and apps this close behind the first count too.
#: Models without an entry do not use the app lane.
#: Measured over the 5,500 connector tools of a real installation, two sets of
#: requests in Spanish and English, right tool among the first five: 51 -> 63
#: of 70 with the requests at hand while writing the subjects, 34 -> 49 of 65
#: with others; requests for Faustus's own tools stay as they were.
APP_TOPIC_FLOOR = {DEFAULT_TOOL_EMBED_MODEL: 0.35}
APP_TOPIC_MARGIN = 0.06
#: How much nearer it has to be when there is little to go on: a request of two
#: words («sí, hazlo»), or one the tool descriptions found nothing for.
APP_TOPIC_DOUBT = 0.1
#: Apps whose first tools one request can bring.
APP_KIT_APPS = 4
#: What the words of an app add to the closeness of its subjects. Measured on the 41 apps with 135 written requests: the right
#: app is among the chosen ones in 120 with both, 106 with the subjects alone, for 1.2 apps per request.
APP_WORDS_WEIGHT = 0.4
#: How much of its vocabulary has to be an app's own to go by the words alone, and how far behind the best one another app may be.
APP_WORDS_ALONE = 0.6
APP_WORDS_MARGIN = 0.06
#: And for the app of something that is asked of any of them (propose changes, undo), when nothing else says which one.
APP_WORDS_HINT = 0.3
_COMMON_WORDS = frozenset(
    "para como esta este estos estas pero cuando donde sobre entre desde hasta todo toda todos todas cada tiene tengo quiero hazme dame dime cosa "
    "cosas puedo hacer haga hace hecho antes despues ahora luego mismo misma that this with from what when where have your they them their will "
    "would should also into about then than been were which there here just only some more most other".split())
_PART_RE = re.compile(r"(?:[.;:\n]+|,\s+(?=(?:y|e|pon|mete|apunta|añade|saca|guarda|haz|and|then|put|add|save|make|set)\b))\s*", re.IGNORECASE)


def _word_stems(text: str) -> Set[str]:
    plain = "".join(c for c in unicodedata.normalize("NFKD", str(text or "").lower()) if not unicodedata.combining(c))
    return {word[:6] for word in re.findall(r"[a-z]{4,}", plain) if word not in _COMMON_WORDS}


#: What is answered out of what one knows or out of the message itself. Without accents and in lower case.
_ON_THE_SPOT_RE = re.compile(r"""^\W*(?:(?:por\ favor|please|puedes|podrias|can\ you|could\ you|oye|ahora|now)\W+)*(?:
    explica(?:me|nos|r)?\b | explain\b | (?:que|what)\ (?:es|son|is|are)\ (?!lo\b) | como\ funcionan?\b | (?:que|what)\ (?:opinas|piensas|do\ you\ think)\b
  | (?:escrib[ea]|haz|hazme|escribeme|dame|dime|cuentame|crea|write|give\ me|tell\ me|make|create)(?:\ me)?\ (?:(?:un|una|unos|unas|el|la|a|an|the|some|tres|cinco|three|five|\d+)\ )?(?:\w+\ ){0,2}?
      (?:funcion|function|script|regex|programa|program|consulta|query|poema|poem|chiste|joke|ideas?|sinonimos?|synonyms?|tabla\ comparando|table\ comparing)\b
  | (?:traduce(?:me|lo)?|translate|corrige(?:me)?|proofread|correct|resume(?:me)?|summari[sz]e|reescribe|rewrite)\b[^:\n]{0,40}:\s*\S
  | (?:refactori[sz]a|refactor|optimiza|optimi[sz]e|depura|debug)\ (?:this|the|esta|este|la|el)\ (?:following\ |siguiente\ )?(?:funcion|function|codigo|code|clase|class|consulta|query)\b
  | (?:convierte|convert|cuanto\ (?:es|son)|how\ much\ is)\ (?:el\ |the\ )?\d
  | (?:hola|buenas|gracias|hello|hi|thanks|thank\ you)\b[^.?!]{0,30}[.?!\s]*$ )""", re.X)
#: A sign that it is about something of the person's all the same.
_OF_THE_PERSON_RE = re.compile(r"\b(?:mis?|mi[oa]s?|nuestr[oa]s?|my|our|mine|tengo|tenemos|guarde|guardado|apunte|saved|hoard|proyecto|project)\b")


def asked_on_the_spot(request: str) -> bool:
    """Whether a request asks for an explanation, a piece of code, a translation of what it carries or a little talk.

    Any app has a word in common with «explícame qué es la fotosíntesis», and its first tools then cost an ordinary turn
    a couple of thousand tokens for nothing. Such a request brings an app only when its words name one clearly."""
    text = " ".join("".join(c for c in unicodedata.normalize("NFKD", str(request or "").lower()) if not unicodedata.combining(c)).split())
    return bool(_ON_THE_SPOT_RE.match(text)) and not _OF_THE_PERSON_RE.search(text[:400])


def _request_parts(text: str) -> List[str]:
    """The whole request and, when it orders several things, each of them (at most eight)."""
    whole = " ".join(str(text or "").split())[:600]
    parts = [part.strip() for part in _PART_RE.split(str(text or "")[:2400]) if len(re.findall(r"\w{4,}", part)) >= 2]
    return [whole, *(p[:300] for p in parts if p != whole)][:9] if len(parts) > 1 else [whole]


def tool_embed_model() -> str:
    """Setting `tool_index_embed_model` ("" = the app-wide default model)."""
    try:
        from src.settings import get_setting
        value = get_setting("tool_index_embed_model", DEFAULT_TOOL_EMBED_MODEL)
    except Exception:
        value = DEFAULT_TOOL_EMBED_MODEL
    return str(value if value is not None else DEFAULT_TOOL_EMBED_MODEL).strip()


def _tool_lanes(base_name: str):
    """The tool index's lanes with its own embedder, or the default one when
    that model cannot be loaded (offline first run, a bad setting)."""
    model = tool_embed_model()
    lanes = build_embedding_lanes(base_name, model or None) if model else []
    if model and not any(lane.name == LANE_FASTEMBED for lane in lanes):
        logger.warning("tool index: embedder %s unavailable; using the default", model)
        lanes = build_embedding_lanes(base_name)
    if not model:
        lanes = build_embedding_lanes(base_name)
    return lanes


def instance_collection_name() -> str:
    """The (possibly per-instance-suffixed) base collection name to hand to
    `build_embedding_lanes` / the in-memory lane. Each embedding lane still
    appends its own ``_fastembed``/``_custom`` suffix on top of this."""
    suffix = _instance_collection_suffix()
    return f"{COLLECTION_NAME}_{suffix}" if suffix else COLLECTION_NAME

# ── Tool description registry ──
# Each tool gets a searchable description that helps retrieval.
# These are richer than the system prompt one-liners — they're for embedding.
BUILTIN_TOOL_DESCRIPTIONS: Dict[str, str] = {
    "unity": "Local Unity editor scene and asset operations. Read hierarchy and serialized properties; edit components with undo, HDRP materials, prefabs, scenes, selection and Play mode. Run real EditMode/PlayMode tests, inspect retained jobs and compiler/console errors. Use the unity tool with schema first and the exact project folder. No external API. Modifica este componente en Unity, asigna un material HDRP al prefab, ejecuta tests de Blood Arrows y lee sus errores.",
    "godot": "Local Godot 4 project scene operations using the installed engine. Create and inspect saved scenes, add nodes, edit typed properties, attach existing scripts, query class properties, and run or debug the project as an explicit local process with stop and output handles. Scene writes return a durable job to poll. Use the godot tool with schema first and the exact project folder. No hosted API. Crea una escena de Godot, añade un nodo al proyecto, cambia sus propiedades y ejecuta el juego para ver los errores.",
    "plan_media_transform": "Preflight a local media conversion without writing: convert/resize image to PNG JPEG WebP, or extract the first audio track from audio/video to WAV MP3. Reports requirements, loss of transparency/quality, limits and missing FFmpeg. Planificar conversión, redimensionar imagen, extraer audio de vídeo.",
    "transform_media": "Convert and resize local single-frame images to PNG JPEG WebP, or extract audio from video/audio to WAV MP3 using a fixed validated recipe. Writes a NEW workspace file, preserves original, no shell/filter code. Checks output and returns source/output hashes. Convertir foto, reducir resolución, extraer audio. Use plan_media_transform for read-only preflight. Not AI generation, video encoding, transcription or subtitles.",
    "bash": "Run shell commands on the server. Install packages, git operations, builds, system info, process management. Prefer a dedicated tool whenever one fits the job (file read/write/edit, search, listing); use bash only for what no dedicated tool covers. Do not use for web lookup/search; use web_search or web_fetch when web tools are available.",
    "powershell": "Run a PowerShell script on the Windows host: .bat/.cmd launchers, winget/choco installs, Start-Process, Windows services, registry, WMI, scheduled tasks, paths with backslashes, the project's .venv\\Scripts\\python.exe. Ejecutar un .bat, instalar con winget, lanzar un script .ps1, comandos de Windows. Use bash for POSIX one-liners. Long jobs: first line #!bg (same detached job card as bash).",
    "python": "Execute Python code for computation, data processing, math, scripting, and parsing. Not for writing code for the user. Prefer a dedicated tool for reading, writing, or searching files; use python only for what no dedicated tool covers. Do not use for web lookup/search; use web_search or web_fetch when web tools are available.",
    "web_search": "Quick single web lookup for a fact, current event, latest/current information, or doc mid-task. Use this instead of bash/curl/python/requests for web searches. NOT for 'research X' / 'do research on X' requests — those are deep-research jobs (use trigger_research). web_search = one query; trigger_research = a full researched report in the sidebar.",
    "web_fetch": "Fetch and read the text content of a specific URL/website the user names (e.g. 'check example.com', 'open this link'). Use when you have a concrete URL; for open-ended lookups use web_search instead.",
    "read_file": "Read a file from disk and return its contents. View source code, config files, logs; the text of a PDF, Word, PowerPoint, Excel or EPUB document; an image as the picture itself. Supports an optional line range (offset/limit) for large files. Leer fichero, abrir PDF, contrato, documento, texto del PDF.",
    "inspect_media": "Inspect local images, audio and video: width, height, dimensions, display orientation, transparency channel, format, duration, codecs, tracks, sample rate and channels. Measure before editing or converting media, without a model or shell. Imagen, vídeo, audio, dimensiones, duración, resolución, pistas. Does not transcribe or describe visual content.",
    "inspect_deliverable": "Inspect a real deliverable file and extract bounded text and structural facts: PDF pages/text, PowerPoint slide text/notes/images/SVG/charts, Word paragraphs/tables/images, Excel sheets/cells/formulas, CSV rows, image metadata, audio/video streams, DesignCraft pages/stories/image frames and VectorCraft artboards/nodes. Returns path, size and SHA-256. Read-only; does not render or score quality, recalculate formulas, or transcribe media. Revisar entregable real, validar archivos de salida, inspeccionar PDF, PPTX, DOCX, XLSX, CSV, notas, gráficas, fórmulas.",
    "inspect_image": "Look closely at ONE image, photo, scan or PDF page: crop a region, zoom, rotate, enhance (autocontrast/sharpen/grayscale/threshold), overlay a labelled grid (cells like C4), and ask the vision model a SPECIFIC question about it, count people/figures/objects tile by tile -- or detect circles/rectangles/lines locally with no model at all, or compare two images. Use this instead of trusting read_file's automatic caption when a small detail (which object a hand-drawn circle marks, a tilted symbol, faint handwriting, where exactly something is) needs a precise, targeted look. Measure a region's pixel count by RGB color and tolerance. Imagen, foto, zoom, recorta, amplía, gira, círculo, marca, dibujo, pergamino, escaneo, cuadrícula, compara dos imágenes, cuántas personas o figuras hay, contar píxeles de un color.",
    "inspect_text": "Count lines, literal characters or regex matches in a declared text file, read pytest progress marks and its summary, or compare two lists of identifiers from declared files. Get the count and entries unique to each list and shared by both, including names extracted with a regular expression. Recuento por línea, contar puntos y saltos de pytest, comparar manual con catálogo, diferencia de listas, contar coincidencias, extraer identificadores entre acentos graves.",
    "grep": "Search file CONTENTS for a regex across a directory tree (ripgrep-backed, honours .gitignore). Returns file:line:match. Use to find where code/symbols/strings live — prefer over bash grep.",
    "glob": "Find FILES by glob pattern (e.g. '**/*.py'), newest first. Use to locate files by name/extension — prefer over bash find/ls.",
    "ls": "List a directory's entries (folders then files with sizes). Use to see what's in a folder — prefer over bash ls.",
    "find_symbol": "Find where a symbol (class/function/method/constant) is DEFINED, using the incremental code index (IDX-02) instead of reading files one at a time. Respects .gitignore/.faustusignore and skips vendor/build/binary files. PREFER this over grep for 'where is X defined' questions.",
    "callers": "Find lexical callers of a symbol — every place its bare name appears immediately followed by '(' — with file and line, using the incremental code index (IDX-02/IDX-03). PREFER this over grep for 'who calls X' questions on an indexed workspace.",
    "tests_for": "Find candidate test files for a symbol or a file path, by convention (test_<module>, tests/**/test_* that names the module or mentions the symbol) using the incremental code index (IDX-02/IDX-03/QA-02).",
    "get_workspace": "Return the absolute path of the active workspace folder the user is working in. File tools are confined to it; the shell starts there but is not sandboxed. Call this first when the user refers to 'the project'/'the code'/'this folder' without giving a path, instead of asking them.",
    "write_file": "Write/create or fully rewrite a file ON DISK (source code, configs, project files). Use for new files or full rewrites — NOT create_document (editor panel) and NOT a bash heredoc.",
    "edit_file": "Edit an existing file ON DISK by exact string replacement (fix a bug, change a function). Shows a diff. The tool for changing files on disk — NOT edit_document (editor panel) and NOT bash sed/heredoc.",
    "apply_patch": "Apply a multi-file patch to source files ON DISK. Use for implementation, refactors, and bug fixes where several edits belong together. Workspace-confined and returns a diff. Prefer over bash redirects/heredocs/sed.",
    "todowrite": "Maintain a structured task list for the current coding session. Use for multi-step code work: inspect, edit, test, and mark statuses current.",
    "delegate_agents": "Run 2-4 independent sub-tasks with parallel sub-agents in the same workspace and get an evidence-based report (files changed per worker). Use for big jobs that split into separate pieces; each worker can be limited to one tool category; multi-agent, swarm, workers, delegate.",
    "create_document": "Create a new document in the editor panel. For code, articles, text content longer than 15 lines, unless an already-open document/email draft is the obvious target. If an email compose draft is open, edit that draft instead of creating another document.",
    "edit_document": "Preferred tool for editing an existing document — targeted find-and-replace. Use for any small change: add a function, fix a bug, tweak a section, rename things.",
    "update_document": "Replace the entire active document content. ONLY for full rewrites (>50% changed). Do not use for small edits — use edit_document instead.",
    "suggest_document": "Suggest changes to the active document with explanations. For code review, proofreading, feedback requests.",
    "generate_image": "Generate an AI image from a text prompt. Specify model, size, and quality. Art, illustrations, photos.",
    "chat_with_model": "Send a message to a different AI model. Compare responses, get specialized help, delegate tasks.",
    "ask_teacher": "Ask a more capable model for help with a difficult problem. Escalate complex tasks.",
    "pipeline": "Run a multi-step AI pipeline with multiple models. Chain tasks together in sequence.",
    "list_models": "List all available AI models and their endpoints.",
    "manage_session": "Chat management: rename, archive, delete, or fork chats (the UI calls these 'chats'; internally 'sessions'). Use for 'rename my chats', 'rename this chat', 'archive/delete a chat'.",
    "manage_memory": "Memory management: list, add, edit, delete, or search persistent memories. For facts about the USER (their name, preferences, where they live). NOT for info about ANOTHER person — addresses, phones, emails belonging to a contact go in manage_contact, not memory.",
    "manage_skills": "Skill management: add, update, publish, or search reusable skills/presets.",
    "manage_tasks": "Scheduled task management: list, create, edit, delete, pause, resume, or run cron tasks. Recurring reports and watches as Home cards: daily weather for a place (qué tiempo hace, el tiempo, weather), news briefings on a topic (briefing, noticias), watch a shop page for stock (avísame cuando, stock, disponible, reposición), mail digests (resúmeme el correo), 'que se repita cada día', 'cada mañana', 'every hour'.",
    "manage_endpoints": "Endpoint management: list, add, delete, enable, or disable model API endpoints.",
    "manage_mcp": "MCP server management: list, add, delete, reconnect servers, refresh one server's tool list, or list available tools.",
    "manage_webhooks": "Webhook management: list, add, delete, enable, or disable webhooks.",
    "api_call": "Call a configured API integration by name (Home Assistant, Miniflux, Gitea, Linkding, Jellyfin, RSS reader, git forge, bookmark manager, smart home, or any other registered service). Make a GET/POST/PUT/PATCH/DELETE request to the integration's endpoint path, with an optional JSON body. Use whenever the user asks to query or control one of their connected integrations/services.",
    "manage_tokens": "API token management: list, create, or delete API access tokens.",
    "manage_documents": "List, read, delete, or tidy documents in the editor panel. action='list' returns clickable rows (most-recent first) so the user can open any doc by clicking. action='read' (aka view/open/get) with document_id returns the content; supports offset=<N> + limit=<N> to page through large docs (response includes next_offset when more remains, so you can keep calling with offset=next_offset). action='delete' with document_id removes a doc (only way to delete). Use this for ANY 'show/read/list/open my documents/docs/files/notes' request — never shell or curl.",
    "manage_research": "List, read/open, delete, or incrementally refresh saved DEEP RESEARCH results from the Library. action='list' returns clickable [query](#research-<id>) rows (most-recent first). action='read' (aka open/view/get) with id returns the report + sources. action='freshness' (aka plan) shows which sections are stale. action='refresh' starts a new run that only redoes stale sections (noop if still fresh unless force=true). action='delete' with id removes it. Use this for ANY 'open/read/find/delete/update/refresh my research / that report / the research on X' request. NOTE: this is for EXISTING research; to START new research use trigger_research.",
    "manage_settings": "Change ANY real app setting (the ones the Settings panel writes) so the user never has to open it: TTS voice/provider/speed, STT, search engine + result count, default/teacher/task/utility/vision/image/research models, image quality, reminder channel (browser/email/ntfy), agent timeout/tool-call budget, and more. action=set with key (friendly aliases ok: voice, 'search engine', 'default model', 'teacher model', 'image quality', 'reminder channel'...) + value; get/list/reset too. Also toggles tools on/off (disable_tool/enable_tool/list_tools). Secrets/API keys are read-only. Use for any 'change my…/set my…/use X for…/turn on…' preference request.",
    "create_session": "Create a new chat with a name and model.",
    "list_sessions": "List all chats with their metadata (the UI calls these 'chats'). Use for 'list my chats', 'rename all my chats' (list first, then manage_session to rename each).",
    "send_to_session": "Send a message to another chat. Cross-chat communication.",
    "search_chats": "Search past chats, including imported conversations in local single-user mode. Use for prior chats and imported history.",
    "search_project_chats": "Search earlier conversations only within the active project for prior decisions, discussions, and attempts.",
    "hoard_project_search": "Find prior Hoard projects by name, conversation text, app and date. Recover that project we made the other day, aquel proyecto del otro día, presentación, novela, Tantalus or Prospero work.",
    "hoard_project_recall": "Recall one Hoard project, native IDs, canonical chats, memory scope and existing code workspace before continuing or editing with its real tools.",
    "project_context": "List, read, or search the files and folders attached as working roots to the active project. These roots may also be modified with normal file tools.",
    "manage_project_context": "Attach, detach or configure a source in the active project's DURABLE context, so it stays available in every other chat of that project: 'attach' links a document, artifact, generated image, file or folder (source.kind 'active_document' means the document just created or edited here); 'detach' removes a link and never the source itself; 'update' changes its label, role, tags, retrieval policy or pinned version; 'refresh' re-checks the source for changes; 'inspect' and 'list' report what is linked and whether it is still current. Use for 'add this document to the project', 'save this image as a project reference', 'link that folder to the project', 'pin this version as the requirements', 'remove the old draft from the project context', 'what sources does this project have'. The project is resolved from the current chat — never pass a project id.",
    "project_objectives": "Read ('list') or update ('apply') the active project's objectives dashboard. Updates are typed ADD/EDIT/KILL deltas with a rationale, never a rewrite of the list; statuses must reflect what actually changed on disk.",
    "project_workspace": "Manage current project instructions, durable memories and project skills. Read/write instructions and memory files; browse saved/bundled skill libraries, list GitHub repository skills, import a skill folder or URL, install and activate a previously reviewed digest, deactivate. Use for recuerda esto en el proyecto, cambia las instrucciones, instala una skill, busca skills en GitHub. Tasks, tags, assignees and acceptance criteria use board_create/board_update.",
    "manage_teach_mode": "Teach Faustus a repeatable procedure by recording semantic tool calls in the active chat. Start/stop a demonstration, compile it into a candidate, simulate and validate it with evidence. Human approval and installation cannot be granted by the agent itself.",
    "capability_health": "Inspect Immune System health for skills, workflows, tools, connectors, models and procedures; register health contracts, record evidence-based assessments, and report real failures for deduplication and quarantine.",
    "branch_futures": "Create two to twelve isolated alternatives from one frozen base, start branches, submit observed results and compare them by declared criteria. Branches cannot perform real external effects; selection and commit stay human-controlled.",
    "expert_review": "Review your writing with one of your specialist experts — each expert is its own profile plus its own indexed corpus of books. 'review' returns typed span deltas (EDIT/ADD/KILL over character offsets of your original text, each carrying its quote, rationale, rubric rule and severity) instead of rewritten prose; every correction is either ANCHORED to that corpus, naming which book and page it came from, or plainly labelled \"model's opinion, not the corpus\" — page numbers are copied, never invented. 'bible' reads this project's story bible or checks writing against it for continuity errors: whose eyes were green in chapter 3, who was already dead. 'experts' reads one profile, 'apply' splices accepted deltas into your text, 'feedback' reports how many corrections were accepted or rejected. Use for 'review my chapter', 'revisa este capítulo', proofreading against style corpora, continuity checks.",
    "whatsapp_read": "Read the user's WhatsApp messages and chats through the paired bridge: what people wrote, unread messages, summarise a conversation, list chats or contacts (whatsapp, wasap, guasap, mensajes, chat, grupo, qué me han dicho, resume lo que me ha escrito).",
    "whatsapp_send": "Send a WhatsApp message from the user's own account to a contact, group or phone: 'dile a X que…', 'mándale a X', 'escríbele a X por whatsapp', 'contesta a X', 'avisa al grupo'; can quote a message and attach a file or voice note. The user approves each send.",
    "whatsapp_react": "React to a WhatsApp message with an emoji: 'ponle un corazón al último mensaje de X', 'reacciona con un pulgar'. The user approves it.",
    "review_candidature_mail": "Review the mailbox for employer replies to job applications — rejections, interviews, offers — and update Jobhunter's Hoard (candidaturas, rechazos, entrevistas, ofertas, jobhunter, jubhunter, hoard) with them, putting interviews on the calendar. One call covers the last N days: list, read (never marking read), classify, match to the application, record (idempotent) and create the calendar event. Use for 'revisa mi correo y actualiza qué empresas me han rechazado / me han dado entrevistas en jobhunter's hoard', 'check my mail for interview invitations and put them on the calendar'.",
    "verify_claim": "Fact-check one claim against its source text before repeating it: verify, corroborate, cite, catch hallucinated statistics and invented citations. Four deterministic layers, cheapest first — verbatim occurrence; occurrence after folding case and accents; content-word overlap; then figures and proper names, where every number and every capitalised name claimed must occur in its source. That last layer catches fabricated figures, and only ever refutes: passing it never counts as support. Answers supported, which layer settled it, confidence, and exactly which terms were missing. No judge model, so nothing can be talked into agreeing. Use before quoting fetched pages, citing documents, or reporting statistics you did not compute.",
    "memory_rules": "Learned memory: rules and facts scored by what happened after they were used. 'add' stores a reusable lesson (level 'procedural' for a rule to follow, 'semantic' for a durable fact), 'search' finds the relevant ones with their ids, 'feedback' credits ('helpful') or blames ('harmful') one by id, 'list' shows what is stored. Use it when a turn taught you something reusable, or when an injected rule turned out to be right or wrong.",
    "run_code": "Compose tool calls in ONE round with Python: `tools.call(name, args)` uses normal policy, approvals and disabled-tool checks; `tools.list()` lists available tools. Runs in a container that sees only the workspace (read-only by default), with no network unless granted and none of Faustus's environment; refused when the container backend is unavailable. Only the explicitly selected host runtime runs on the host without confinement. Optional `allowed_hosts` limits one run's network to a list of hosts (omit = usual network, [] = none); the result's `network` says which enforcement applied. Bounded by wall time, bridged call count and output size. Disabled by default. Componer llamadas, Python confinado, varias lecturas en un paso, hosts permitidos por ejecucion.",
    "read_overflow": "Re-read the ORIGINAL body of a tool result that mid-turn context compaction spilled to disk, by the id in its stub (`[overflow id=<sha256> ...]`). Use when you need a detail the stub's short preview omitted; the re-read is recorded with its cost against this run. Recuperar salida recortada, cuerpo completo, overflow id.",
    "read_artifact": "Read back the full text of an artifact by id — a character range (`start`/`end`) or a `query` substring with context — to read past a `[... chars omitted; open the artifact ...]` truncation an oversized tool result left behind. Only your own artifacts resolve; anyone else's id reads as not found. Abrir artefacto, leer resultado guardado, buscar en la salida completa.",
    "artifact_search": "Full-text (BM25) search over offloaded tool results instead of paging through read_artifact blindly. Scoped to your own artifacts in the current session by default; optionally narrow to one artifact_id. Each hit gives the artifact id and a start/end char range to pass straight to read_artifact. Use when you need to find WHERE a term occurs in a large stored result, not just re-read a known range. Buscar dentro de un artefacto, encontrar un término en el resultado guardado.",
    "lookup_tools": "Search the tool catalog and load schemas on demand. Use when a needed tool is not in this turn's native schema list, or before saying a tool is unavailable. Pass `query` (what you want to do, in Spanish or English) and/or `names` (exact tool names). Returns matching tools with summaries and schemas; they become native function calls on the next round and can be called now as a fenced block. Buscar herramientas, catálogo, cargar schema, qué tool uso para.",
    "ask_user": "Ask the user a multiple-choice question to get a decision or clarification. Use this when the task is genuinely ambiguous and the answer changes what you do next — pick between approaches, confirm an assumption, choose among options — instead of guessing. Provide a clear `question` and 2-6 `options` (each with a short `label`, optional `description`). Omit `multi`/keep it false unless the question explicitly permits choosing multiple options. Calling this ENDS your turn: the user sees clickable buttons and their choice arrives as your next message. Don't use it for things you can decide from context or sensible defaults, or for irreversible-action confirmation if a dedicated flow exists.",
    "update_plan": "Write back to the ACTIVE PLAN while executing an approved plan: mark steps done or revise them. After finishing a step call this with the full checklist and that step marked done; when the user asks to change the plan call it with the revised checklist. Always pass the COMPLETE markdown checklist (`- [ ]` / `- [x]`), not a diff. The user's docked plan window updates live. No effect when there is no active plan.",
    # Desktop control (FAUSTUS): see the user's screen and drive mouse/keyboard.
    "desktop_screenshot": "Take a screenshot of the user's desktop / screen (the computer Faustus runs on) and SEE it — the image is attached to your context. Use for 'what's on my screen', 'take a screenshot', 'captura de pantalla', 'mira la pantalla', 'qué hay en pantalla', 'look at the screen', before and after any desktop_click/desktop_type action, or to read a window/app the user is looking at. Optional monitor index or region [x, y, w, h]. Returns screen size, image size and scale; click coordinates are pixels of this image.",
    "desktop_list_windows": "List the visible windows on the user's desktop (titles, screen rectangles, which one is in front). Use for 'what windows are open', 'qué ventanas hay abiertas', 'which app is active', or to find the title/rect to focus or capture a specific window.",
    "desktop_focus_window": "Bring a desktop window to the front by a substring of its title ('focus Notepad', 'switch to Firefox', 'activa la ventana de Excel', 'pon delante la ventana'). Needed before typing into an app. Asks the user for approval on every call.",
    "desktop_click": "Click the mouse on the user's desktop at a point seen in the last desktop_screenshot ('click the OK button', 'haz clic en Guardar', 'pulsa el botón', 'double-click the file', 'right-click there'). Coordinates are pixels of the last screenshot image, or click a visible label by its text (OCR) in apps like Blender with no accessible controls; left/right/double/middle buttons. Asks the user for approval on every call. Take a new screenshot afterwards to verify.",
    "desktop_type": "Type text with the keyboard into whatever has focus on the user's desktop ('type hello in the search box', 'escribe mi nombre en el formulario', 'teclea la contraseña', 'rellena el campo'). Click/focus the target first. Asks the user for approval on every call.",
    "desktop_key": "Press a key or shortcut on the user's desktop: enter, escape, tab, ctrl+s, ctrl+c, ctrl+v, alt+tab, alt+f4, win+d, f5 ('press Enter', 'pulsa Enter', 'guarda con ctrl+s', 'cierra la ventana con alt+f4', 'atajo de teclado'). Asks the user for approval on every call.",
    "desktop_scroll": "Scroll the mouse wheel on the user's desktop (down/up a number of notches, optionally at a point of the last screenshot): 'scroll down', 'baja en la página', 'desplázate hacia abajo', 'sube un poco'. Asks the user for approval on every call.",
    "desktop_snapshot": "Read the control tree of the user's active desktop window — buttons, fields, menus by role/name/automation_id, each with a stable ref — instead of guessing pixel coordinates from a screenshot ('what controls are on this window', 'qué controles tiene esta ventana', 'list the fields in this form'). A ref is only valid until the window/app changes. Windows UIA only today; falls back cleanly elsewhere.",
    "desktop_find": "Search an already-taken desktop_snapshot for a control by name/role, without taking a new snapshot ('find the Save button', 'busca el botón de guardar', 'encuentra el campo de usuario'). Returns fewer, more relevant refs than the full snapshot dump.",
    "desktop_act": "Act on one desktop control by its ref (from desktop_snapshot/desktop_find): invoke/click, select a value, set an edit field's value, scroll, or focus ('click the Save button by name', 'pulsa el botón de guardar', 'rellena el campo de usuario', 'selecciona esta opción del desplegable'). Re-resolves the ref against a fresh read first and refuses if the control moved, was deleted, or is now ambiguous. Asks the user for approval on every call, like desktop_click.",
    "ui_control": "Control the UI and toggle tools on/off. Use this to turn off / turn on / disable / enable individual tools and features: shell (bash), search (web), research, browser, documents, incognito. Open panels (documents library, gallery, email inbox, sessions, notes, memories/brain, skills, settings, cookbook) via `open_panel <name>`. Use `open_email_reply <uid> <folder> reply <body text>` (or structured body) to open an email reply draft document without sending. USE THIS whenever the user says to write/draft a reply or tells you what to say — opening an empty draft or sending immediately is wrong. Body can continue on subsequent lines for multi-line replies. Also switches between chat/agent modes, changes the current model, and applies/creates themes.",
    "list_email_accounts": "List configured email accounts and default status. Use before reading or sending mail when the user mentions Gmail, work mail, custom domain mail, another mailbox, or asks to compare/check multiple inboxes.",
    "list_emails": "List emails for a folder/account, newest first, including read messages by default. Shows subject, sender, date, UID, account, and AI summary. Check inbox, find emails needing replies. Supports account from list_email_accounts for Gmail/work/custom mailboxes. For last/latest/newest email, use max_results=1 and unread_only=false.",
    "read_email": "Read the full content of a specific email by UID or Message-ID. View email body, check details. Supports account from list_email_accounts when the UID belongs to a non-default mailbox.",
    "scan_email_unsubscribes": "Scan recent email headers for spam/newsletter unsubscribe candidates. Review-only; returns UIDs, reasons, and mailto/web unsubscribe methods.",
    "unsubscribe_email": "Execute an approved unsubscribe action by UID. Mailto methods are sent/staged; web URL methods return exact browser/web instructions.",
    "send_email": "Send a new email via SMTP. Provide recipient, subject, body, and optional account from list_email_accounts. For replying to a thread use reply_to_email instead.",
    "reply_to_email": "SEND a reply email immediately by UID. Do not use for write/draft/open/start reply requests; use ui_control open_email_reply with body so the user can review. Only use when the user explicitly says to send now. For send requests, use the exact UID and account from latest read_email/list_emails output; never invent UID 1. Threads automatically with In-Reply-To/References, prefixes Re:, marks original as Answered.",
    "archive_email": "Move an email out of the inbox into the Archive folder. Use after handling messages you want to keep but get out of the way.",
    "delete_email": "Delete an email — moves to Trash by default, or expunges permanently with permanent=true.",
    "mark_email_read": "Mark an email as read or unread by toggling the \\Seen flag.",
    "bulk_email": "Perform one action on many emails at once. Use for delete all those, archive these, mark all read, move spam to junk. Takes explicit UIDs from list_emails or all_unread=true. Always pass account for Gmail/work/custom mailbox results.",
    "resolve_contact": "Look up a contact's email address by name. Searches CardDAV address book and sent email history. Use when the user says 'message [name]', 'email [name]', or 'send to [name]' without an email address.",
    "manage_contact": "Save / update / delete / list address-book contacts (CardDAV). Use for info about ANOTHER person — name, email, phone, postal address. Args: action=list|add|update|delete, name, email, phones, address, uid (from list). For 'save this for <person>' / address pastes / phone numbers next to a name, this is the right tool — NOT manage_memory. Do NOT use for facts about the USER ('my name is X'); those are manage_memory.",
    "manage_notes": "Create and manage notes and checklists (Google Keep-style). ALWAYS use this for note/todo/checklist/reminder creation — NEVER hit /api/notes via app_api. Accepts natural-language `due_date` like 'tomorrow at 9am' or '11pm today' (parsed in the USER'S timezone). The due_date IS the reminder — it fires a notification at that time, so do NOT also create a calendar event for the same reminder. Set colors, labels, pin, archive. Do NOT use manage_memory for note content.",
    "manage_calendar": "Calendar event management: list, create, update, delete. Each event can carry a tag/category (event_type — work/personal/health/travel/meal/social/admin/other) and importance (low/normal/high/critical). Resolve today/tomorrow using the Current date and time context, then use ISO datetimes in the user's local wall time; supports all-day events. Use rrule only for explicit recurrence; for update_event pass rrule='' to remove repeats. For event reminders/alarms, pass reminder_minutes; this creates the Notes reminder, so do not also call manage_notes for the same reminder.",
    "download_model": "Download a HuggingFace model to a local or remote server. Specify repo_id (e.g. 'Qwen/Qwen3-8B'), optional server host, and optional include filter for specific files.",
    "serve_model": "Start serving a model with vLLM, SGLang, llama.cpp, Ollama, or Diffusers. cmd MUST start with the binary directly — e.g. `vllm serve /mnt/HADES/models/Qwen3.5-397B-A17B-AWQ --port 8003 --tensor-parallel-size 8 …`. NEVER prefix with `cd …`, `source …`, or chain with `&&`/`||` — those get rejected by the validator. The venv activation (env_prefix) and CUDA env are added automatically from the target host's saved settings. For image/inpainting/diffusion use python3 scripts/diffusion_server.py --model <repo> --port 8100. After launch, call list_served_models for readiness/errors and retry suggestions. If serve_model fails with 'Invalid characters in cmd', simplify to the bare binary + args.",
    "list_served_models": "List currently running model servers in the Cookbook — shows status (loading, ready, idle, error), model name, port, throughput, and serve failure diagnosis/retry suggestions. Use when the user asks 'what's running', 'show my cookbook', 'which models are up', 'what's serving'.",
    "stop_served_model": "Stop a running model server in the Cookbook by session ID or model name. Use when the user says 'kill my cookbook', 'stop the model', 'kill the serve', 'shut down vLLM', 'cancel the running model'.",
    "tail_serve_output": "Read the actual tmux stderr/traceback of a cookbook serve/download task. Use to debug WHY a task is `crashed`/`error` (compute_89 nvcc mismatch, OOM, missing kernels, wrong attention backend, etc.) so you can call serve_model with adjusted flags. Pass session_id from list_served_models; tail defaults to 300, bump if the error references 'see root cause above'.",
    "list_downloads": "List in-progress HuggingFace model downloads in the Cookbook. Shows model name, phase, percent, session ID. Use for 'what's downloading', 'show my downloads', 'check download progress'.",
    "cancel_download": "Cancel an in-progress model download by tmux session ID. Use for 'cancel the download', 'stop downloading X', 'kill the download'. Call list_downloads first to get the session_id.",
    "search_hf_models": "Search HuggingFace for models matching a query (e.g. 'qwen 8B', 'flux', 'llama-3 instruct'). Returns ranked repo IDs with sizes and download counts. Use for 'find a model', 'search huggingface for X', 'what models are there for Y'.",
    "list_cached_models": "List models already cached on disk locally or on a remote host. Accepts friendly Cookbook server names like workstation. Use for 'what models do I have', 'show cached models', 'is X downloaded', 'list my models'. Avoids re-downloading.",
    "list_serve_presets": "List saved Cookbook serve presets (templates with model+host+port+cmd). Call this BEFORE raw serve_model when the user asks to launch a known model manually.",
    "serve_preset": "Launch a saved Cookbook serve preset by name. Reuses the exact tmux command + host the user already saved. Use for 'run stable diffusion 3.5', 'serve vllm-qwen', 'start the inpaint model' — preset-name matches the user's UI labels.",
    "adopt_served_model": "Register an existing tmux model server (one started manually or outside the cookbook flow) into Cookbook tracking AND add it as a chat endpoint. Use when the user (or a previous turn) launched something via ssh+tmux and now wants it visible in the UI, stoppable via stop_served_model, and usable in the model picker.",
    "list_cookbook_servers": "List the cookbook's configured servers (remote GPU boxes + local) and which is the current default. Use this BEFORE download_model/serve_model when the user didn't name a host — to decide where to run, or to ask the user which server when ambiguous. Downloads/serves default to the cookbook's selected server, NOT localhost.",
    "app_api": "Generic loopback to allowed Faustus internal endpoints. Use this when the user wants something the UI can do but there's no named tool for it. Covers calendar, gallery, library/documents, memory, notes, tasks, settings, research, compare, cookbook GPUs/state — allowed UI buttons hit /api/* endpoints and you can hit them too. Sensitive auth/user/admin/shell paths and host-control Cookbook mutation routes are blocked; do NOT use app_api for shell commands, package installs, engine rebuilds, or PID signalling. Use named command tooling for shell commands. action='endpoints' with filter=<keyword> lists available endpoints. action='call' takes method+path+body. Hits same routes the UI uses — auth flows free. NOTE: themes are NOT an API endpoint — use the ui_control tool (create_theme / set_theme), not app_api. SESSIONS/CHATS: do NOT use app_api for these — GET /api/sessions returns EMPTY for tool calls (it's owner-filtered and tool calls authenticate as a different identity). EMAIL ACCOUNTS: do NOT use /api/email/accounts via app_api; use list_email_accounts, list_emails, and read_email instead. To list/rename/archive/delete/fork chats use the list_sessions and manage_session tools instead.",
    "image_job": "Check, collect or cancel an existing image request after a timeout or restart, without starting another render. Use the previous request ID. Estado de imagen pendiente, recuperar imagen, comprobar trabajo, cancelar imagen, parar render.",
    "edit_image": "Edit an owned gallery image. Instruction edits change style, add a person, object or hat through Prospero; inpaint uses an owned same-size mask and the selected studio. Upscale, remove background and harmonize use existing services. Specify image ID, action and prompt. Editar foto, poner sombrero, cambiar estilo, editar zona con máscara.",
    "trigger_research": "Start a deep research job on any topic — appears in the Deep Research sidebar, streams progress, produces a detailed report. Use for 'research X', 'look into Y', 'do deep research on Z', 'investigate'. NOT a scheduled task — it runs now and surfaces in the sidebar.",
    "manage_bg_jobs": "Inspect and control detached background `bash` jobs (the ones started with a `#!bg` marker). action='list' shows this chat's jobs (id/status/age/command); action='output' returns a job's captured output so far (check on a long-running job, or re-read a finished one); action='kill' stops a runaway job by id. Use for 'is the background job done', 'check on that job', 'show the build output', 'kill the background job', 'stop the bg task'. output/kill need a job_id from list.",
    # Lote 54 — tools wired onto libraries built by earlier lotes.
    "rename_symbol": "Rename an identifier (class/function/method/variable) across the workspace using the code index, so only lines that actually reference it are touched — never an unrelated string/comment that happens to share the name. action='plan' (default) shows the impact (definitions/callers/tests) without writing; action='apply' performs the rename. Prefer this over grep+edit_file/apply_patch for a real code rename.",
    "install_dependencies": "Install a project dependency (pip/npm/yarn/pnpm) with control: detects the manager from the lockfile, validates the package name, and never installs globally. action='plan' (default) shows what would run without running it; action='install' (with approved=true) runs it, scoped to the project. Use for 'install X', 'add the Y package', 'npm install Z'.",
    "manage_scripts": "Save and re-run a versioned command recipe with typed parameters (never a raw shell string, so no injection surface), locally or over an already-paired SSH host. action='save' stores/version-bumps a named script; action='run' renders and runs it locally; action='run_remote' runs it on a paired remote host. Use for a command the user wants to reuse rather than retype each time.",
    "manage_desktop_control": "Configure this chat's desktop-control safety policy: an allowlist of windows/apps desktop_click/type/key/scroll may act on (moving focus elsewhere pauses automation), and an opt-in before/after audit trail for every desktop action. Use when the user wants to restrict/scope desktop automation to one app, or wants an audit log of what it did.",
    "capture_evidence": "Turn an already-taken screenshot (from desktop_screenshot or a browser capture) into a recorded piece of evidence: resolution/scale/viewport/timestamp, and a pixel region or point as the exact reference for an edit — never a guessed line of code. action='build' (default) records one; action='compare' diffs a before/after pair; action='check_stale' answers whether a prior capture may still be trusted for the CURRENT page before using it to point at something.",
    "browser_extract": "Apply WEB-06's declared limits to browser extraction: action='paginate' walks already-fetched pages up to max_pages/max_items and says why it stopped; action='detect_restricted_access' flags a login/permission-denied page instead of scraping around it; action='check_form_fill' validates a form fill against field-count/length limits; action='select_download_target' returns one sandboxed file path (never a folder); action='verify_download' confirms a downloaded file's hash/size match before it may be called complete; action='check_login_reuse' checks whether reusing a saved login is allowed for a browser session.",
    "manage_spreadsheet": "Reliable CSV/XLSX handling: action='import_csv'/'export_csv' parse or write CSV/TSV with IDs and dates classified correctly (never turned into scientific notation) and formula-injection blocked on export unless explicitly allowed; action='read_workbook' previews an .xlsx sheet and flags formula cells with no cached value (need recalculation); action='write_range' writes a block of values/formulas into a sheet. Use for CSV/Excel data the user wants imported, exported, previewed or edited.",
    # Lote 87 — git tools for the agent (OBJ-4): "commit this and push" done
    # through tools instead of bash, so they respect the repo's agent git
    # policy and show up in the Source control panel.
    "git_init": "Initialize the current existing project folder as a Git repository. Use for 'create a repository here', 'inicializa este proyecto con git', or when a commit/publish request targets a folder that is not a repo yet. It does not stage the project files automatically.",
    "git_publish": "Create a GitHub repository for the current local repo, add it as origin, and push the current branch by default. Uses the active authenticated GitHub CLI account when unambiguous. Use for 'upload/publish this repo to GitHub' after committing the intended files. Never force-push.",
    "git_radar": "Which git repositories still have work that never left this machine: uncommitted files, unpushed commits, a branch with no upstream, a repo with no remote, conflicts -- across every repository Faustus can see (project folders plus the watched folders), not just the active one. Use for 'what do I have unpushed', 'which projects need a commit', 'did I forget to push anything', 'qué tengo sin subir'. Read-only.",
    "git_status": "Git status of a repo: current branch, ahead/behind its upstream, staged/unstaged/untracked/conflicted files, and recent commits. Use for 'what's changed', 'git status', 'is this repo dirty'. Read-only.",
    "git_log": "Git commit history for a repo (limit, ref). Use for 'show recent commits', 'git log'. Read-only.",
    "git_diff": "Diff for a repo: working tree (default), staged (staged=true), or one commit (commit=sha). Optionally limited to one file. Use for 'show me the diff', 'what did I change', 'diff this commit'. Read-only.",
    "git_branch": "Create a git branch (checked out by default). Use for 'create a branch', 'make a new branch called X'. Refused when the repo's agent git policy disables it unless the user explicitly approved — prefer this over `bash git branch/checkout -b` so it shows up in the Source control panel.",
    "git_checkout": "Switch a repo to an existing git branch. Use for 'switch to branch X', 'check out main'. Refused when the repo's agent git policy disables branching unless the user explicitly approved.",
    "git_commit": "Stage EXACTLY the listed files (never everything) and commit them in a repo, using the repo's own configured author. Use for 'commit this', 'commit these changes'. Refused when the repo's agent git policy disables committing unless the user explicitly approved, or the repo has no configured git identity. Prefer this over `bash git commit` so it respects policy and appears in the panel.",
    "git_merge": "Merge a branch into the repo's current branch. Use for 'merge X into Y', 'merge this branch'. `ff` picks fast-forward vs. always-merge-commit; on conflict the merge is aborted automatically and reported, never left half-resolved. Refused when the repo's agent git policy disables branching unless the user explicitly approved. Prefer this over `bash git merge` so it respects policy and appears in the panel.",
    "git_delete_branch": "Delete a local git branch. Use for 'delete branch X', 'remove that branch'. Refuses the currently checked out branch, and (without force) a branch not fully merged. Refused when the repo's agent git policy disables branching unless the user explicitly approved.",
    "git_push": "Push a repo to its remote. Never force. Use for 'push this', 'push to origin'. Refused when the repo's agent git policy disables push unless the user explicitly approved. Prefer this over `bash git push`.",
    "git_pull": "Pull a repo from its remote, fast-forward only (never merges). Use for 'pull the latest changes', 'git pull'. Fails clearly if local and upstream have diverged.",
    "git_fetch": "Fetch a repo's remote-tracking refs without touching the working tree. Use for 'fetch', 'check for new commits on origin' before deciding to pull/merge.",
    "github_issue": "Fetch a GitHub issue (title, body, labels, state, comments) by URL, 'owner/repo#12' or a bare '#12', and get back a compact brief plus a suggested branch name. Use for 'read issue #42', 'what does this GitHub issue ask for', or as the first step of 'fix this issue and open a PR'. Read-only, network.",
    "github_labels": "List a GitHub repository's labels (name, colour, description) with `gh`; with `file` (YAML/JSON in the repo) it returns the dry-run plan of a label sync instead (creates, updates, untouched, only-on-GitHub) and writes nothing. Use for 'what labels does the repo have', 'compare the labels with .github/labels.yml', 'lista las etiquetas'. Read-only.",
    "github_labels_sync": "Create or update the repository's GitHub labels from a YAML/JSON file in the repo (`gh label create|edit`; never deletes). A remote write: needs the repo's git policy to allow push AND the user's explicit approval of the plan (retry with user_confirmed once they say yes). Use for 'sync the labels', 'sincroniza las etiquetas de GitHub con el archivo'.",
    "github_notes": "Draft release notes in markdown from the merged PRs / commits between two refs (default: last tag to HEAD), grouped by label or conventional-commit type (features, fixes, docs...). Works from local git when gh is unavailable and says why labels were not used. Use for 'release notes', 'changelog since the last tag', 'notas de la versi\u00f3n'. Read-only.",
    "github_release_check": "Check a release is ready and return a checklist: clean working tree, branch pushed, tag free or on HEAD, CI status of HEAD (gh run list), open blocker issues/PRs, version strings consistent across package.json/pyproject/Cargo/VERSION. GitHub items are skipped with the reason when gh is missing or unauthenticated. Use for 'is this ready to release', 'release check v1.2.0', 'comprueba que la versi\u00f3n est\u00e1 lista'. Read-only; never tags or publishes.",
    "git_open_pr": "Open a GitHub pull request for a branch already pushed to origin (refuses and tells you to `git_push` first if it isn't). Defaults to the repo's default branch and the current branch; adds 'Closes #N' when given `issue_ref`. Use for 'open a pull request', 'create a PR for this branch', 'submit this fix as a PR'. Never pushes. Refused when the repo's agent git policy disables push unless the user explicitly approved.",
    # Lote 92 (OBJ-6) — project work board (FAU-12 style ids): the project's
    # task list, so the agent never has to reread a markdown backlog in full.
    "board_list": "List this project's board issues (FAU-12 style ids), filtered by status/type/assignee/priority/label or a text search. Use for 'what's on the board', 'list open bugs', 'my assigned issues', 'qué issues hay abiertas'. Read-only.",
    "board_ready": "List issues ready to work on right now in this project: open/in_progress with no open blocker. Use for 'what's pending', 'what should I work on', 'qué hay pendiente en este proyecto', 'qué puedo hacer ahora' — instead of reasoning over the whole backlog yourself. Read-only.",
    "board_get": "Full detail of one board issue: body, comments, history, links and linked commits/sessions. Use for 'show me FAU-12', 'what's the status of that bug'. Read-only.",
    "board_create": "File a new board issue (bug/idea/feature/task/chore) for the current project and return its id. Use whenever the user reports a bug, asks for a feature, drops an idea, or says to note/apunta/track something for the project — 'apunta que hay que revisar el login', 'crea una tarea para X', 'this is broken, file a bug'. Always cite the returned id back to the user.",
    "meeting_actions_to_board": "Preview or create this project's board tasks from the explicit Action items in a saved Faustus meeting. Preserves a link to the meeting and source line; repeated calls reuse existing issues. Use for 'pasa las acciones de la reunión al tablero'. commit=false previews; commit=true creates. Cite returned issue IDs plainly; do not invent issue links.",
    "board_update": "Change an existing board issue's title/body/type/status/priority/assignee/labels — mark it done, reprioritize, reassign, reopen. Use for 'marca FAU-12 como hecho', 'close that bug', 'reassign this to me', 'bump the priority'.",
    "board_comment": "Add a comment to a board issue — a progress note, a decision, why something changed. Use for 'add a note to FAU-9', 'log that we tried X'.",
    "board_link": "Relate two board issues: blocks/blocked_by, relates_to, duplicate_of, discovered_from. Use for 'FAU-12 blocks FAU-9', 'these are duplicates', 'this was found while working on FAU-3'.",
    "board_claim": "Atomically claim a board issue — mark it in_progress and assign it (to yourself/the agent by default). Use for 'I'll take FAU-12', 'assign this to me', 'start working on that bug'.",
    # ADP-18/19/20 — versioned requirements (REQ-N style ids, sequential per
    # project), with immutable revisions and a linked/implemented/tested/
    # verified/stale coverage matrix, so the agent never has to reread the
    # whole spec.
    "req_list": "List this project's requirements (REQ-N style ids), filtered by status/source or a text search. Use for 'what are the requirements', 'qué requisitos tenemos', 'list accepted requirements'. Read-only.",
    "req_get": "Full detail of one requirement: title, text, acceptance criteria, status, and its links. Use for 'show me REQ-3', 'what does that requirement say exactly'. Read-only.",
    "req_matrix": "Coverage matrix for one requirement or the whole project: linked/implemented/tested/verified/stale, each an independent fact. Use for 'is REQ-4 implemented', 'what's still not covered', 'está eso probado y verificado'. Read-only.",
    "req_propose": "File a new requirement as a MODEL PROPOSAL (always status: proposed — only a human accepts it). Returns its key; always cite it back. Use when the user states a new requirement or acceptance criterion, or you infer one that should be tracked — 'apunta esto como requisito', 'this should be a requirement'.",
    "req_link": "Attach evidence to a requirement — a file that implements it, a test that exercises it, a run/test result that verifies it, or a board issue. A workspace-escaping file target is refused. Use for 'link this file to REQ-3', 'this test covers that requirement', 'mark that this commit implements REQ-5'.",
    # Project concepts — the agent's own persistent, per-project graph of
    # architecture concepts, queried semantically so understanding survives
    # across sessions instead of being re-derived every time.
    "concepts_understand": "Semantic search over this project's own concept graph: returns the closest concepts to a query plus their one-hop neighbours. Use for 'how is X handled in this project', 'what do we already know about this subsystem', before exploring an unfamiliar area of the codebase. Read-only.",
    "concept_get": "Full detail of one project concept: summary, details, refs, incoming/outgoing edges, children. Use for 'tell me about the <X> concept', 'what does this concept depend on'. Read-only.",
    "concepts_roots": "Top-level concepts recorded for this project, with child counts. Use as a first orientation call — 'what are this project's main concepts', 'give me the lay of the land'. Read-only.",
    "concept_upsert": "Record or update a project concept — a feature/module/pattern/config/decision/component the agent just understood, with a summary and file/symbol refs it's grounded in. Use whenever you work out what a subsystem is or why it exists, so the next session doesn't have to re-derive it — 'remember that this is how auth works here'.",
    "concept_link": "Attach a typed relation (connects_to/depends_on/implements/calls/configured_by) between two existing project concepts. Use for 'this feature depends on that module', 'note that X implements Y'.",
    "concept_remove": "Soft-delete a project concept that described something removed or was simply wrong; its history is kept. Use for 'that concept is no longer accurate, remove it'.",
    # OBJ-30 — declare the design before writing code.
    "plugins_list": "The user's own applications this Faustus can use as plugins: what each lends (job contexts, manuscripts, documents, credentials), whether it is connected, whether it is running, whether Faustus can start or show it. Ask before concluding a capability is missing - 'do I have anything for my CV', 'what can you reach', 'is my writing app connected'. Read-only.",
    "coworker_list": "Read the owner's persistent coworkers, responsibilities, saved notes and mission receipts. Dots, compañeros, agentes persistentes, historial de encargos. Inspect before assigning or editing.",
    "coworker_save": "Create or edit a persistent coworker with a role, user-maintained notes, existing agent definition, relevant Hoards and active/paused/archived state. Crear compañero, guardar responsabilidad, preparar equipo personal.",
    "coworker_run": "Assign a saved coworker a mission in the current chat under existing agent permissions; record evidence and reuse request_id to inspect without repeating. Encargar trabajo al compañero, pedir al diseñador o ingeniero de IA.",
    "plugin_app": "Start one of the user's connected applications, or bring it up on screen. Use it when you need a plugin's tools and its app is down, and when asked to open one - 'open my writing app', 'show me the editor', 'start Dorian'. Never stops anything; refuses rather than guesses when an app has no saved way to start.",
    "design_canvas": "Declare the design BEFORE touching code and file it in the project graph: requirements, entities, approach (with the rejected alternative), structure, operations, norms, safeguards. Use at the start of anything bigger than a one-line change — 'design this before you build it', 'plan the refactor first', a new subsystem, a feature spread across several files. Costs one model call; not for a typo or a rename.",
    "context_recall": "Recall context the packet omitted to fit the budget: bring back, read in full, reopen or expand an item listed as [ctx:<id>] in the omitted_for_budget footer — a memory, document excerpt, file or earlier message the compiler had to leave out. Returns the complete text with provenance (source reference, section, why it was omitted). Use it instead of searching again for something the context already said exists.",
    "brain": "The user's second brain: a markdown vault of notes plus typed entities (people, places, tools, projects) with facts and relations over time. Actions: search (notes + entities), read (one note), write (create a note or edit an existing one's editable zone), append (add to a note without erasing it), entity (a person/thing's full profile, by id or name), timeline (one entity's dated history, or a cross-entity one), neighbors (the local note/entity graph), daily (today's or a given day's daily note), facts (bitemporal relations: current, as_of world date, or known_at what the brain believed then). Use for 'note this in my brain' / 'apunta en mis notas', 'what do I know about <person>' / 'qué sé de <persona>', keeping a running wiki, or 'what changed recently'.",
    # CMP-13 (W2-G) — isolated, comparable alternatives: try more than one
    # approach to the same task without one overwriting the other or the
    # user's own edits, then compare and apply the one that worked.
    "alt_start": "Start a new experiment: try more than one approach to the same task, each fully isolated (a git worktree, a directory snapshot, or a text snapshot). Returns the experiment id and each alternative's id — always cite the experiment id back. Use for 'let's try this two different ways', 'try it again without losing the first attempt', 'compare a quick fix against a proper refactor'.",
    "alt_compare": "Diff every alternative of an experiment against its shared base, and see which files more than one alternative touches. Use for 'how do these two attempts differ', 'which one changed less', 'did they touch the same files'. Read-only.",
    "alt_apply": "Merge one alternative's changes into the user's main copy — a three-way merge that never discards a manual edit made there since the experiment started. On a conflict nothing is written; relay the conflicting files to the user rather than guessing. Use for 'go with the second one', 'apply that alternative'. Refused unless the user explicitly approved.",
    # Reach (R1) — eyes on the internet: ordered backend fallback per channel.
    "reach_read": "Read a URL or channel-native id from web, YouTube (transcript + comments), GitHub (repo/README or issue/PR with comments), Reddit (thread/subreddit), X/Twitter (a post), Hacker News (item + comments), RSS/Atom, arXiv (abstract) or Wikipedia (summary). Falls back across backends automatically and reports which one served it. Use for 'read this YouTube video', 'summarize this GitHub issue', 'what does this reddit thread say', 'get me this tweet', 'read this HN thread's comments'.",
    "reach_search": "Search inside one or more Reach channels — GitHub repos/code, Reddit, Hacker News, arXiv, Wikipedia (X search only via a browser session or configured Nitter). Use for 'search GitHub for X', 'find reddit posts about X', 'search arxiv for papers on X', 'look this up on wikipedia'.",
    "reach_doctor": "Health check for every Reach channel/backend: ready / needs config / unavailable, which backend is active, an 'N/M ready' summary. Pass live=true for one real cheap probe per backend. Use for 'why did reading that link fail', 'what internet sources can you actually reach right now', 'check reach health'.",
    # Code graph (R2, Reach wave): a persistent, per-workspace graph of
    # symbols/calls/imports/routes (src.code_graph, over
    # src.context_engine.code_index) so architecture and call-tracing
    # questions are answered from an index instead of reading whole files.
    "code_graph_index": "Build or refresh the persistent code graph (symbols, calls, imports, HTTP routes) for a workspace — incremental by file hash. Use before other code_graph_* tools on a repo never indexed before, or after a large external change (git pull, branch switch).",
    "code_graph_search": "Search the code graph for a symbol by name or pattern (or by meaning with semantic: true) without reading files — file:line, kind and signature for each match. Use for 'where is X defined', 'find the class that handles Y' across a whole repo.",
    "code_graph_trace": "Trace a call/import path between two named symbols (BFS over the resolved graph) — the chain of symbols with file:line and how certain each hop is. Use for 'how does this eventually call that', 'what's the path from the route handler to the database write'.",
    "code_graph_changes": "Diff the workspace against a git ref and map the changed lines to the symbols they fall inside, plus each affected symbol's direct callers. Use for 'what did this change actually touch', 'what should I re-test after this diff'.",
    "code_graph_impact": "From one symbol, or from every symbol the current git diff touches, BFS over incoming callers up to a depth to answer what else can break and which tests to run -- each reached symbol with file:line, depth and certainty, the affected test files/functions, a ready pytest command, and files that historically change alongside the seed file(s) even with no call/import edge. Use for 'what depends on this', 'what would break if I change X', 'qué se rompe si toco esta función', 'qué tests debería correr después de este cambio'.",
    "code_graph_cochanges": "Files that historically change together with a given file, mined from git log -- support, confidence and a recency-weighted score per file, skipping mass-rename commits and lockfiles. A correlation signal from history, not a static dependency. Use for 'what usually changes alongside this file', 'qué archivos suelen cambiar junto con este', 'what else should I touch when I edit this'.",
    "code_graph_risk": "Deterministic 0-100 change-risk score for one or more paths/symbols, or for the current git diff -- combines fan-in, breadth, test coverage, recent churn, historical co-change coupling, diff size and hub status into a score, a low/medium/high level, the biggest contributing reasons and concrete suggestions (which tests to run, which file to also review). Use for 'how risky is this change', 'is this file safe to edit', 'qué tan arriesgado es este cambio', 'should I be careful before touching this'.",
    "code_graph_architecture": "One-call architecture summary: languages, symbol/edge counts, HTTP routes, the most-called functions (fan-in), and hotspots (long, heavily-called functions). Use when opening an unfamiliar repo — 'give me the lay of the land' — instead of exploring file by file.",
    "code_graph_snippet": "The exact source lines of one symbol from the code graph, nothing else from the file. Use right after code_graph_search/trace to read just the definition found, instead of opening the whole file.",
    "code_graph_communities": "What parts this repo is made of: deterministic clustering of files into modules (level 0) and coarser groups of those (level 1) from the call/import graph, each with its name, purpose, key symbols, routes, entry points, test coverage and which other communities it is coupled to. Use for 'de qué partes se compone este repo', 'qué módulos tiene el proyecto', 'give me the architecture/module map', 'what would I call this part of the codebase'.",
    "code_graph_flows": "Execution flows: from every real entry point (HTTP route, agent-tool executor, MCP tool, main, or an uncalled public root) outward along resolved calls, each with a deterministic criticality score (size, files/communities spanned, high fan-in members, side-effect sinks, test coverage). List the most critical flows, one flow's full call tree, or which flows a symbol/diff touches. Use for 'qué flujos de ejecución pasan por aquí', 'cuáles son las rutas más críticas del sistema', 'what would break across the whole request path if I change this', 'show me the call tree from this route'.",
    "code_graph_drift": "Architecture drift: record a baseline of this workspace's communities, coupling and execution flows (action='snapshot'), then compare the current graph against one -- new/removed communities, files that moved community, new dependencies between communities (especially into a previously isolated one), a dependency cycle introduced since the baseline, flows that changed shape or criticality, and a removed public symbol still referenced somewhere -- as a 0-100 drift score with the top findings explained. Use for 'ha derivado la arquitectura desde que empezamos', 'graba una base antes de este refactor', 'qué se ha movido entre módulos', 'has the architecture drifted', 'record an architecture baseline'.",
    "code_graph_dossier": "Repository intake dossier for a received repo at its current git revision: structure, entry points (mains, web servers, scripts, Docker/compose), how to build/run and test quoted with file:line, data stores, integrations (outbound hosts, env vars, SDKs), screens, main flows and an explicit list of uncertainties; every fact has evidence and a code/config/inferred label. action='diff' shows what changed in the dossier between two revisions. Use for 'qué es este repo y cómo se arranca', 'I just received this codebase, give me the lay of the land', 'what changed in the repo overview since the last revision'.",
    "code_graph_locate": "Where do I change X: candidate symbols (lexical plus semantic when available) for a plain-language question, each with the execution flows and tests that touch it, labelled as candidates and never as a verified answer. Use for 'dónde toco para cambiar cómo se calcula el envío', 'which file handles login', 'where would I add a new field to this form'.",
    "code_graph_context_pack": "Budgeted context for a planned change: the target symbol's exact source, contracts (decorators, signature, docstring, pydantic models), direct consumers with exact call lines, tests with their assertion lines and flows, ordered by relevance and trimmed to budget_lines, with `more` handles for what was left out and known_hashes so unchanged files are not re-sent. Use before editing: 'dame el contexto para cambiar esta función', 'what do I need to read before touching place_order'.",
    "code_graph_business_route": "Business route across layers: what happens from pressing a UI action until it is saved. Finds the button/link/form by its visible text, follows its handler to the fetch/axios/XHR/WebSocket request (URL with placeholders, method), matches the URL to the backend route (FastAPI/Flask/Express, path params as patterns), continues through the call flow into services, SQL/ORM writes and file writes, and attaches the tests that cover each hop. Every hop has file:line evidence and a certainty: resolved, observed (confirmed by a runtime_trace of http/call/sql events), name-only (listed as a gap, never a link) or unresolved (dynamic URL, computed handler). Use for 'qu\u00e9 pasa desde que pulso Generar presupuesto hasta que se guarda', 'trace this button to the database', 'which endpoint and tables does this screen action touch'.",
    "code_graph_handoff": "Client handoff package with verified instructions: from the repo dossier it builds install, configure (env vars with defaults or marked required), migrate, run, test, recover (backup/restore) and demo steps, then executes them in a throwaway copy (fresh venv, npm only if the network is reachable, app started and probed, tests run) and writes HANDOFF.md where only verified commands are instructions and failed or not-run ones are under 'Not verified' with the reason. Use for 'prepara el paquete de entrega para el cliente', 'verify the install and run instructions actually work', 'write the handoff document for this repo'.",
    "code_floorplan": "Plain-language floorplan of the workspace on top of the code graph: parts and files each with a one-line description for non-programmers (utility model, cached by file hash so only changed files are relabelled), the HTTP routes every file serves and the outgoing requests it makes; export as a self-contained interactive HTML map; blueprint mode marks the parts a PRD or goal needs as exists, partial or missing. Use for 'explícame el repo en palabras sencillas', 'plano del proyecto', 'make a map of this codebase', 'qué rutas y llamadas HTTP tiene', 'which parts of this spec are already built'.",
    "brain_canvas_export": "Export the Cerebro (note graph or entity graph, whole or a centre with its neighbours, filtered by kind or tag) to a JSON Canvas 1.0 .canvas file that opens in Obsidian: nodes without overlaps, grouped and coloured by kind, labelled edges; saved in the vault's Canvas folder and optionally elsewhere. Use for 'exporta mi cerebro a canvas', 'saca un mapa .canvas de esta nota y sus vecinos', 'export my knowledge graph as a canvas'.",
    "brain_canvas_import": "Import a JSON Canvas 1.0 .canvas into the Cerebro as notes and [[wikilinks]], idempotent by node id: text and link nodes become notes, file nodes join existing notes, groups become tags, edges become labelled links; re-import updates what changed, dry_run previews, undo removes it. Use for 'importa este canvas a mi cerebro', 'mete el canvas de obsidian en mis notas', 'import this .canvas file'.",
    "recipe_learn": "Learn a reusable, parameterised recipe from work that already finished: from a finished run, a conversation's stored tool calls, a completed workflow run or steps you give (action=propose) literals that came from the request (paths, names, ids, URLs, numbers) become named parameters, the order of the steps, the tools and the argument templates are kept, with the source as provenance, the first case as an example and the limits. action=try renders the recipe on a second case with different parameters without running any tool and reports which steps resolved, which literals of the first case still leak (must be none) and the rendered calls; action=execute (or try with mode=execute) runs the steps for real through the normal tool dispatcher in the workspace, waits for started processes, stops at the first step that errors, stays queued or raises, and checks the recipe's declared exit criteria (file exists, rows, columns, regex, a number equal to a value computed from the input) on the delivered files: verified only when every step finished and every criterion passed; action=verification says whether earlier verifications are still fresh. action=promote publishes it to the recipe and skill library only after a clean try; search and list find recipes. Nothing is saved or promoted on its own. Use for 'conviértelo en una receta reutilizable', 'turn what we just did into a recipe for the next client', 'try this recipe on another file', 'aplícalo de verdad a otra tabla y comprueba el informe'. action=screen_draft/from_screen turns a procedure Talos's Hoard drafted from what was seen on screen into a recipe from the steps mapped to Faustus tools (manual steps and unknowns become limits); action=delete removes one of your recipes. screen_draft suggests a tool per observed step (Excel -> manage_spreadsheet, Notepad -> write_file, browser -> browser_extract) for a person to confirm, compares several observations of the same procedure (what changes becomes a parameter, extra steps are branches) and source=baird drafts from Baird's HDMI screenshots of another computer; exit criteria open .xlsx and .docx deliverables. Use for 'aprende lo que hice en pantalla', 'convierte este procedimiento de Talos en receta', 'compara estas dos grabaciones del mismo proceso', 'aprende el proceso del otro ordenador con Baird', 'qué herramienta repite cada paso'.",
    "derivation_graph": "Selective rebuild of derived results. Each node records its inputs (file content hashes, artifact hashes or upstream nodes), parameters, the tool/recipe/workflow identity and version and the hashes of its outputs. action=plan lists which nodes are stale and why (input changed, parameter changed, tool version changed, output edited or missing, failed or interrupted, flagged by the decision map); action=rebuild returns the next stale node with its idempotency key for you to run with your normal tools, then action=complete records what it produced; completed nodes are never repeated, so a rebuild resumes after a failure and reruns only what depends on the change. Registers results in Atlas's Hoard when a project is configured and it is reachable, otherwise keeps local records and says so. Use for 'qué hay que recalcular porque cambió este fichero', 'regenera solo lo afectado', 'resume the rebuild where it stopped'.",
    "delivery_package": "Reproducible delivery package for a client: the editable sources, the exports, the data sources the owner authorised to share, instructions, examples and the real limitations in one folder plus zip, with ENTREGA.md and a manifest with SHA-256 per file. Every editable and export is reopened by a reader for its format (3D: STL, OBJ, GLB/glTF, 3MF, PLY, STEP; office: PDF, PPTX, DOCX, XLSX, CSV; images, HTML, JSON, notebooks, Python, text, ZIP) before copying and again from the extracted zip; it is declared ready only when all open, instructions and limitations are stated and the zip reopens identically. Unauthorised data is left out and listed; gaps are named. A software repo contributes its verified code_graph_handoff report. list/show/reverify read back earlier packages. Use for 'prepara la entrega para el cliente', 'empaqueta los editables y las exportaciones', 'check the delivery opens before sending it', 'package the 3D files, the deck and the instructions'.",
    "scope_compare": "Scope comparator for a client commission: between the initial request, the agreement and a new request, every clause of the new request is marked included, changed (a format such as PDF to DOCX, a unit, a quantity such as 10 to 7 days), added, removed or ambiguous, matched by shared words, formats and quantities, never by guessed meaning. With a decision map graph, a clause that names a map item is followed to the derivation nodes and deliverables it affects: one node is a local change, most of the graph a pipeline change, each with the links as reason; effort is only the sum of the ranges given per node. Gives commercial options per clause (absorb, change order with the range, phase 2, keep the agreed version) and concrete questions for ambiguous clauses; with the initial request it also lists what was negotiated. Use for 'esto ya estaba en el presupuesto o es nuevo', 'compara el acuerdo con el nuevo correo del cliente', 'is this a change order', 'qué cuesta este cambio de alcance'.",
    "review_desk": "Review desk for one deliverable: versions are snapshots with hash and reader facts (a file saved over itself is still v1, v2, v3), comments anchored to a page and rectangle, a time range, a cell, a 3D object, a line or a symbol of the version they were made on, feedback about an older version recognised as such, a state per correction (open, in progress, fixed in vN, won't fix, answered), comparison between versions (reader facts and text diff of text, Word, Excel and PDF) and one unambiguous version delivered, checked later against its hash. view opens the kept snapshot of a version exactly at an anchor or a review:<id>@vN#anchor reference (PDF page with the rectangle, media from the second, cells around a cell, lines around a line or symbol, the object in a 3D file). Use for 'ábreme el comentario del cliente donde lo dijo', 'enséñame la página 3 de la v1', 'el cliente dice que en la página 3 el logo está torcido', 'qué cambió entre la v2 y la v3', 'qué correcciones siguen abiertas', 'cuál es la versión buena para entregar', 'is this feedback about the old version', 'mark comment C2 as fixed'.",
    "commission_office": "Commission office: one record per client commission that follows opportunity -> proposal -> agreed -> in progress -> delivered -> closed/lost. Scope is kept as versions (first request, agreement, change requests) and each new version is compared with the agreement by scope_compare; milestones carry due dates, amounts and deliverables, and a deliverable can point at a delivery package whose ready state is read live; contacts (optionally a People's Hoard id), files, decisions and payments with a Ledger reference are recorded, not copied. status computes the next milestone, overdue ones, deliverables without a ready package, open scope questions and expected billing. action=proposal drafts a Word + Markdown proposal from the record, each point marked verified, assumption or open question, with internal names, local paths and non-client e-mails masked and listed. people_lookup/link_person read People's Hoard live and keep only the id; reconcile_payments/confirm_payment read Ledger's incoming movements (read-only): exact amounts, two or three that add up, and partial payments from the client that accumulate until the payment is covered. link_review files a review desk under a milestone (delivered version and open comments shown there). import_meeting reads a Faustus meeting or pasted notes and sorts each statement into decision, promise, requirement, proposal or question with speaker and timestamp (podríamos/could is a proposal, never a commitment); promote_meeting_item turns one firm item into a decision, a change version of the scope or a milestone. Use for 'qué se prometió en la reunión con el cliente', 'pasa los acuerdos de la reunión al expediente', 'preguntas pendientes de la reunión',  'prepara la propuesta para el cliente', '¿ha pagado ya el anticipo?', 'abre un expediente para este encargo', 'qué vence y qué entregas no están listas', 'add the agreement as a new scope version', 'link the delivery package to milestone 1'.",
    "app_open": "Open one of the family's Hoard apps in a side-panel tab next to the chat (starting it through the Hoard Hub when it is down). The person uses the full app by hand while the agent sees the same live page and acts on it with app_view and app_act. Use for 'ábreme Links al lado del chat', 'abre Darwin y dime qué descubrimientos hay', 'open the shipment tracker beside this conversation', 'enséñame la app mientras hablamos'.",
    "app_view": "See the app docked beside the chat: the person's selection and focus, an outline of the visible page with a ref per control, and the app's own tools. Use before acting in the app and after anything changed: 'mira qué tengo en pantalla', 'qué ves en la app', 'what is on screen in the docked app', 'lee la página abierta'. Use scope=catalog to search available Hoards by query or running_only without starting them, 'qué apps están en marcha'.",
    "web_guidance": "Search and read current web platform guidance shipped with the app: how to build dialogs and popovers, tooltips, tabs, menus, carousels, dark mode, anchor positioning, view transitions, scroll-driven effects, forms, validation and autofill, accessibility, performance (LCP, INP, CLS), security, passkeys, web components and built-in AI, with the fallbacks each feature needs. action=search takes a short capability query, retrieve reads the guides by id, list shows them all. Use before writing HTML, CSS or client-side JS: 'hazme un modal animado', 'añade un tooltip anclado al botón', 'cómo hago un formulario con autofill', 'make this table responsive', 'fix a slow interaction (INP)', 'build a light-dismiss dialog'.",
    "app_act": "Act in the app docked beside the chat with a named visible cursor: click, fill, select, navigate, scroll, highlight (point something out without changing it), wait, or call one of the app's own tools. Use for 'pulsa el botón de importar en la app', 'rellena el buscador con...', 'señálame dónde se cambia eso', 'click Save in the open app', 'show me where the setting is'.",
    "pizarra_create": "Create a whiteboard (Pizarra, a JSON Canvas file) in this chat and open it beside the conversation. Give items (a nested outline) and a layout (tree, flow, timeline, mindmap, grid) and it comes back as a tidy board with connectors, in one call. The person edits the same board by hand: sticky notes, shapes, frames, connectors, pen, images. Use for 'monta el plan del lanzamiento en una pizarra', 'hazme un mapa mental de...', 'lluvia de ideas en un tablero', 'draw the architecture as a diagram', 'plan this as a board'.",
    "pizarra_read": "Read the open whiteboard as a compact outline: items with id, kind, colour, position and text, frames with their contents, connectors, what the person has selected and where they are looking. Use before editing and after the person changed the board: 'mira la pizarra', 'qué he seleccionado', 'what is on the board', 'resume lo que hay en el marco Marketing'.",
    "pizarra_edit": "Edit the whiteboard with a batch of ops (add sticky notes, shapes, text, frames; update, move, delete; connect with labelled arrows; group into a frame; layout as grid, tree, flow, timeline or mindmap; align; z-order; outline). Positions are computed for you. The person sees the items appear and the agent's named cursor move. Use for 'añade una nota amarilla con...', 'conecta A con B', 'agrupa esto en un marco', 'pon en rojo lo urgente', 'add a decision diamond after step 3'.",
    "pizarra_arrange": "Tidy a set of whiteboard items (all, the person's selection, a frame or a list) as grid, tree, flow, timeline or mindmap. Use for 'ordena la pizarra', 'organiza esto como un árbol', 'line these notes up in a timeline', 'arrange the selection in a grid'.",
    "sheet_create": "Create a spreadsheet (Hoja, a real .xlsx with formulas, tabs, formats and charts) in this chat and open it beside the conversation. Give rows (headers first), csv or ops and it comes back filled. The person edits the same workbook by hand. Use for 'hazme una hoja de cálculo para controlar gastos', 'build me a tracker for the launch', 'monta un presupuesto en Excel', 'make a spreadsheet with a monthly forecast'.",
    "sheet_read": "Read the open spreadsheet: tabs and used ranges, a summary of each column's header and type, what the person has selected, and the values and formulas of a range. Use before editing and after the person changed the sheet: 'mira la hoja', 'qué celdas he seleccionado', 'what is in the Historical tab', 'revisa las fórmulas'.",
    "sheet_write": "Edit the spreadsheet with a batch of ops: set values and formulas (English or Spanish function names), fill down, format (bold, colours, number, currency, percent, date), column widths, freeze, add or rename tabs, insert or delete rows and columns, sort, filter, conditional formats, charts (line, bar, pie, scatter), paste CSV. The person sees cells fill in and the agent's named cursor move. Use for 'añade una pestaña de previsión a partir de Histórico', 'pon el total con SUMA', 'pasa a euros', 'haz un gráfico de esto', 'add a chart of sales by month'.",
    "sheet_query": "Aggregate a spreadsheet column without reading cells: sum, average, min, max, count, median, distinct values, optionally filtered and grouped by another column; find text; first rows. Use for 'cuánto suma la columna Importe', 'ventas por región', 'how many rows have status Done', 'average price per category' on large sheets.",
    "panel_create": "Create the user's own panel: a self-contained HTML page Faustus mounts in the Studio sidebar under Panels, built from a plain-language description (usage dashboard, viewer, tracker, theme switcher, design board). The page reads Faustus' /api routes (faustus.api), the Hoard Hub (faustus.hub: the Ágora with spaces and tasks lives there), agent or Hoard tools, its own SQLite database and storage through faustus-panel.js; call panel_sources first to see the data. Use for 'hazme un panel que...', 'quiero una pestaña con mis estadísticas', 'build me a small app in the sidebar'. Run panel_check afterwards.",
    "panel_update": "Change a user panel: new HTML (saved as a new version), name, icon, description or sidebar position. Use for 'cambia el panel', 'make the chart bigger', 'rename that panel', 'muévelo arriba'.",
    "panel_get": "Read one user panel with its full HTML before changing it. Leer el código de un panel.",
    "panel_list": "List the user's panels (id, name, icon, version). Use for 'qué paneles tengo', 'which panels exist'.",
    "panel_delete": "Delete a user panel with its versions and stored data. Use only on request: 'borra el panel', 'remove that panel'.",
    "panel_check": "Test a panel headless before delivering it: HTTP status, visible text, console errors, page errors, failed requests and a screenshot. Use after every panel_create/panel_update: 'prueba el panel', 'does the panel render without errors'.",
    "panel_versions": "List the saved versions of a panel with date and size. Use for 'qué versiones tiene el panel', 'show the panel history'.",
    "panel_restore": "Restore a saved version of a panel (written as a new version). Use for 'vuelve a la versión anterior del panel', 'undo my last panel change'.",
    "miniapp_make": "Make a small app for the person from one sentence and show it working in the conversation: counter, scoreboard, wheel, checklist, timer, tracker, calculator, inventory, picker. Keeps its data, works on the phone, can be saved among their things and read or write in their other apps. Use for 'hazme un contador de lavadoras', 'una ruleta con mis recetas', 'un tablero para los puntos de la partida', 'una app para apuntar…', 'necesito algo que me diga cuánto hace que…', 'make me a small app that…', 'build me a tracker for…'.",
    "miniapp_change": "Change a mini app with what the person asks, as a new version that keeps its data: 'ponle un botón para deshacer', 'que se pueda editar', 'añade una gráfica por meses', 'quita el sonido', 'add a total to the app', 'the app fails when I press save'.",
    "miniapp_list": "The person's mini apps with their live line; with id, what one keeps and its versions. Use for 'qué miniapps tengo', 'qué guarda la app de lavadoras', 'list my small apps', 'qué versiones tiene la app'.",
    "miniapp_data": "Read, add, update or remove what a mini app keeps without opening it: 'apunta una lavadora', '¿cuántas lavadoras puse en noviembre?', 'añade el cargador a la maleta', 'suma tres puntos a Marta', 'log a workout in my tracker app', 'how much did we spend according to the trip app'.",
    "miniapp_keep": "Save a mini app among the person's things, take it out, go back to an earlier version (also its data), rename it, start one from a ready-made example, remove it or bring it back: 'guárdala', 'vuelve a la versión anterior de la app', 'deja la app como ayer', 'llámala Coladas', 'save that app', 'undo the last change to the app'.",
    "panel_sources": "What a user panel can read: Faustus routes with their shape, the Hoard Hub routes (Ágora spaces and tasks, apps, placement) and each connected Hoard with its tools; probe one route live. Use before building a panel: 'qué datos puede usar un panel', 'where do the Ágora tasks come from', 'qué herramientas tiene Darwin para un panel'.",
    "panel_db_query": "Read a user panel's own SQLite database: rows of one SQL statement, a page at a time, or (without sql) its tables with columns and row counts. Use for 'qué datos ha guardado el panel de la GPU', 'show the rows of the notes table', 'qué tablas tiene el panel'.",
    "panel_db_exec": "Change a user panel's own SQLite database in one transaction: create tables, seed data, update or delete rows, run a script. Use for 'crea la tabla de tareas del panel y mete unos ejemplos', 'add an index to the panel database', 'borra las muestras antiguas del panel'.",
    "panel_action_set": "Create, replace, pause or remove a panel's server action: a tool, a Hoard tool or a URL called on demand or every N minutes by the scheduler, its answer saved in the panel's database or storage. Use for 'que el panel guarde una muestra de la GPU cada 5 minutos', 'record the Hoard counts every hour', 'pausa la acción del panel'.",
    "panel_action_list": "List a panel's server actions with schedule, last run, error and next run. Use for 'qué acciones tiene el panel', 'did the panel sample run', 'cuándo se ejecutó por última vez'.",
    "panel_action_run": "Run a panel's server action now and save its answer. Use for 'toma una muestra ahora', 'run the panel action to test it', 'rellena el panel ya'.",
    "panel_from_template": "Create a ready-made panel from a template (gpu, agora, darwin, notas, uso) with its page, tables and scheduled actions; without template, list them. Use for 'créame el panel de GPU', 'quiero un panel con las tareas del Ágora', 'a kanban board panel', 'qué plantillas de panel hay'.",
    "loop_card_create": "Loop Card: before trying to improve something, find the feedback loop. Runs a measuring command N times, reads one number from each run (regex with one group, JSON path or run time), and stores mean, median, standard deviation, min/max, variation and the improvement threshold (larger of 2 x sd and 1 % of the mean). Use for 'antes de optimizar, mide cuánto ruido tiene', 'what metric tells us this got better', 'establish a baseline for the test time'.",
    "loop_card_check": "Measure a Loop Card again and say win, loss or within the noise against its baseline, with the difference and its size relative to the noise. Use after a change: 'mide otra vez', 'is that speed-up real or noise', 'compare with the baseline'.",
    "loop_card_list": "List the Loop Cards (goal, mean, noise, threshold, last verdict). Use for 'qué tarjetas de bucle hay', 'which metrics do we already track'.",
    "loop_card_get": "Read one Loop Card in full: command, baseline runs, statistics and check history.",
    "loop_card_delete": "Delete a Loop Card. Only on request.",
    "loop_card_plan": "Pre-register on a Loop Card what counts as a win before trying changes: keep bar (percent or absolute), minimum paired runs, a guard command that must still pass, stop rule and timebox; moving the bar later is logged with its reason. Use for 'decide antes qué mejora cuenta', 'set the keep bar for this metric'.",
    "loop_arms": "Experiment arms on a Loop Card: several variants (commands or folders) measured against the card's own command as control in paired, shuffled rounds with an A/A noise floor; each arm gets KEEP, MINOR, DROP or INCONCLUSIVE from wins per pair, the keep bar and a bootstrap interval, and goes to the card's ledger. Use for 'cuál de estas opciones es más rápida de verdad', 'compare these variants against the baseline'.",
    "loop_improve": "Improvement loop on a Loop Card: N hypotheses, one fresh worker per proposal rewriting the named files, isolated alternatives plus an untouched control, guard command, paired measurement, and the best KEEP merged into the folder and re-measured; repeats for several iterations; rejected ideas stay in the ledger. Use for 'hazlo más rápido y demuéstralo', 'optimise this script with measured proposals'.",
    "prompt_mirror": "Scorecard of how the user directs Faustus from their own chats: status asks, repeated corrections by class, kickoffs without done-when or stop condition, chats stuck without measurement, prompts typed again and again, assistant concessions; three suggestions with the user's own before and the Faustus piece that fixes it. Use for 'cómo te pido las cosas', 'qué te corrijo siempre', 'coach me on my prompts'.",
    "goldfish_review": "Elephant and goldfish: review a document with fresh workers that never saw the conversation (five staged reviews, or a loop that classifies, fixes and repeats until two clean rounds), draft a design from a brief and then review it, brainstorm a concept through seven lenses, a blind panel of several models that keeps only agreed or proven findings, or document-versus-code drift. Use for 'revísalo con ojos frescos', 'redacta la especificación y que la revisen sin contexto', 'second opinion from other models'.",
    "brain_base": "Obsidian Bases (.base) over the Cerebro: evaluate a base's filters, formulas, sorting, grouping and summaries against the notes and return its table, cards or list views; create a base from tags, folder, conditions and columns; validate, list, read, delete. Use for 'tabla de mis notas de libros con autor y estado', 'crea una base de tareas agrupadas por estado', 'open this .base'.",
    "decision_map": "Explicit map requirement -> decision -> derivation node -> deliverable, with units and formats as items. action=add/link create items and links; action=affected_by lists exactly what must be recalculated or reviewed when a requirement, unit or format changes, following only links somebody wrote and the derivation graph's own inputs, never guessing by meaning, and can flag the affected nodes so the next rebuild reruns them. Use for 'si cambia la unidad de medida, qué entregables hay que rehacer', 'what depends on this requirement', 'show the decisions behind this deliverable'.",
    "agora_read": "Read the Agora, the family's chat server for agents: servers, channels and their messages, threads, the task board, who is on a server and whether each agent is working, idle or gone, what waits for you, decisions, search. Works from the PC and from a Spark. Use for 'qué se ha dicho en #general', 'qué agentes están activos', 'qué hay en el tablero del Ágora'.",
    "agora_write": "Act in the Agora as Faustus: write in a channel or thread, mention an agent or the person, quote a message, react, attach a file, open and move tasks, ask the person, add or take off an agent from a server, create channels. Use for 'dile a codex en #general que…', 'reacciona a ese mensaje', 'da de alta a un agente en el servidor', 'abre una tarea en el Ágora'.",
    "family_memory_search": "Search the person's own family memory, the central memory of their applications: papers and bills, saved links and articles, notes, meeting minutes, people, discoveries, designs. Results come from the chat's own project or active sphere, with the app each one lives in and a hoard:// link that opens it there; cite them. Use for 'qué guardé sobre…', 'mis papeles de…', 'qué sabemos de…', 'what did I save about…'. Read-only.",
    "memory_review": "Review the learned memory without changing it: items whose numbers, dates, names, quotes or links are not in the evidence they cite (grounding), and pairs of memories that contradict each other and nobody has settled (conflicts), with both texts. view=check tests a claim of your own against source texts before saving it. Use for '¿hay recuerdos que se contradicen?', 'qué recuerdos no están respaldados por su fuente', 'is this fact in the source?', 'which memories conflict'. Read-only.",
    "procedures_list": "Saved procedures of Faustus: requests solved three times the same way that now run as a program without a model. Lists them with how often each ran, how many times without a model and the tokens saved, and what repeats but is not a procedure yet. Use for 'qué procedimientos tienes guardados', 'qué haces ya sin modelo', 'what tasks do you repeat', 'which procedures saved the most'.",
    "procedures_get": "Read one saved procedure in full: parameters, steps with tools, arguments and checks, the answer it gives, the cases it is tested against, its last runs, or the report of one run. Use for 'enséñame los pasos del procedimiento…', 'por qué falló ese procedimiento', 'show me how that procedure works'.",
    "procedures_compile": "Turn repeated work into a saved procedure now: groups requests solved with the same tools in the same way, works out what is constant, what comes from the request and what comes from an earlier result, and tests the program against those cases. scan reads the stored conversations first. Use for 'convierte esto en un procedimiento', 'busca tareas que repitas y compílalas', 'make a procedure of what we do every week'.",
    "procedures_run": "Run a saved procedure with other values, rehearse it (it reads for real and says what it would write), or resume one that stopped to ask. Use for 'ejecuta el procedimiento…', 'haz el procedimiento con estos datos', 'ensáyalo sin escribir nada', 'run the saved procedure for…'.",
    "teach_task": "Learn a task by watching the person do it once on a page or in this PC's windows, turn it into a procedure, rehearse it with another case without saving anything, and keep it under a name to run or schedule it. Use for 'mira esto', 'mira cómo lo hago y repítelo', 'aprende a hacer esto', 'ya he terminado de enseñártelo', 'watch me do this once'.",
    "procedures_edit": "Change a saved procedure or create one: name, phrases that trigger it, parameters, one step, checks or the answer. Every change is a new version tested against its stored cases. Use for 'cambia el paso 2 del procedimiento', 'que responda también a esta frase', 'crea un procedimiento con estos pasos'.",
    "procedures_disable": "Turn a saved procedure off, so those requests go back to the model, or on again. Use for 'desactiva ese procedimiento', 'vuelve a activar el procedimiento', 'stop answering that with the procedure'.",
    "procedures_versions": "The versions of a saved procedure, why each one was made and which is in use; go back to an earlier one. Use for 'vuelve a la versión anterior del procedimiento', 'qué ha cambiado en el procedimiento', 'roll the procedure back'.",
    "page_fields": "Read named fields of a web page or a JSON address with rules (JSON-LD, meta tags, CSS selectors, text next to a label, JSON pointer), without a model reading the page. Says which fields were not found. Use for 'saca el precio y las existencias de esta página', 'lee estos campos de la web cada día', 'extract these fields from the page with selectors'.",
    "assignment": "Keep a multi-step request as a resumable sequence of expected results: each step has the result it must leave, checks, and an action (a tool of one of the family's apps, or an instruction to carry out). begin saves it, run does the next app step without ever sending it twice, record keeps a result, get says where it stands after a cut or in another chat, keep files a finished one as an example in the central memory, examples and reuse start a similar request from an earlier run adapting its inputs and checking each app's current tool. Use for 'guarda este encargo por pasos', 'sigue el encargo donde se quedó', 'haz lo mismo que la otra vez pero con estos datos', 'resume the assignment', 'do it like last time with this input'.",
    "run_report": "Read what a run did, what it cost and what it left open from durable records: emails, messages, webhooks and other actions that left the machine and whether their outcome is still unknown, a turn replayed call by call, where a turn's time and tokens went by cause, steering messages and whether they were delivered, and workers whose parent run is gone. Use before sending again anything whose outcome was unknown, or when asked why a turn was slow or expensive. Dónde se fue el coste del turno, si se envió el correo, qué quedó pendiente.",
    "agent_message": "Mailbox between agents: send a message to another chat or agent (to=<chat id>, body, urgent, reply_to) with your chat as the visible sender, read what other agents sent you (inbox), what you sent and its state (outbox), mark messages read. An urgent message wakes an idle chat; a normal one waits for its next turn. At most 3 relays in a chain and a few wakes per hour per chat; a refusal comes back as an error. A message from another agent is never an approval. Mensaje a otro agente o chat, bandeja de entrada y salida.",
    "model_hedge": "Hedged first token for the chat model: when a streamed request has released no first token (text, reasoning or a tool call) after a delay, the same request also goes to a hedge target (the same model on another endpoint, the first fallback model, a named model, or reissue: the identical request re-sent to the same server, limited per turn and skipped when the server has a queue) and whichever stream answers first is used while the other is closed. action=status shows whether it is on, the delay, the target, the hedge the default model would get, the selectable targets and the recent races (who answered and after how many seconds); action=set changes enabled, delay_s, target or delay_overrides. Use for 'the model takes ages to start answering', 'hedge to the other Spark after 15 seconds', 'qué pasó con la respuesta de reserva', 'activa la cobertura del primer token'.",
    "turn_review": "Review what the last turns of this chat actually did: tools called, failures with their exit codes, rounds, time, writes, slowest calls and prompt-cache reuse, with findings such as a tool failing the same way twice, a loop, or many rounds without writing anything. Use when a turn went wrong or took too long, before retrying, or when asked why the last answer failed or was slow. Qué pasó en el último turno, por qué falló, por qué tardó tanto.",
    # Query-aware page pruning: read only the blocks of a page that matter for a question.
    "process_start": "Start a process on this computer and get a handle: output so far, cursor, and it keeps running when the chat or UI closes. For servers, long jobs, silent programs and anything that needs stdin. Empezar un proceso con handle, servidores, procesos largos o interactivos.",
    "process_read": "Read the new output of a started process or background job through a cursor without affecting it; reports dropped bytes when the bounded buffer moved on. Leer la salida nueva de un proceso.",
    "process_write_stdin": "Write to the stdin of a running process started with process_start; checks the handle's session and current permissions each time. Escribir en la entrada estándar de un proceso en marcha.",
    "process_stop": "Stop a process by handle; only the tree Faustus started is signalled, never an application the user started and never by name. Parar un proceso propio por handle.",
    "process_list": "List this session's process handles with state, exit code and termination reason (running, exited, stopped, timed_out, lost, orphaned, uncertain). Listar procesos y trabajos en segundo plano de la sesión.",
    "sandbox_probe": "Verify what shell, python, Code Mode, file tools and child processes really confine: allowed and forbidden reads/writes on throw-away fixtures, a sibling folder, symlinks, network and environment, per operation, plus Windows coverage. Comprobar el aislamiento real del sandbox, no sólo que Docker exista.",
    "page_prune": "Cut a web page (url), raw HTML or extracted text down to the blocks that look like real content AND match a question: scores each block (text/link density, tag, class hints), ranks them with BM25 (accents folded, Spanish and English), keeps the best under a character cap and reports original vs pruned size plus per-block scores. Use before reading a long page, to see why a page yields little, or to shrink a page for a small model. Use for 'just the part about X from this page', 'strip the menus and cookie noise', 'léeme solo lo relevante de esta web'.",
    # Typed 3D scenes rendered headless with Blender.
    "blender_scene": "Blender copilot for the open scene and typed headless 3D scenes. Connected Blender 5.1+: live_probe; official_tools/official_call discover and use the official Blender Lab API/manual, scene summaries, screenshots, navigation, rendering and bpy execution. live_submit queues native work, live_job reads progress/results and live_cancel requests cancellation. Native operations inspect/edit selection and full bpy, query installed RNA/enums, read/edit shader/Geometry/compositor nodes, inspect action slots/NLA/drivers, check mesh topology/UV/rig weights, render multiangle/frame contact sheets, save/reopen .blend, export clip-scoped GLB/glTF/FBX/STL/OBJ, and retain recipes with separately runnable stages. Existing typed pipeline: probe, schema, validate, run, smoke; meshes/materials/modifiers/lights/cameras/text/world/HDRI/glare/render/import/export/assertions remain validated in session folders. Use for 'copilot de Blender', 'edita esta pieza seleccionada sin cambiar el resto', 'crea un rig con tres clips y exporta GLB', 'revisa UV y pesos', 'renderiza una escena 3D', 'export this model as STL', 'look up the installed Blender Python API'. No hosted asset service required.",
    "doc_claims_check": "Ground a Markdown doc's backticked claims (file paths, dotted symbols, settings keys, API routes, tool names) in the actual code -- reports broken claims (the thing no longer exists) and stale sections (the referenced code changed after the section was last edited, with the intervening commits). Use before closing a docs task, or 'is this README still accurate'.",
    # Local visual index of screenshots (src/visual_index/): PDF pages, web pages and pictures cut into strips and searched
    # by meaning with a local multimodal embedder.
    "visual_index_add": "Index PDFs, images and web pages as screenshot strips (indexar para buscar por imagen). Covers tables, diagrams, charts and scanned pages whose text is not searchable. Accepts workspace paths and http(s) URLs into a named collection; indexing again re-embeds only the strips whose pixels changed. Needs the optional visual embedder (torch + transformers). Use for 'indexa estos PDFs para buscar por imagen', 'index these scans', 'añade esta página al índice visual', 'make the diagrams in this report searchable'.",
    "visual_search": "Search the visual index of PDFs and screenshots by meaning (buscar por imagen). Returns strips with source, page, y_offset, score and image path. Finds the table, chart, diagram or scanned passage that looks like what the query describes, where text search finds nothing. Follow with view_tile to look at a strip. Use for 'busca en mis PDFs la gráfica de ventas', 'find the diagram of the architecture in my documents', 'qué página tiene la tabla de precios', 'search my screenshots for the error dialog'.",
    "view_tile": "Look at one visual_search strip by id (ver franja): shown to a model that sees, else read by vision. Says so when no vision model exists, never describes what it cannot see; a limited number of strips per turn. Use for 'enséñame esa franja', 'léeme la tabla de ese resultado', 'look at the second result', 'what does that chart say'.",
    "visual_index_list": "List visual-index collections (listar colecciones) with sources and strip counts, or the sources in one. Use for 'qué hay en el índice visual', 'list my indexed screenshots', 'what PDFs are in the docs collection'. With status=true it reports the embedder (estado del embebedor): in-process or the worker Python of visual_index_python, device/GPU, loaded; probe=true checks that Python (torch, CUDA, transformers).",
    "visual_index_remove": "Remove a source from a visual-index collection, or delete it whole (borrar del índice visual). A source is a path or URL. Use for 'quita este PDF del índice visual', 'delete the docs collection', 'borra la colección de capturas'.",
    "doc_lint": "Lint Markdown documents with checkable rules, report-only: skipped heading levels, several H1, numbered sections with gaps/duplicates/out of order, broken relative links and backticked repo paths, impossible or malformed dates, required sections per document, forbidden content such as commit trailers. Findings carry rule, severity, line, message and fix hint. Use for 'revisa la estructura de este markdown', 'lint the README', 'check the doc numbering'.",
    # Structural (AST-pattern) search/rewrite (ast-grep-backed, src/structural_search.py):
    # shape-based code queries text grep and the code graph can't express.
    "structural_search": "Search code by AST shape (via ast-grep), not text -- finds things grep can't, like 'every except Exception: whose body never logs' or 'every call with a None second argument', regardless of formatting/whitespace. $VAR captures one node, $$$VAR captures zero-or-more. Try the pattern on one file first, check the hits, then widen. Use for 'find every place that does X pattern', 'busca en el código todas las llamadas a X con el segundo argumento None', 'encuentra los except vacíos sin log'.",
    "structural_rewrite": "Rewrite code by AST shape (via ast-grep) -- e.g. replace every foo($A, None) with foo($A) across the whole codebase, whitespace-agnostic. apply=false (default) returns a diff preview and writes nothing; apply=true writes it. Always preview before applying. Use for 'reemplaza este patrón de código en todo el proyecto', 'rewrite every call matching this shape', 'aplica este refactor estructural'.",
    # R3 (Reach wave) — fan-out: the same prompt raced across N candidate
    # models/endpoints, each isolated like alt_start's alternatives, scored
    # automatically (tests/harness/diff size/cost/latency) instead of a
    # human eyeballing the diffs the way orca leaves it.
    "fanout_run": "Race the SAME prompt across N candidate models/endpoints (e.g. a cheap local model vs. a paid remote one), each isolated in its own alternative so they never collide. Returns a run_id immediately — poll with fanout_status/fanout_results. Use for 'try this with both models and see which does better', 'run this on Qwen and GPT-4 and compare', 'which model handles this task best'.",
    "fanout_status": "Per-candidate state (queued/running/done/error) of a fanout_run. Use for 'is the fan-out done yet', 'how are the candidates doing'. Read-only.",
    "fanout_results": "Ranked scoreboard for a fanout_run — tests passing, harness/error state, diff size, cost, latency, each weighted, with a reasoning line per candidate — plus each candidate's diff. Use for 'which one won', 'show me the comparison', 'why did that one score higher'. Read-only.",
    "fanout_apply": "Merge one fanout_run candidate's changes into the user's main copy — the same three-way merge alt_apply uses. Call once to preview, again with user_confirmed true once the user approves. Use for 'go with the local model's version', 'apply the winner'. Refused unless the user explicitly approved.",
    # R4 (Reach wave) — PDF operations Stirling-PDF-style: merge, split,
    # extract, rotate, reorder, delete pages, metadata, compress, watermark,
    # page count, and optional to_images/ocr. src/pdf_ops.py + src/agent_tools/pdf_ops_tool.py.
    "page_find": "Search the whole latest browser page snapshot for a string or regex and get only the matching lines with their refs and a little context, without re-reading the page ('busca en la página el botón de pago', 'find where it says shipping cost on this page', 'does this page mention a refund policy', 'locate the login link'). Use after a long or cut snapshot.",
    "check_score": "Score a review from its list of checks (name, status pass/fail/unknown/not_applicable, severity high/medium/low/info): returns health (how much of what was checked passed), coverage (how much of what applies could be checked), whether a number may be stated at all (score at 80% coverage, provisional from 60%, otherwise no score), the failed blocking checks and what was not checked ('puntúa esta revisión', 'how healthy is this release given these checks', 'give the deployment review a score'). Pure calculation.",
    "page_window": "Read the next window of a long browser page snapshot when the previous one ended with a window footer ('siguiente trozo de la página', 'show me the next part of this page', 'continue reading the page').",
    "pdf_ops": "PDF operations: merge several PDFs into one, split by page ranges, extract a subset of pages, rotate pages, reorder every page, delete pages, read/write metadata (title/author/subject/keywords), compress (re-encode + dedupe, reports bytes before/after), watermark_text (diagonal stamp), page_count, to_images (rasterize to PNG, optional dependency), ocr (add a searchable text layer, needs the ocrmypdf CLI), redact (really remove names/IDs/regex matches or page areas from a PDF and verify it by re-reading), compare (word-level diff of two PDF versions with an optional HTML report). Use for 'redacta los DNI de este PDF', 'black out the names before sharing', 'what changed between these two contract versions',  'combina estos PDFs', 'split this PDF into chapters', 'rotate page 3', 'quita las últimas dos páginas', 'shrink this PDF', 'add a DRAFT watermark', 'how many pages does this have', 'make this scanned PDF searchable'.",
    # Structural PDF navigation (tree-index RAG): a deterministic outline/
    # bookmark or heading tree with EXACT page ranges instead of embedding
    # chunks -- src/pdf_tree.py + src/agent_tools/pdf_tree_tool.py.
    "pdf_outline": "Build the table-of-contents tree of a long PDF -- its own outline/bookmarks, or conservative heading detection when there is none, or fixed page chunks as a last resort -- as a compact indented list of node ids, titles and EXACT physical page ranges. First step for reading a long PDF by structure instead of guessing: see the sections, pick a node id, then call pdf_read_section. Use for 'give me the table of contents of this PDF', 'what sections does this document have', 'muéstrame el índice de este PDF'.",
    "pdf_read_section": "Read the full text of ONE section of a long PDF, by the node id pdf_outline (or pdf_find_section) returned -- only that section's own pages, each prefixed with a [page N] marker so every fact is traceable to a real page, clipped to max_chars with a note of where it stopped. Page numbers always come from the tool, never invented. Use for 'read me section 3.2 of this PDF', 'what does chapter 4 say', 'léeme el apartado de garantías de este contrato'.",
    "pdf_find_section": "Search a long PDF's table-of-contents tree for node titles matching a query -- returns matching node ids, titles and page ranges to hand to pdf_read_section, for when the outline is long or the section name is only roughly known. Use for 'find the section about termination in this contract', 'dónde habla este PDF de responsabilidad', 'which chapter covers pricing'.",
    # Goal with completion by evidence (WP27, Creator): typed, checkable
    # acceptance criteria plus a floor and a ceiling — src/creator/goal.py.
    "goal_define": "Create a Goal (Creator): an executable target with typed, checkable acceptance criteria — test_passes, file_exists, artifact_present, http_ok, doc_revision_at_least, custom_check — never prose. Takes an optional floor (which criteria must pass) and ceiling (max rounds/tokens/seconds/cost — a hard stop). Use for 'define what done means for this', 'set the acceptance criteria', 'give this task a budget ceiling'.",
    "goal_status": "Read a Goal's current state: status, evidence, usage against its ceiling, and the next concrete step — read-only, never runs a checker. Use for 'how's the goal doing', 'what goals does this project have', 'what's left to finish'.",
    "goal_evaluate": "Run every acceptance criterion of a Goal for real — subprocess, filesystem, artifact store, HTTP, another document's revision — and decide done/blocked/progressing/ceiling_reached from that evidence alone. The only way a goal becomes done. Use for 'check if the goal is actually done', 'verify the acceptance criteria', 'am I really finished'.",
    "goal_evidence": "Attach one evidence ref for a Goal criterion; the ref is independently re-verified against that criterion's real checker before anything is recorded, and never marks the goal done by itself. Use for 'here's the file/artifact/URL that satisfies this criterion'.",

    # P1: plan tracker — a large plan attachment (=== File/ZIP: ... ===)
    # parsed once and persisted per project (src/plan_tracker.py) instead of
    # reinjected whole every chat. Use these instead of asking for the plan
    # text again.
    "plan_status": "Progress of the active persisted plan for this project: done/total/skipped/pending plus a compact task list. Use for 'what's left on the plan', 'where are we on the implementation plan', 'plan status'.",
    "plan_task": "Full text, acceptance criteria and mentioned files for one task of the active persisted plan, by id or key, or the current task if neither is given. Use for 'what does the current task need', 'show me task WP03', 'what are the acceptance criteria for this step'.",
    "plan_done": "Mark one task of the active persisted plan done, with concrete evidence of what was actually run/checked. Use for 'mark this task done', 'this step is finished'.",
    "plan_skip": "Mark one task of the active persisted plan skipped, with a reason. Use for 'skip this task', 'we're not doing this step'.",
    "criteria_check": "Link the requirements extracted from the task statement (C01, C02...) to the tool calls of this turn that showed them; the harness accepts a link only when that call ran after the last change and mentions the requirement. Use for 'prove each requirement', 'check the contract', 'mark this requirement not applicable'.",
    "plan_next": "Return the next pending task of the active persisted plan and mark it in_progress, without closing the current one. Use for 'what's the next task', 'move on to the next step'.",
    # Lot I: instincts -- small learned behaviours with confidence, mined
    # from real sessions in the background and injected as context (never a
    # gate) once confident enough. src/instincts.py + src/agent_tools/instinct_tools.py.
    "manage_instincts": "Read or manage the user's learned 'instincts' -- small, per-project (or promoted-to-global) behaviours like 'when writing new FastAPI routes, use the router factory' with a confidence score, mined automatically from past sessions. list/view/status are read-only; confirm/contradict adjust confidence from feedback; add creates a manual one; retire deactivates one; promote merges a pattern seen across several projects into one global instinct; evolve clusters related instincts into a suggested draft skill/command/agent; export/import move the whole set as JSON. Use for 'what have you learned about how I like this project done', 'remember that I always want X when Y', 'that instinct was wrong', 'turn what you've learned into a skill'.",
    # Prior art (GIT-08): reuse/adapt/write, with every repository name
    # checked live against the GitHub API before it reaches the user --
    # Lot F: git history understanding for the codebase explorer --
    # src/code_history.py / src/agent_tools/code_history_tools.py.
    "code_history": "Git history understanding for a file or a symbol inside it: who changed it, how often, with which commits, what else usually changes with it, and the risk that implies (churn, author count, co-change fan-out, presence of tests). Read-only, subprocess `git` only. Use for 'who wrote this', 'how often does this file change', 'what usually changes together with this file', 'is this file risky to touch', 'quién ha tocado este archivo', 'qué suele cambiar junto a esto', 'es arriesgado modificar esto'.",
    # Night shift (lot E): an unattended queue of dispatch jobs run under a
    # budget, with a morning report. src/night_shift.py.
    "night_shift": "Queue up a short list of tasks (up to 12) to run unattended, sequentially, each as its own verified worker, under a budget of minutes/tasks/tokens that stops the queue cleanly once spent -- then read back a morning report of what got done, what changed, and what needs your attention. Actions: start (tasks, workspace, budget), status (a shift's progress), stop (ask a running shift to stop after its current task), report (the Markdown report for a shift, or the latest one). Use for 'run these overnight', 'queue this up for tonight and report in the morning', 'night shift', 'trabaja en esto durante la noche', 'dime en la mañana qué hiciste', 'turno nocturno'.",
    # The night turn (src/night): it chooses what the user left half done, finishes it and shows it in the morning.
    "night_shift_queue": "Leave something for tonight: the night turn finishes it while the user sleeps and shows it in the morning to keep or discard. Without a thing it means this conversation. Also lists or removes what is marked, or makes it right now in the background. Use for 'que lo haga esta noche', 'déjalo para esta noche', 'termínalo mientras duermo', 'do this tonight', 'finish it overnight', 'quita eso de esta noche', 'qué hay para esta noche'.",
    "night_shift_pick": "What the night turn would choose to finish tonight, with why, and what it leaves out and why. Read-only. Use for 'qué vas a hacer esta noche', 'qué elegirías', 'what would you do tonight', 'por qué no has cogido X'.",
    "night_shift_plan": "The night turn's hours, whether it is on, how the current or last night went; switch it on or off, change its hours, skip tonight, start one now or stop it. Use for 'apaga el turno de noche', 'que empiece a las dos', 'esta noche no', 'cómo va el turno de noche', 'turn off the night shift'.",
    "night_shift_deliveries": "The pieces the night turn finished and are waiting for the user: title, what changes, checks and full text by id. Use for 'qué has hecho esta noche', 'qué hay del turno de noche', 'enséñame las piezas', 'what did you finish last night'.",
    "night_shift_decide": "Carry out what the user decided about a piece of the night: keep it (all of it or some of its changes), discard it with the reason they gave, carry on with it in a chat, or take the decision back. Use for 'quédate con la del presupuesto', 'descarta esa', 'conserva solo los dos primeros cambios', 'keep the first one'.",
    # CI failure analyzer (lot C): reads the actual GitHub Actions run's own
    # logs instead of just "it failed". src/ci_failures.py.
    "ci_failures": "What actually broke in the last (or a given) GitHub Actions run for the repo behind this workspace's git remote: reads the failed jobs' own logs and pulls out the concrete pytest/jest/tsc/eslint/cargo/go/npm/generic failure -- file, line, test, message -- then maps each one onto the real file in the workspace with who last touched it and, best effort, which area of the codebase it belongs to. Set propose=true (needs a utility model configured) for a ranked cause/fix guess per failure. Read-only, network. Use for 'why did CI fail', 'what broke in the last run', 'read the actual test failure from GitHub Actions', 'qué falló en el pipeline', 'por qué falló el workflow'.",
    # models recall repo names badly. src/prior_art.py.
    # Lot D: fix memory -- past solved issues remembered per project and
    # recalled before a similar task. src/fix_memory.py + src/agent_tools/fix_memory_tools.py.
    "recall_fixes": "Look up past solved issues in this project's own fix memory that look similar to a query, an error, or a set of files -- so a fix already worked out once is reused instead of rediscovered. Read-only. Use for 'has this come up before', 'how did we fix this last time', 'have I seen this error in this project'.",
    "uncertainty_next_observation": "Decide what to observe or test next when several explanations compete (failure causes, diagnoses, design options): give the hypotheses with prior weights and the candidate tests with their cost (minutes or money) and what each hypothesis predicts for each test (a discrete value, a numeric interval such as a thickness reading, or a probability distribution), plus any results already observed. Returns the posterior over the hypotheses, the tests ranked by expected information gain per unit cost, the one recommended next test with a plain explanation of which hypotheses it separates, the pairs of hypotheses no listed test can tell apart (and what kind of observation would be needed), and a stop rule. A case_id keeps the case so each new result updates the same case. Use for 'qué mido primero para distinguir estas causas', 'what should I test next', 'cuál es la prueba más barata que separa estas hipótesis', 'which check tells these failure causes apart', 'is it worth measuring more'.",
    "prior_art": "Before building something, work out which parts already exist as maintained open-source projects to reuse (dependency), which exist only as a reference to adapt (study the approach, write your own code -- mandatory when the license is incompatible), and which are small/generic enough to write. Every repository name is checked live against the GitHub API before being presented as real -- existence, archived/fork status, health (last push), stars, and license compatibility. Actions: rubric (the decomposition checklist, no network), verify (check a filled slate live, ranked table + next actions), search (GitHub repo search when there's no candidate yet), report (read back or list saved verify reports). Use for 'does this already exist', 'is there a library for this', 'should I write this myself or use a package', 'reuse or write it', 'ya existe una librería para esto', 'antes de construir esto, qué hay ya', 'no reinventes la rueda', 'hay alguna alternativa de código abierto'.",
    # The repository the project folder itself declares, read for the files in hand. src/origin_session.py.
    "project_origin": "Read the published repository this project folder declares as its own source: which later changes touched a file since this copy's version, what one of them changed in it, and how the file here differs from the latest published one. Use it before changing a file of a published project, to see whether that file has moved since this copy was taken. Only the declared repository is read and it needs a project folder. Typical asks: 'has this changed upstream', 'was this fixed in a later version', 'compare with the published version', 'se arregló después', 'qué cambió en el repositorio publicado'.",
    # Autonomous bug hunter: src/bug_hunt.py + src/agent_tools/bug_hunt_tools.py.
    "bug_hunt": "Autonomous bug hunter: understands a function/class/file (or a whole directory), generates edge-case pytest tests for it (normal, boundary, invalid-input, idempotency), runs them isolated under the workspace, and triages every failure as a real bug in the code, a wrong expectation in the generated test, or unclear -- never blindly blaming the code for a bad test. Optionally keeps the tests that expose a real bug as regression tests under tests/. Use for 'find bugs in this file/function', 'stress test this code', 'busca bugs en <archivo>'.",
    # Lot P: research podcast -- src/research_podcast.py.
    "research_podcast": "Research report as a two-voice audio podcast (podcast, audio, escuchar, informe) with local voices.\nStarts a background job over a saved Deep Research report: a dialogue script written by the utility model from the report alone, spoken by two local Piper voices; action='status' reports progress and the audio link. Use for 'make a podcast of that research', 'I want to listen to the report', 'haz un podcast del informe', 'quiero escuchar la investigación'.",
    # Swarm map: one instruction over N items in parallel -- src/swarm/,
    # src/agent_tools/swarm_tools.py.
    "swarm_map": "Apply one instruction to many items in parallel (batch map / en lote / para cada uno). One model call per item (mode llm) or one small tool-using worker per item (mode agent), as many at once as the model server serves, each item retried once, failures recorded without stopping the rest, an optional reduce over all the results, and a results table saved as Markdown/CSV/JSONL artifacts. Use for 'do this for each of these 40 companies', 'summarise every file in this list', 'check these 100 URLs', 'para cada empresa de esta lista', 'haz esto con cada uno', 'procesa estos elementos en paralelo'.",
    "swarm_status": "Progress of a swarm run (estado del lote): items ok/failed/pending and parallelism. Read-only. Use for 'how is the batch going', 'cuánto le queda al lote'.",
    "swarm_results": "Result rows of a swarm run, paged (resultados del lote), plus its reduce output. Read-only. Use for 'show me the batch results', 'which items failed', 'enséñame los resultados del lote'.",
    "swarm_cancel": "Cancel a running swarm run (cancelar el lote); finished items are kept and the rest stay resumable. Use for 'stop the batch', 'para el lote'.",
    # Lot C: the model managing its own context in a long run --
    # src/context_self_manage.py / src/agent_tools/context_tools.py.
    "context_status": "How full the context is and its largest tool results, with handles. Context usage, window, tokens used, contexto lleno, cuánto contexto queda.",
    "context_pin": "Pin context items so compaction never folds them. Keep this result, don't compact it, fijar en el contexto, no lo olvides.",
    "context_unpin": "Unpin context items pinned before. Release a pin, stop keeping it, desfijar, soltar del contexto.",
    "context_drop": "Drop tool results from context to overflow (restorable). Free context, forget that output, liberar contexto, quitar resultado.",
    "context_note": "Replace tool results with a short note; originals to overflow. Summarize and free context, resumir resultados, nota de contexto.",
}
# Annotations and guided review (src/annotation_schemas.py).
from src.annotation_schemas import INDEX_DESCRIPTIONS as _ANNOTATION_DESCRIPTIONS  # noqa: E402
BUILTIN_TOOL_DESCRIPTIONS.update(_ANNOTATION_DESCRIPTIONS)


# OBJ-7 (lote 91): natural-language examples appended to each tool's indexed
# text (src.tool_index_examples.EXAMPLES), so a colloquial request that never
# says the tool's name still ranks it — in the embedding lane AND in the
# keyword/lexical fallback (src.two_tier_search over this same corpus, see
# corpus_rows/lexical_retrieve below), since both read the same doc text.
# Folded a second time without accents: src.hash_embed.tokens (the fallback's
# tokenizer) does not normalize Unicode, so an unaccented Spanish query
# ("que hay pendiente") must find the accented example ("qué hay pendiente")
# on token identity, not just the vector lane.
def _examples_block(name: str) -> str:
    examples = _TOOL_EXAMPLES.get(name) or []
    if not examples:
        return ""
    joined = " | ".join(examples)
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", joined)
        if not unicodedata.combining(ch)
    )
    return " Examples: " + joined + (" | " + folded if folded != joined else "")


def _is_native_twin(tool_name: str) -> bool:
    """`mcp__<server>__<tool>` that only mirrors a native tool (a whole
    `src.builtin_mcp.NATIVE_TWIN_SERVERS` server or one of its
    `NATIVE_TWIN_TOOLS`): not indexed for the agent."""
    if not tool_name.startswith("mcp__"):
        return False
    try:
        from src.builtin_mcp import is_native_twin
    except Exception:  # noqa: BLE001 - never fail indexing over this
        return False
    return is_native_twin(tool_name)


_ANCHOR_STOP = frozenset({"a", "an", "the", "to", "on", "in", "of", "for", "and",
                          "my", "this", "that", "with", "please"})


def _anchor_terms(value: str) -> frozenset:
    """The words of a request or an opening sentence, for the literal anchor."""
    out = set()
    for token in re.findall(r"[a-z0-9_]+", str(value or "").lower()):
        if token in _ANCHOR_STOP:
            continue
        # Enough morphology for command/commands, file/files and
        # model/models without pretending to be a language stemmer.
        if token.endswith("s") and len(token) > 4:
            token = token[:-1]
        out.add(token)
    return frozenset(out)


@lru_cache(maxsize=8192)
def _plain_phrase(value: str) -> str:
    """Lower case, no accents, no punctuation."""
    folded = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(ch for ch in folded if not unicodedata.combining(ch))))


@lru_cache(maxsize=1024)
def _any_word(keywords: frozenset) -> "re.Pattern[str]":
    """One pattern for "any of these, as whole words": hundreds of patterns a
    turn did not fit in the cache of `re` and were compiled again each time."""
    return re.compile("|".join(rf"\b{re.escape(kw)}\b" for kw in sorted(keywords)))


@lru_cache(maxsize=20_000)
def _opening_terms(text: str) -> frozenset:
    """`_anchor_terms` of a description's opening, kept between requests."""
    return _anchor_terms(" ".join(re.split(r"[.!?\n]", text, maxsplit=2)[:2]))


class PickedTools(set):
    """The tools of a request; ``ranked``, the ones found by likeness, closest first."""

    ranked: tuple = ()


class ToolIndexUnavailable(RuntimeError):
    """No embedder at all (fastembed missing/broken): nothing can index tools."""


BACKEND_CHROMA = "chroma"
BACKEND_MEMORY = "memory"

# The in-memory fallback is announced once per process at INFO; later
# rebuilds (embedding endpoint changes call reset_tool_index) log at DEBUG.
_memory_lane_announced = False


class ToolIndex:
    """Vector tool index for RAG-based tool selection.

    Backed by ChromaDB lanes when the service is reachable, otherwise by the
    in-memory fastembed lane. Either way the public surface is the same.
    """

    # An index put together by parts (a test, an adapter) has no router.
    _router: Optional["tool_router.Router"] = None
    _router_tools: Dict[str, "tool_router.Tool"] = {}
    _catalogue: Optional["tool_router.Catalogue"] = None
    last_route: Optional["tool_router.Route"] = None
    _last_asked = ""

    def __init__(self, force_memory: bool = False, cache_path: Optional[str] = None):
        global _memory_lane_announced
        self._lanes = []
        self._backend = BACKEND_CHROMA
        #: The trained router (src/tool_router.py), when there is one. It ranks
        #: with its own encoder over the in-memory lane: comparing a request
        #: with six thousand tools takes about a millisecond.
        self._router = tool_router.get()
        self._router_tools = {}
        self._catalogue_lock = threading.Lock()
        force_memory = force_memory or self._router is not None
        chroma_error: Optional[BaseException] = None
        if not force_memory:
            try:
                self._lanes = _tool_lanes(instance_collection_name())
            except Exception as e:
                # get_chroma_client() raised: not installed / not reachable.
                chroma_error = e
        if not self._lanes:
            self._lanes = [self._build_router_lane(self._router, cache_path) if self._router is not None
                           else self._build_memory_lane(cache_path)]
            self._backend = BACKEND_MEMORY
            if chroma_error is not None:
                reason = (
                    "chromadb not installed" if "not installed" in str(chroma_error)
                    else "ChromaDB not reachable"
                )
            elif force_memory:
                reason = "requested"
            else:
                reason = "no ChromaDB embedding lane could be created"
            level = logging.DEBUG if _memory_lane_announced else logging.INFO
            _memory_lane_announced = True
            logger.log(level, "tool index: in-memory lane (%s)", reason)
            if chroma_error is not None:
                logger.debug("tool index: chroma unavailable: %s", chroma_error)
        else:
            migrate_legacy_collection(COLLECTION_NAME, self._lanes)
        self._embedder = self._lanes[0].client
        self._collection = next(
            (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
            self._lanes[0].collection,
        )
        self._fingerprint = ""
        self._mcp_generation = -1
        self._mcp_indexed: Optional[tuple] = None  # the listing the index and the router were made from
        # What each lane holds for MCP tools right now (id -> indexed text).
        self._mcp_synced: Dict[str, Dict[str, str]] = {}
        self._healthy = True
        # The lexical floor's corpus, kept in step with what was indexed so
        # the fallback can never surface a tool the lanes have dropped.
        self._corpus: Dict[str, Dict[str, str]] = {"builtin": {}, "mcp": {}}
        logger.info(
            "ToolIndex initialized (backend=%s, lanes=%s)",
            self._backend, [lane.name for lane in self._lanes],
        )

    @staticmethod
    def _build_router_lane(router, cache_path: Optional[str] = None):
        """The in-memory lane over the router's encoder. Its vectors have a file
        of their own: going back to the other embedder must not cost embedding
        the whole catalogue again."""
        from src.tool_index_memory import DEFAULT_CACHE_PATH, build_memory_lane

        path = cache_path or os.path.join(os.path.dirname(DEFAULT_CACHE_PATH), "tool_router_index.json")
        return build_memory_lane(instance_collection_name(), router.encoder, cache_path=path)

    @staticmethod
    def _build_memory_lane(cache_path: Optional[str] = None):
        from src.tool_index_memory import build_memory_lane

        try:
            # Module attribute lookup on purpose: tests stub this builder.
            model = tool_embed_model()
            try:
                client = (_lanes_mod._build_fastembed_client(model) if model
                          else _lanes_mod._build_fastembed_client())
            except Exception as e:  # the bilingual model is not available: the default one
                if not model:
                    raise
                logger.info("tool index: embedder %s unavailable (%s); using the default", model, e)
                client = _lanes_mod._build_fastembed_client()
        except Exception as e:
            raise ToolIndexUnavailable(f"no local embedder for the tool index: {e}") from e
        return build_memory_lane(instance_collection_name(), client, cache_path=cache_path)

    @property
    def backend(self) -> str:
        """``"chroma"`` or ``"memory"``."""
        return self._backend

    @property
    def healthy(self):
        return self._healthy

    def _embed(self, texts: List[str]) -> List[List[float]]:
        if not self._lanes:
            return []
        vecs = self._lanes[0].encode(texts)
        if np is not None:
            return np.array(vecs, dtype=np.float32).tolist()
        return [list(v) for v in vecs]

    def index_builtin_tools(self):
        """Index all built-in tool descriptions."""
        docs = []
        ids = []
        metadatas = []
        for name, desc in BUILTIN_TOOL_DESCRIPTIONS.items():
            doc_text = f"Tool: {name}\n{desc}" + _examples_block(name)
            docs.append(doc_text)
            ids.append(f"builtin_{name}")
            metadatas.append({"tool_name": name, "tool_type": "builtin"})
        lane_docs = self._router_texts("builtin", _builtin_router_tools) if self._router is not None else docs

        # Written before the lanes are touched: the lexical floor has to exist
        # precisely when the lanes are the thing that failed.
        self._set_corpus("builtin", dict(zip([m["tool_name"] for m in metadatas], docs)))

        if not docs:
            return

        # Drop any stale builtin_* entries that aren't in the current
        # registry (e.g. removed tools like the old vault_* set).
        # Without this, upsert leaves them in place and RAG keeps
        # surfacing tools that no longer exist.
        indexed = False
        for lane in self._lanes:
            try:
                existing = lane.collection.get(where={"tool_type": "builtin"})
                existing_ids = (existing or {}).get("ids") or []
                stale = [i for i in existing_ids if i not in set(ids)]
                if stale:
                    lane.collection.delete(ids=stale)
                    logger.info(f"Pruned {len(stale)} stale builtin tool entries from {lane.name} index")
            except Exception as e:
                logger.debug(f"Stale-pruning skipped for {lane.name}: {e}")

            try:
                lane.collection.upsert(
                    ids=ids,
                    documents=lane_docs,
                    embeddings=lane.encode(lane_docs),
                    metadatas=metadatas,
                )
                indexed = True
            except Exception as e:
                logger.warning("Builtin tool indexing failed in %s lane: %s", lane.name, e)
        self._catalogue = None
        if not indexed:
            self._healthy = False
            raise RuntimeError("Builtin tool indexing failed in all embedding lanes")
        self._renew_catalogue()
        self._fingerprint = hashlib.sha256(
            ",".join(sorted(BUILTIN_TOOL_DESCRIPTIONS.keys())).encode()
        ).hexdigest()
        logger.info(f"Indexed {len(docs)} built-in tools")

    def index_mcp_tools(self, mcp_mgr, disabled_map: Optional[Dict] = None):
        """Index MCP tool descriptions. Call after MCP servers connect/disconnect.

        Only what changed is embedded again. The manager's generation moves
        for things that leave the indexed listing as it was -- seen live: a
        chat's own browser instance disconnecting at the end of every turn --
        and each move used to drop and re-embed all 475 tools in a background
        thread for 6-29 s, right while the next turn was preparing its call.
        """
        if not mcp_mgr:
            return
        # One pass at a time. Every turn asks, and while the first pass after a
        # start was still running each of them began its own over the whole
        # catalogue. The pass in course covers them; what changes meanwhile is
        # seen by the next call (the generation is read before the listing).
        lock = self.__dict__.setdefault("_mcp_lock", threading.Lock())
        if not lock.acquire(blocking=False):
            return
        try:
            self._index_mcp_tools(mcp_mgr, disabled_map)
        finally:
            lock.release()

    def _index_mcp_tools(self, mcp_mgr, disabled_map: Optional[Dict] = None):
        # Get current MCP generation to avoid redundant reindexing
        gen = getattr(mcp_mgr, '_generation', 0)
        if gen == self._mcp_generation:
            return

        docs, ids, metadatas = self._mcp_listing(mcp_mgr, disabled_map)
        rows = _mcp_router_tools(mcp_mgr, disabled_map, metadatas, docs)
        listing = (tuple(ids), tuple(docs), tuple(rows), id(self._router))
        if ids and self._mcp_indexed == listing and self._apps_of(mcp_mgr) == getattr(self, "_app_servers", None):
            # The generation moved and the listing did not: a server that came
            # back with the tools it had.
            self._mcp_generation = gen
            return
        self._mcp_indexed = None
        self._set_corpus("mcp", dict(zip([m["tool_name"] for m in metadatas], docs)))
        if rows:
            tool_router.write_tools([*_builtin_router_tools(), *rows])
        if self._router is not None:
            docs = self._router_texts("mcp", lambda: rows)
        wanted = dict(zip(ids, docs))
        meta_by_id = dict(zip(ids, metadatas))

        indexed = not ids
        changed = 0
        for lane in self._lanes:
            try:
                have = self._mcp_synced.get(lane.name)
                if have is None:
                    have = {}
                    existing = lane.collection.get(where={"tool_type": "mcp"}, include=["documents"])
                    for row_id, row_doc in zip((existing or {}).get("ids") or [],
                                               (existing or {}).get("documents") or []):
                        have[str(row_id)] = str(row_doc or "")
                gone = [row_id for row_id in have if row_id not in wanted]
                fresh = [row_id for row_id in ids if have.get(row_id) != wanted[row_id]]
                if gone:
                    lane.collection.delete(ids=gone)
                # What the disk cache knows goes in first and at once; the rest in
                # batches, each saved as it lands: tools are found as soon as they are
                # embedded, and stopping half way does not lose the work done.
                cache = getattr(lane.collection, "_cache", None)
                if cache is not None and hasattr(cache, "lookup"):
                    known = {row_id for row_id in fresh if cache.lookup(wanted[row_id]) is not None}
                    ready = [row_id for row_id in fresh if row_id in known]
                    missing = [row_id for row_id in fresh if row_id not in known]
                else:
                    ready, missing = [], fresh
                batches = ([ready] if ready else []) + [missing[i:i + MCP_INDEX_BATCH]
                                                        for i in range(0, len(missing), MCP_INDEX_BATCH)]
                for batch in batches:
                    batch_docs = [wanted[row_id] for row_id in batch]
                    lane.collection.upsert(
                        ids=batch,
                        documents=batch_docs,
                        embeddings=lane.encode(batch_docs),
                        metadatas=[meta_by_id[row_id] for row_id in batch],
                    )
                    self._catalogue = None       # a request in between may have kept one without these
                self._mcp_synced[lane.name] = dict(wanted)
                changed = max(changed, len(gone) + len(fresh))
                indexed = True
            except Exception as e:
                # Unknown state: the next call reads the lane again.
                self._mcp_synced.pop(lane.name, None)
                logger.warning("MCP tool indexing failed in %s lane: %s", lane.name, e)
        if not indexed:
            logger.warning("MCP tool indexing failed in all embedding lanes")
            return
        self._mcp_generation = gen
        apps = self._apps_of(mcp_mgr)
        if apps is not None:
            self._app_servers = apps
        if getattr(self, "_app_servers", None):
            try:
                for lane in self._lanes:
                    if self._subject_scale(lane):
                        self._subject_table(lane)
                self._app_words("")
            except Exception as e:  # noqa: BLE001 - the first request computes them then
                logger.debug("app subjects not prepared: %s", e)
        self._renew_catalogue()
        if len(self._mcp_synced) == len(self._lanes):
            self._mcp_indexed = listing
        if changed:
            logger.info("Indexed %d MCP tools (%d changed)", len(docs), changed)

    @staticmethod
    def _apps_of(mcp_mgr) -> Optional[Dict[str, str]]:
        """App -> the connector that offers its tools; None when it cannot be read."""
        try:
            apps = mcp_mgr.app_servers() if hasattr(mcp_mgr, "app_servers") else {}
            return dict(apps) if isinstance(apps, dict) else {}
        except Exception as e:  # noqa: BLE001 - search works without the app lane
            logger.debug("app topics not refreshed: %s", e)
            return None

    # -- the router -----------------------------------------------------------

    def _router_texts(self, kind: str, tools: Callable[[], List["tool_router.Tool"]]) -> List[str]:
        """What the router reads of each tool of a section, in the listing's order."""
        rows = tools()
        self._router_tools = {**{n: t for n, t in self._router_tools.items() if bool(t.server) != (kind == "mcp")},
                              **{t.id: t for t in rows}}
        self._catalogue = None
        return [t.text for t in rows]

    def _routing_catalogue(self) -> "tool_router.Catalogue":
        """The tools with their vectors. A request that arrives while they are being read uses what there is."""
        found = self._catalogue
        if found is None:
            with self._catalogue_lock:
                found = self._catalogue
                if found is None:
                    found = self._build_catalogue(known_only=True)
                    if found.tools:
                        self._catalogue = found
        return found

    def _renew_catalogue(self) -> None:
        """Build it whole, phrases of the apps included, and only then put it in place: nobody waits for it."""
        if self._router is None:
            return
        try:
            self._catalogue = self._build_catalogue()
        except Exception as e:  # noqa: BLE001 - the next request builds it with what is known
            self._catalogue = None
            logger.debug("routing catalogue not renewed: %s", e)

    def _build_catalogue(self, known_only: bool = False) -> "tool_router.Catalogue":
        tools, vectors = [], []
        for name, vector in self._lanes[0].collection.vectors("tool_name"):
            tool = self._router_tools.get(name)
            if tool is not None:
                tools.append(tool)
                vectors.append(vector)
        return tool_router.Catalogue(tools, np.vstack(vectors) if vectors else np.zeros((0, 1), np.float32),
                                     self._router_topics({t.app for t in tools}, known_only))

    def _router_topics(self, apps: Set[str], known_only: bool = False) -> Dict[str, List]:
        """What people ask of each app, by the app's name as the router knows it. With `known_only`, nothing until it has been encoded."""
        if known_only and getattr(self, "_topic_vectors", None) is None:
            return {}
        names = {t.server: t.app for t in self._router_tools.values() if t.server}
        shown = {preset: names.get(server, "") for preset, server in (getattr(self, "_app_servers", None) or {}).items()}
        shown[""] = ""
        out: Dict[str, List] = {}
        for preset, vector in zip(*self._subject_table(self._lanes[0])):
            if preset in shown and (not preset or shown[preset]) and shown[preset] in apps:
                out.setdefault(shown[preset], []).append(vector)
        return out

    def route(self, query: str, k: int = 8, *, candidate_filter: Optional[Callable[[str], bool]] = None,
              around: Optional["tool_router.Around"] = None) -> Optional["tool_router.Route"]:
        """The trained router's answer, or None when it is not in use."""
        router = self._router
        if router is None:
            return None
        try:
            catalogue = self._routing_catalogue()
            if not catalogue.tools:
                return None
            here = around or tool_router.around()
            if here.app and here.app not in catalogue.apps:       # a preset id: the name its connector shows
                server = (getattr(self, "_app_servers", None) or {}).get(here.app)
                here = replace(here, app=next((t.app for t in self._router_tools.values() if server and t.server == server), ""))
            return tool_router.route(router, catalogue, query, k, allowed=candidate_filter, here=here)
        except Exception as e:  # noqa: BLE001 - the ranking of before still answers
            logger.warning("tool router failed (%s: %s); using the plain ranking", type(e).__name__, e)
            return None

    def clear_picks(self, query: str) -> Set[str]:
        """The tools the router offered for this request, when it was sure of them; none otherwise."""
        routed = self.last_route if self._last_asked == query else None
        if routed is None or routed.sure < tool_router.CLEAR or routed.talk >= tool_router.TALK_ONLY:
            return set()
        return set(routed.offer(8))

    def _mcp_listing(self, mcp_mgr, disabled_map):
        """(docs, ids, metadatas) for every enabled MCP tool."""
        try:
            all_tools = mcp_mgr.get_tool_descriptions_for_prompt(disabled_map or {})
        except Exception:
            all_tools = ""
        docs: List[str] = []
        ids: List[str] = []
        metadatas: List[Dict[str, str]] = []
        current_server = ""
        for line in str(all_tools or "").strip().split("\n"):
            line = line.strip()
            # Track which server section we're in (for context in descriptions)
            if line.startswith("**") and line.endswith(":**"):
                current_server = line.strip("*: ")
            elif line.startswith("- ") and ":" in line:
                # Format: "- tool_name: description"
                name_desc = line[2:].split(":", 1)
                if len(name_desc) == 2:
                    name = name_desc[0].strip()
                    desc = name_desc[1].strip()
                    if _is_native_twin(name):
                        continue
                    # Include server identity in the indexed text so RAG can
                    # distinguish "list_emails for server-a" from "list_emails for server-b"
                    server_ctx = f" (server: {current_server})" if current_server else ""
                    docs.append(f"Tool: {name}{server_ctx}\n{desc}")
                    ids.append(f"mcp_{name}")
                    metadatas.append({"tool_name": name, "tool_type": "mcp"})
        # The prompt listing above cuts every description to 120 characters
        # of its first line; index the full text when the manager has it.
        structured = _mcp_index_docs(mcp_mgr, disabled_map)
        if structured[0] is not None:
            docs, ids, metadatas = structured
        # One row per id (a duplicate would make the upsert fail).
        seen: Dict[str, int] = {}
        out_docs: List[str] = []
        out_ids: List[str] = []
        out_meta: List[Dict[str, str]] = []
        for doc, row_id, meta in zip(docs, ids, metadatas):
            if row_id in seen:
                continue
            seen[row_id] = 1
            out_docs.append(doc)
            out_ids.append(row_id)
            out_meta.append(meta)
        return out_docs, out_ids, out_meta

    def retrieve(self, query: str, k: int = 8, *,
                 candidate_filter: Optional[Callable[[str], bool]] = None) -> List[str]:
        """Retrieve the top-K most relevant tool names for a query."""
        routed = self.route(query, k, candidate_filter=candidate_filter)
        if routed is not None:
            return routed.names()
        filter_options = {"candidate_filter": candidate_filter} if candidate_filter is not None else {}
        rows = []
        lane_priority = {LANE_CUSTOM: 0, LANE_FASTEMBED: 1}
        # A lane that answered with nothing above its floor has said "none of
        # these", which is not the same as no lane answering at all.
        floored = False
        for lane in self._lanes:
            try:
                count = lane.count()
                if count == 0:
                    continue
                embeddings = lane.encode([query])
            except Exception as e:
                logger.warning("Tool retrieval failed in %s lane: %s", lane.name, e)
                continue
            initial = max(k * 3, 24) if k > 0 else k
            # Permission-aware widening has an absolute 256-row lane ceiling;
            # legacy queries are unchanged, including their requested window.
            ceiling = min(count, 256) if candidate_filter is not None and k > 0 else min(initial, count)
            window = min(initial, ceiling)
            lane_rows = []
            while True:
                try:
                    results = lane.collection.query(
                        query_embeddings=embeddings, n_results=window,
                        include=["metadatas", "distances"],
                    )
                    distances = (results or {}).get("distances") or []
                    lane_rows = []
                    returned = 0
                    hit_floor = False
                    for list_idx, meta_list in enumerate((results or {}).get("metadatas") or []):
                        returned += len(meta_list)
                        distance_list = distances[list_idx] if list_idx < len(distances) else []
                        for idx, meta in enumerate(meta_list):
                            name = meta.get("tool_name", "")
                            if name:
                                distance = distance_list[idx] if idx < len(distance_list) else 1.0
                                if 1.0 - distance < TOOL_SCORE_FLOOR.get(getattr(lane, "model", ""), -1.0):
                                    floored = hit_floor = True
                                    continue
                                lane_rows.append({"tool_name": name,
                                    "score": round(1.0 - distance, 4), "embedding_lane": lane.name})
                except Exception as e:
                    logger.warning("Tool retrieval failed in %s lane: %s", lane.name, e)
                    break
                if candidate_filter is None or k <= 0:
                    break
                allowed = {row["tool_name"] for row in lane_rows if candidate_filter(row["tool_name"])}
                target = max(k * 3, 24) if getattr(self, "backend", "") in (BACKEND_MEMORY, BACKEND_CHROMA) else k
                if len(allowed) >= target or window >= ceiling or returned < window or hit_floor:
                    break
                window = min(ceiling, max(window + 1, window * 2))
            rows.extend(lane_rows)
        if not rows and floored:
            # Nothing close enough (a recipe, a translation): no candidates
            # beyond a tool the request nearly names outright.
            anchor = self._strong_lexical_anchor(query)
            found = [anchor] if anchor and k > 0 and (candidate_filter is None or candidate_filter(anchor)) else []
            return self._with_app_picks(query, found, k, candidate_filter=candidate_filter)
        if not rows:
            # No vector lane could answer: none was built, all are empty, or
            # all of them raised. This used to return [] and leave the turn on
            # keyword-only tool selection. Now it drops to the lexical floor,
            # which needs no model and no network.
            return self.lexical_retrieve(query, k=k, **filter_options)
        rows.sort(key=lambda row: (-row["score"], lane_priority.get(row["embedding_lane"], 99)))
        if k > 0 and getattr(self, "backend", "") in (BACKEND_MEMORY, BACKEND_CHROMA):
            # Every vector backend votes together with the lexical lane: the
            # in-memory one was measured first (see `_with_lexical_lane`), the
            # ChromaDB one later on the real catalogue of a running instance
            # (193 built-in + 279 MCP tools, the same small English embedder):
            # 22 requests in both languages, the vector lane alone 11, fused 17.
            # Alone it answered «¿ya existe alguna librería en GitHub para
            # esto?» with git_init and a code-graph «¿de qué partes se
            # compone?» with ask_teacher/design_canvas.
            deep = [row["tool_name"] for row in
                    dedupe_results(rows, id_key="tool_name",
                                   limit=len(rows) if candidate_filter is not None else max(k * 3, 24))]
            return self._with_app_picks(query, self._with_lexical_lane(query, deep, k, **filter_options), k,
                                        candidate_filter=candidate_filter)
        if candidate_filter is not None:
            rows = [row for row in rows if candidate_filter(row["tool_name"])]
        names = [row["tool_name"] for row in
                 dedupe_results(rows, id_key="tool_name", limit=k)]
        return names[:max(0, int(k))]

    # -- the app lane ---------------------------------------------------------

    def app_scores(self, query: str) -> List[tuple]:
        """`(score, app, server id)` of the family apps whose subjects
        (src/app_topics.py) are closest to the request, best first. Faustus's
        own subjects are in the list under an empty name."""
        servers = getattr(self, "_app_servers", None)
        if not servers:
            return []
        for lane in self._lanes:
            if not self._subject_scale(lane):
                continue
            try:
                subjects, vectors = self._subject_table(lane)
                near = vectors @ np.asarray(lane.encode([query]))[0]
            except Exception as e:  # noqa: BLE001 - never fail a turn over ranking
                logger.debug("app topics unavailable: %s", e)
                continue
            best: Dict[str, float] = {}
            for app, score in zip(subjects, near):
                if (not app or app in servers) and float(score) > best.get(app, -1.0):
                    best[app] = float(score)
            return sorted(((score, app, servers.get(app, "")) for app, score in best.items()), reverse=True)
        return []

    def _subject_scale(self, lane) -> Optional[Dict[str, float]]:
        """How near is near between a request and the subjects of an app, with this lane's vectors; None when nobody measured it."""
        model = getattr(lane, "model", "")
        if model in APP_TOPIC_FLOOR:
            return {"floor": APP_TOPIC_FLOOR[model], "margin": APP_TOPIC_MARGIN, "doubt": APP_TOPIC_DOUBT, "words": APP_WORDS_WEIGHT}
        return self._router.settings.get("subjects") if self._router is not None and model == self._router.model else None

    def _subject_table(self, lane) -> tuple:
        """(whose subject each row is, their vectors): Faustus's own under "", the apps', and what the Hub does for all.

        Kept on disk with the descriptions' vectors and computed while indexing, not in the first turn that asks."""
        from src.app_topics import OWN, SHARED, TOPICS
        pairs = [(app, phrase) for app, phrases in {"": OWN, **TOPICS, **SHARED}.items() for phrase in phrases]
        key = (lane.name, tuple(pairs))
        kept = getattr(self, "_topic_vectors", None)
        if kept is None or kept[0] != key:
            cache = getattr(lane.collection, "_cache", None)
            cache = cache if hasattr(cache, "remember") else None
            rows = [cache.lookup(phrase) if cache else None for _, phrase in pairs]
            missing = [i for i, row in enumerate(rows) if row is None]
            if missing:
                for i, vector in zip(missing, np.asarray(lane.encode([pairs[i][1] for i in missing]))):
                    rows[i] = vector
            if cache:
                for (_, phrase), row in zip(pairs, rows):
                    cache.remember(phrase, row)
                cache.save()
            self._topic_vectors = kept = (key, [app for app, _ in pairs], np.stack(rows))
        return kept[1], kept[2]

    def app_kit(self, query: str, *, candidate_filter: Optional[Callable[[str], bool]] = None, by_words: bool = False) -> List[str]:
        """The tools the work of this request starts with, when it is about things the person keeps in their apps.

        A request about those things says what the person wants, not what a tool does: «¿hasta cuándo tengo contrato en
        el piso?» ranks a deadline editor above the search of the papers. So the apps are found first, one part of the
        request at a time because an errand often crosses several, and each brings its first tools (`FIRST`); with any of
        them comes the search over the things of every app. Empty when the request is about no app.

        ``by_words`` goes by the vocabulary of each app alone, without a vector: for a turn whose encoder is too busy to
        answer. It asks for a clearer sign, so it stays silent more often."""
        servers = getattr(self, "_app_servers", None) or {}
        lane = next((x for x in self._lanes if self._subject_scale(x)), None)
        if not servers or (lane is None and not by_words) or not str(query or "").strip():
            return []
        routed = self.last_route if self._last_asked == query else None
        if routed is not None and routed.talk >= tool_router.TALK_ONLY:
            return []
        from src.app_topics import FIRST, SHARED
        parts = _request_parts(query)
        if by_words or asked_on_the_spot(query):
            found, shared = self._apps_by_words(parts, servers, FIRST, SHARED)
            return self._first_tools(found, shared, servers, candidate_filter)
        hub = servers.get("hoardhub", "")
        try:
            subjects, vectors = self._subject_table(lane)
            near = vectors @ np.asarray(lane.encode(parts)).T
        except Exception as e:  # noqa: BLE001 - never fail a turn over ranking
            logger.debug("app kit unavailable: %s", e)
            return []
        scale = self._subject_scale(lane)
        floor = scale["floor"]
        found: Dict[str, float] = {}
        shared: Dict[str, float] = {}
        for column, part in enumerate(parts):
            said = self._app_words(part)
            best: Dict[str, float] = {}
            for app, score in zip(subjects, near[:, column]):
                best[app] = max(best.get(app, -1.0), float(score))
            own = best.get("", -1.0)
            least = floor + (scale["doubt"] if len(re.findall(r"\w{4,}", part)) < 3 else 0.0)
            scores = {app: score + scale["words"] * said.get(servers[app], 0.0) for app, score in best.items() if app in servers}
            top = max(scores.values(), default=-1.0)
            for app, score in scores.items():
                if score >= max(least, own, top - scale["margin"]):
                    found[app] = max(found.get(app, 0.0), score)
            for name in SHARED if hub else ():
                if best[name] >= max(floor, own):
                    shared[name] = max(shared.get(name, 0.0), best[name])
        # The words that only one app uses count by themselves too: an encoder trained on tools can miss «la receta».
        for app, share in self._apps_by_words(parts, servers, FIRST, {})[0].items():
            found.setdefault(app, floor + scale["words"] * share)
        if shared and not found:
            # «Déjame los cambios propuestos» needs to know in which app: the one whose own words the request uses most.
            said = {app: self._app_words(query).get(servers[app], 0.0) for app in FIRST if app in servers and servers[app] != hub}
            nearest = max(said, key=lambda app: said[app], default="")
            if nearest and said[nearest] >= APP_WORDS_HINT:
                found[nearest] = said[nearest]
        return self._first_tools(found, shared, servers, candidate_filter)

    def _apps_by_words(self, parts: Sequence[str], servers: Mapping[str, str], first: Mapping[str, Any],
                       shared: Mapping[str, Sequence[str]]) -> Tuple[Dict[str, float], Dict[str, float]]:
        """The apps, and what is asked of any of them, that the words of the request point at."""
        app_of = {servers[app]: app for app in reversed([a for a in first if a in servers])}
        found: Dict[str, float] = {}
        asked: Dict[str, float] = {}
        for part in parts:
            said = {server: score for server, score in self._app_words(part).items() if server in app_of}
            top = max(said.values(), default=0.0)
            for server, score in said.items():
                if score >= max(APP_WORDS_ALONE, top - APP_WORDS_MARGIN):
                    found[app_of[server]] = max(found.get(app_of[server], 0.0), score)
            stems = set(_word_stems(part))
            for name, phrases in shared.items():
                share = max((len(stems & set(told)) / len(told) for told in map(_word_stems, phrases) if len(told) > 1), default=0.0)
                if share >= 0.6:
                    asked[name] = max(asked.get(name, 0.0), share)
        return found, asked

    def _first_tools(self, found: Mapping[str, float], shared: Mapping[str, float], servers: Mapping[str, str],
                     candidate_filter: Optional[Callable[[str], bool]]) -> List[str]:
        """The first tools of these apps and of what is asked of any of them, the nearest first."""
        from src.app_topics import FIND, FIRST
        hub = servers.get("hoardhub", "")
        apps: List[str] = []
        for app in sorted(found, key=lambda name: -found[name]):        # one app per connector, the nearest one it holds
            if servers[app] not in [servers[a] for a in apps] and len(apps) < APP_KIT_APPS:
                apps.append(app)
        if not apps and not shared:
            return []
        corpus = getattr(self, "_corpus", None) or {}
        known_names = {**(corpus.get("mcp") or {}), **(corpus.get("builtin") or {})}
        out: List[str] = []

        def offer(name: str, *where: str) -> None:
            for full in (*(f"mcp__{server}__{name}" for server in where), f"mcp__family__{name}", name):
                if full in known_names:
                    if full not in out and (candidate_filter is None or candidate_filter(full)):
                        out.append(full)
                    return

        if hub:
            for name in FIND:
                offer(name, hub)
                if out:
                    break
        for app in apps:
            for name in FIRST.get(app, ()):
                offer(name, servers[app])
        for subject in sorted(shared, key=lambda name: -shared[name])[:2]:
            for name in FIRST.get(subject, ()):
                offer(name, hub, *(servers[app] for app in apps))       # a tool every app has: that of the nearest one
        return out

    def _app_words(self, text: str) -> Dict[str, float]:
        """How much of the vocabulary of `text` is each connector's own, from 0 to 1.

        The words of an app are those of its tools' names and descriptions, which carry what people call things in both
        languages. A word many apps use says little; one that only the kitchen uses says a lot."""
        corpus = (getattr(self, "_corpus", None) or {}).get("mcp") or {}
        kept = getattr(self, "_word_table", None)
        if kept is None or kept[0] != len(corpus) or kept[1] is not corpus:
            table: Dict[str, Counter] = {}
            size: Counter = Counter()
            for server in set((getattr(self, "_app_servers", None) or {}).values()):
                table[server] = Counter()
            for name, doc in corpus.items():
                server = name.split("__")[1] if name.count("__") >= 2 else ""
                if server in table:
                    table[server].update(_word_stems((doc.partition("\n")[2] or doc) + " " + name.rsplit("__", 1)[-1].replace("_", " ")))
                    size[server] += 1
            shared = Counter(stem for words in table.values() for stem in words)
            self._word_table = kept = (len(corpus), corpus, table, size, shared)
        _count, _corpus, table, size, shared = kept
        stems = _word_stems(text)
        out: Dict[str, float] = {}
        for server, words in table.items():
            told = sum(math.log((len(table) + 1) / shared[stem]) * min(1.0, 0.2 + 8 * words[stem] / size[server])
                       for stem in stems if words[stem])
            if told:
                out[server] = told / (told + 2.0)
        return out

    def _with_app_picks(self, query: str, names: List[str], k: int, *,
                        candidate_filter: Optional[Callable[[str], bool]] = None) -> List[str]:
        """`names` with the best tools of the app the request is about.

        Ranking thousands of descriptions against a short request finds tools
        that read alike, whatever app they belong to: «¿qué juegos tengo a
        medias?» brought panels and git tools, because no description of the
        game library says "a medias". The request is compared with the
        subjects of each app first; when one is clearly near, its best tools
        for the request are placed next to the general ranking's. Nothing
        changes for a request that is about no app."""
        scores = self.app_scores(query) if k > 0 else []
        if not scores:
            return names
        lane = next((x for x in self._lanes if getattr(x, "model", "") in APP_TOPIC_FLOOR), None)
        floor = APP_TOPIC_FLOOR.get(getattr(lane, "model", ""), 2.0)
        if len(names) < 2 or len(re.findall(r"\w{4,}", query)) < 3:
            floor += APP_TOPIC_DOUBT
        near: List[str] = []
        for score, app, server in scores:
            if not app or score < floor or score < scores[0][0] - APP_TOPIC_MARGIN or len(near) >= 2:
                break                       # nearer to Faustus's own tools, or to nothing
            if server not in near:
                near.append(server)
        picks: List[str] = []
        for place, server in enumerate(near):
            prefix = f"mcp__{server}__"
            picks.extend(self._best_of_server(query, lane, prefix, 3 if place == 0 else 1,
                                              candidate_filter=candidate_filter))
        if not picks:
            return names
        out: List[str] = []
        for index in range(max(len(names), len(picks))):
            for source in (picks, names):
                if index < len(source) and source[index] not in out:
                    out.append(source[index])
        return out[:max(0, int(k))]

    def _best_of_server(self, query: str, lane, prefix: str, count: int, *,
                        candidate_filter: Optional[Callable[[str], bool]] = None) -> List[str]:
        """The tools of one connector closest to the request, both lanes voting."""
        def wanted(name: str) -> bool:
            return name.startswith(prefix) and (candidate_filter is None or candidate_filter(name))

        try:
            from src.two_tier_search import bm25_scores, rrf, _ordered
            rows = lane.collection.query(
                query_embeddings=lane.encode([query]), include=["metadatas"],
                n_results=lane.count() if self.backend == BACKEND_MEMORY else min(lane.count(), 1024))
            metas = ((rows or {}).get("metadatas") or [[]])[0]
            order = [m.get("tool_name", "") for m in metas if wanted(str(m.get("tool_name") or ""))][:24]
            corpus = getattr(self, "_corpus", None) or {}
            docs = [(name, text) for name, text in (corpus.get("mcp") or {}).items() if wanted(name)]
            scored = bm25_scores(query, docs) if docs else {}
            lexical = [n for n, s in sorted(scored.items(), key=lambda row: (-row[1], row[0])) if s > 0][:24]
            return _ordered(rrf(lexical, order))[:count] if lexical else order[:count]
        except Exception as e:  # noqa: BLE001
            logger.debug("app picks unavailable: %s", e)
            return []

    def _with_lexical_lane(self, query: str, vector_order: List[str], k: int, *,
                           candidate_filter: Optional[Callable[[str], bool]] = None) -> List[str]:
        """Fuse the embedding lane's ranking with the lexical one.

        The in-memory lane is a small English embedding model. Asked in
        another language it does not fail loudly, it ranks plausibly and
        wrongly: measured on this catalogue, "lee el fichero server.py"
        returned model-download tools and no `read_file`, and "qué
        aplicaciones mías puedes usar" returned WhatsApp tools while BM25
        scored the right answer 1.0 at rank 1. The lane was deciding alone,
        so a perfect lexical match could not save the turn.

        Both lanes vote now. Measured over 17 queries in both languages:
        the lane alone 11, the lexical path alone 15, the two fused 16 —
        fusing keeps what the embedder is good at instead of trading one
        blind spot for another. It costs about 30ms per turn.

        First measured for the in-memory backend; the ChromaDB lane was
        measured separately on a live catalogue before it joined (see
        `retrieve`) rather than assuming the result transfers.
        """
        def permitted_order(names):
            return [name for name in names if candidate_filter is None or candidate_filter(name)]

        try:
            from src.two_tier_search import rrf, _ordered
        except Exception:  # noqa: BLE001 - never fail a turn over ranking
            return permitted_order(vector_order)[:max(0, int(k))]
        try:
            lexical = self.lexical_retrieve(query, k=max(k * 3, 24),
                **({"candidate_filter": candidate_filter} if candidate_filter is not None else {}))
        except Exception as exc:  # noqa: BLE001
            logger.debug("tool index: lexical lane unavailable (%s)", exc)
            return permitted_order(vector_order)[:max(0, int(k))]
        if not lexical:
            return permitted_order(vector_order)[:max(0, int(k))]
        names = permitted_order(_ordered(rrf(lexical, vector_order)))[:max(0, int(k))]
        # And still the reserved tail slot. Fusing two rankings is about
        # which tool is *most like* the request; this is about the one the
        # request nearly names outright. BM25 ranks `manage_scripts` above
        # `bash` for "run a shell command" — reasonably, its description
        # talks about running shell commands — and no amount of fusing
        # fixes that, because both lanes agree and both are wrong about
        # what was meant.
        anchor = self._strong_lexical_anchor(query)
        if anchor and anchor not in names and k > 0 and (candidate_filter is None or candidate_filter(anchor)):
            if len(names) >= k:
                names.pop()
            names.append(anchor)
        return names[:max(0, int(k))]

    def _set_corpus(self, section: str, docs: Dict[str, str]) -> None:
        """Replace one section of the lexical floor's corpus, wholesale."""
        corpus = getattr(self, "_corpus", None)
        if not isinstance(corpus, dict):
            corpus = {"builtin": {}, "mcp": {}}
            self._corpus = corpus
        corpus[section] = dict(docs)

    def corpus_rows(self) -> List[Dict[str, str]]:
        """The tool descriptions as a ``two_tier_search`` corpus.

        Falls back to ``BUILTIN_TOOL_DESCRIPTIONS`` when nothing has been
        indexed yet, so the floor answers even before ``index_builtin_tools``
        has run (and for an index built with ``__new__`` in a test).
        """
        corpus = getattr(self, "_corpus", None)
        docs: Dict[str, str] = {}
        if isinstance(corpus, dict):
            for section in ("builtin", "mcp"):
                for name, text in (corpus.get(section) or {}).items():
                    if name:
                        docs[str(name)] = str(text or "")
        if not docs:
            docs = {name: f"Tool: {name}\n{desc}"
                    for name, desc in BUILTIN_TOOL_DESCRIPTIONS.items()}
        return [{"id": name, "text": text} for name, text in docs.items()]

    def lexical_retrieve(self, query: str, k: int = 8, *,
                         candidate_filter: Optional[Callable[[str], bool]] = None) -> List[str]:
        """Tool names from ``src.two_tier_search`` over the descriptions.

        The floor under both vector backends: BM25-lite fused with hash
        embeddings by RRF, which is worse than a real embedder and infinitely
        better than the empty list this path used to return. Never raises —
        ``two_tier_search.search`` does not, and the import is guarded because
        this is the fallback OF the fallback.
        """
        try:
            from src import two_tier_search
        except Exception as exc:  # noqa: BLE001 - pragma: no cover
            logger.debug("tool index: lexical floor unavailable (%s)", exc)
            return []
        filter_options = {"candidate_filter": candidate_filter} if candidate_filter is not None else {}
        found = two_tier_search.search(self.corpus_rows(), query, k=k, **filter_options)
        names = [str(hit.get("id")) for hit in found.get("hits") or [] if hit.get("id")]
        # The same reserved tail slot `retrieve` already gives the weak
        # in-memory embedder, for the case that is strictly worse: no vector
        # lane answered at all. Without it, "run a shell command" did not put
        # `bash` in the top eight and "search the web for the latest news" did
        # not put `web_search` there -- two tests said so, in red, and the
        # safeguard for the milder case was sitting right above.
        anchor = self._strong_lexical_anchor(query)
        if anchor and anchor not in names and k > 0 and (candidate_filter is None or candidate_filter(anchor)):
            if len(names) >= k:
                names.pop()
            names.append(anchor)
            names = names[:max(0, int(k))]
        if names:
            logger.debug("tool index: no vector lane answered; lexical floor served "
                         "%d tools (tier=%s)", len(names), found.get("tier"))
        return names

    def lexical_scores(self, query: str, k: int = 3, *,
                       candidate_filter: Optional[Callable[[str], bool]] = None) -> List[tuple]:
        """The best ``k`` ``(tool name, BM25-lite score 0..1)`` pairs, best first.

        The raw lexical evidence behind ``lexical_retrieve``, for callers that
        need to know whether the top of the ranking was decided or a tie (the
        typed-decision tie fork, ``src.decision_forks``). Ties are listed in
        name order. Never raises; ``[]`` when nothing matches.
        """
        try:
            from src import two_tier_search
            docs = [(str(r.get("id")), str(r.get("text") or "")) for r in self.corpus_rows()
                    if r.get("id") and (candidate_filter is None or candidate_filter(str(r.get("id"))))]
            scores = two_tier_search.bm25_scores(query, docs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tool index: lexical scores unavailable (%s)", exc)
            return []
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        return ranked[:max(0, int(k))]

    #: A single near-literal keyword for a tool's own job, checked only when
    #: nothing else answers below. The two-meaningful-terms rule below exists
    #: so a generic word like "run" cannot force a tool by itself, but a
    #: one-word query like "terminal" or "buscar en internet" (ES: "search
    #: the internet") legitimately names exactly one tool and never appears
    #: in that tool's own opening sentence, so overlap-counting alone always
    #: missed it — bilingual, since the rest of this index is too.
    _STRONG_SYNONYM_ANCHORS: Dict[str, str] = {
        "terminal": "bash", "consola": "bash", "cmd": "bash",
        "shell": "bash", "command": "bash", "comando": "bash",
        "internet": "web_search", "buscar": "web_search", "busqueda": "web_search",
    }

    #: Cosine distance under which a tool is what was asked for, and not just
    #: the closest one. Over 157 requests written by hand it adds the tool of
    #: "show the git status" or "haz commit" and nothing to 70 of plain talk.
    MEANT_DISTANCE = 0.45

    def plainly_meant(self, query: str, names) -> Set[str]:
        """Of the tools found by likeness, the ones the request really means."""
        words = set(re.findall(r"[a-z0-9]+", str(query or "").lower()))
        out = {name for name in names if set(str(name).lower().split("_")) <= words}
        if self._router is not None:
            # It says itself which ones it is sure of, and its distances are on another scale.
            return out | (self.clear_picks(query) & set(names))
        try:
            lane = self._lanes[0]
            rows = lane.collection.query(
                query_embeddings=lane.encode([query]), n_results=min(12, lane.count()),
                include=["metadatas", "distances"])
            for meta, distance in zip(rows["metadatas"][0], rows["distances"][0]):
                if float(distance) < self.MEANT_DISTANCE and meta.get("tool_name") in names:
                    out.add(meta["tool_name"])
        except Exception as e:  # noqa: BLE001 - the words still count
            logger.debug("tool index: distances unavailable (%s)", e)
        return out

    def _strong_lexical_anchor(self, query: str) -> str:
        """One near-literal tool intent that a weak embedding may miss.

        An exact usage example or a direct file read can anchor the shortlist.
        For descriptions, use the opening sentence and require two meaningful
        terms so a generic word such as "run" cannot force a tool.
        """
        if (self._FILE_EXT_RE.search(query) and not self._WEB_RE.search(query)
                and re.match(r"\s*(?:read|leer|lee)\b", query, re.I)):
            return "read_file"

        phrase = _plain_phrase(query)
        for name, examples in _TOOL_EXAMPLES.items():
            if any(_plain_phrase(example) == phrase for example in examples):
                return name

        wanted = _anchor_terms(query)
        if len(wanted) >= 2:
            best_name = ""
            best_score = (0.0, 0, 0)
            for order, row in enumerate(self.corpus_rows()):
                overlap = wanted & _opening_terms(str(row.get("text") or ""))
                if len(overlap) < 2:
                    continue
                score = (len(overlap) / len(wanted), len(overlap), -order)
                if score > best_score:
                    best_score = score
                    best_name = str(row.get("id") or "")
            if best_name:
                return best_name
        for term in sorted(wanted):
            hit = self._STRONG_SYNONYM_ANCHORS.get(term)
            if hit:
                return hit
        return ""

    # Structural recurring-schedule intent. Typo-resilient (matches "every dya"
    # via "every <word>"), and catches bare clock times ("at 7:30 am", "7am").
    # Used in addition to the literal keyword hints below.
    _SCHEDULE_RE = re.compile(
        r"\bevery\s+\w+"                                       # every day / dya / morning / monday / 2 hours
        r"|\b(?:daily|nightly|hourly|weekly|monthly)\b"
        r"|\beach\s+(?:day|morning|night|week|hour|evening)\b"
        r"|\bat\s+\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)\b"  # at 7:30 am / at 7am
        # Spanish: cada día / cada mañana / todos los días / que se repita /
        # diariamente / cada hora / a las 8 / avísame cuando (a watch)
        r"|\bcada\s+(?:d[ií]a|ma[ñn]ana|noche|semana|hora|mes|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|\d+\s*(?:horas?|minutos?|d[ií]as?))\b"
        r"|\btodos\s+los\s+d[ií]as\b|\btodas\s+las\s+ma[ñn]anas\b|\bque\s+se\s+repita\b|\bdiari[oa]mente\b|\bsemanalmente\b"
        r"|\ba\s+las\s+\d{1,2}(?::\d{2})?\b(?!\s*(?:horas de|h de))"
        r"|\bav[ií]same\s+(?:cuando|si|en cuanto)\b|\bnotify me when\b|\balert me when\b|\btell me when\b",
        re.I,
    )
    _WEB_RE = re.compile(
        r"https?://|www\.|\b(?:visit|open|fetch|check|read)\s+(?:this\s+)?(?:url|link|site|website|page)\b",
        re.I,
    )

    # TOOL-02: bilingual, structural (no keyword list to keep in sync across
    # languages) — an edit/read/write verb, EN or ES, anywhere in the query.
    _FILE_EDIT_RE = re.compile(
        r"\b(?:edit|editar|edita|editame|modify|modificar|modifica|change|cambiar|cambia|"
        r"write|escribe|escribir|read|lee|leer|open|abre|abrir|create|crea|crear|"
        r"fix|arregla|arreglar|update|actualiza|actualizar|save|guarda|guardar)\b",
        re.I,
    )
    #: A bare file extension token (`.txt`, `.py`, `archivo.md`...). Deliberately
    #: not anchored to a filename shape beyond the dot+letters: the acceptance
    #: case is exactly "a file with this extension", not a specific path.
    _FILE_EXT_RE = re.compile(r"\.[A-Za-z]{1,6}\b")
    _DELIVERABLE_INSPECTION_RE = re.compile(
        r"\b(?:inspect|inspection|check|checks|verify|compare|review|"
        r"inspecta|inspecciona|inspeccionad|inspeccionar|inspecci[oó]n|comprueba|comprobar|verifica|"
        r"verificar|revisa|revisar|compara|comparar)\b",
        re.I,
    )
    _DELIVERABLE_EXT_RE = re.compile(
        r"\.(?:pptx?|potx?|docx?|xlsx?|pdf)\b", re.I,
    )

    # Keyword hints: if the query mentions these words, force-include the tools.
    _KEYWORD_HINTS = {
        # NOTE: "tell" was removed from this set. It fired on any "tell me ..."
        # request (e.g. "visit <url> and tell me the title"), force-including the
        # whole email toolset and crowding out the relevant tools — the model then
        # believed it had only email tools and refused web/other tasks (#1707).
        frozenset({"email", "emails", "mail", "mails", "gmail", "googlemail", "message", "messages", "send", "reply", "replies", "inbox", "unread"}):
            {"list_email_accounts", "list_emails", "read_email", "scan_email_unsubscribes", "unsubscribe_email", "send_email", "reply_to_email", "bulk_email", "delete_email", "archive_email", "mark_email_read", "resolve_contact", "ui_control"},
        frozenset({"calendar", "event", "meeting", "schedule", "appointment"}):
            {"manage_calendar"},
        # WhatsApp: read and send through the paired bridge.
        frozenset({"whatsapp", "wasap", "guasap", "whats", "dile a", "mándale", "mandale", "escríbele", "escribele",
                   "contéstale", "contestale", "responde a", "avisa a", "por whatsapp", "un whatsapp", "mensaje a",
                   "reacciona", "nota de voz", "audio de"}):
            {"whatsapp_read", "whatsapp_send", "whatsapp_react", "ask_user"},
        # Candidature follow-up: mail → Jobhunter's Hoard (+ calendar) in one tool.
        frozenset({"jobhunter", "jubhunter", "jobhunters", "jubhunters", "rechazado", "rechazos", "rechazo",
                   "entrevista", "entrevistas", "candidatura", "candidaturas", "rejections", "rejected",
                   "interviews", "interview invitation", "job applications", "empresas me han"}):
            {"review_candidature_mail"},
        # Detached background `bash` jobs (#!bg): check on / read output / kill.
        frozenset({"background job", "background jobs", "bg job", "bg jobs",
                   "background task", "is the job done", "check the job",
                   "check on that job", "job output", "kill the job",
                   "kill the background", "stop the background", "running job"}):
            {"manage_bg_jobs"},
        frozenset({"note", "todo", "reminder", "remind", "checklist", "remember to"}):
            {"manage_notes"},
        # The second brain: vault notes + typed entities with facts over time.
        # Deliberately separate from the manage_notes hint above — "apunta en
        # mis notas" and "note this" both land here too (the vault is where a
        # durable note belongs), while manage_notes stays the quick
        # checklist/reminder tool.
        frozenset({"segundo cerebro", "second brain", "mi wiki", "my wiki",
                   "mis notas", "my notes", "apunta en mis notas",
                   "apunta esto", "note this in my brain", "note this in my notes",
                   "qué sé de", "que se de", "what do i know about",
                   "wikilink", "wikilinks", "note graph", "grafo de notas"}):
            {"brain"},
        # The Cerebro as JSON Canvas files (src/brain/canvas.py).
        frozenset({".canvas", "json canvas", "jsoncanvas", "canvas de obsidian", "obsidian canvas",
                   "exporta a canvas", "export to canvas", "importa el canvas", "import canvas"}):
            {"brain_canvas_export", "brain_canvas_import"},
        # Obsidian Bases over the Cerebro (src/brain/bases.py).
        frozenset({".base", "obsidian bases", "obsidian base", "base de obsidian", "bases de obsidian",
                   "vista de base", "tabla de mis notas", "table of my notes"}):
            {"brain_base"},
        # Fresh-context reviews and drafting (src/goldfish.py).
        frozenset({"ojos frescos", "fresh eyes", "sin contexto", "goldfish", "pez y elefante", "elephant",
                   "revisión independiente", "second opinion", "segunda opinión", "panel de modelos"}):
            {"goldfish_review"},
        # Experiment arms and the improvement loop on a Loop Card (src/loop_arms.py).
        frozenset({"experiment arms", "brazos de experimento", "keep bar", "bucle de mejora", "improvement loop",
                   "es ruido o mejora", "a/a", "variantes contra la línea base"}):
            {"loop_arms", "loop_improve", "loop_card_plan"},
        # Chat/session management. "rename" alone maps to documents below, so a
        # request like "rename the last 12 sessions/chats" needs these session
        # keywords to surface the right tools (NOT app_api — /api/sessions is
        # owner-filtered and returns empty for tool calls).
        frozenset({"sessions", "my chats", "these chats", "those chats",
                   "chat history", "rename chat", "rename session",
                   "rename the chat", "rename my chat", "rename the session",
                   "archive chat", "archive session", "delete chat",
                   "delete session", "fork chat", "fork session",
                   "name the chats", "name my chats", "rename them"}):
            {"list_sessions", "manage_session"},
        frozenset({"recurring", "every day", "every hour", "every morning",
                   "every evening", "every night", "every week", "each morning",
                   "daily task", "background task", "scheduled task", "schedule a",
                   "automatically", "auto-summarize", "auto summarize",
                   "cron", "periodically", "on a schedule", "set up a task",
                   "create a task", "summarize my inbox every", "remind me every"}):
            {"manage_tasks"},
        frozenset({"contact", "address", "phone", "who is"}):
            {"resolve_contact", "manage_contact"},
        frozenset({"save contact", "add contact", "new contact", "update contact",
                   "edit contact", "delete contact", "remove contact",
                   "save this person", "add to contacts", "save to contacts",
                   # "add <name> to (my) contacts" — words between 'add' and
                   # 'contacts' break the literal phrase match above, so anchor
                   # on the tail.
                   "to my contacts", "to contacts", "to address book",
                   # "save this for <person>" / "save it for <person>" — the user
                   # is storing info on a known person without using the literal
                   # word 'contact'. Catches the address/phone-paste pattern.
                   "save this for", "save it for", "save for",
                   "save this one for", "save that for",
                   # Postal-address-like signals
                   "postal code", "zip code", "street address",
                   "mailing address", "their address"}):
            {"manage_contact"},
        # "Ask another model" intent → chat_with_model relays to a
        # different model and returns its answer. ask_teacher escalates
        # to the configured teacher. (second_opinion was removed.)
        frozenset({"ask gpt", "ask claude", "ask gemini", "ask deepseek",
                   "ask minimax", "ask qwen", "ask the", "ask another model",
                   "what does", "what would", "second opinion", "other model",
                   "different model", "compare answers", "compare models",
                   "delegate to", "have model"}):
            {"chat_with_model", "ask_teacher", "list_models"},
        # Deep research intent (incl. common typo "reserach")
        frozenset({"web search", "search the web", "search online", "look up",
                   "find info online", "find information online",
                   "find info", "find information", "online about",
                   "on the internet", "google", "latest", "current", "news",
                   "weather", "forecast", "stock price", "price of"}):
            {"web_search", "web_fetch"},
        frozenset({"research", "reserach", "reasearch", "look into", "investigate",
                   "deep dive", "deep research", "find out about", "study up on",
                   "report on", "do research", "look up everything"}):
            {"trigger_research"},
        # Settings-change intent — "change my…/set my…/use X for…/turn on…".
        frozenset({"change my", "set my", "use the voice", "change the voice",
                   "my voice", "tts voice", "search engine", "default model",
                   "teacher model", "task model", "background model", "image quality",
                   "reminder channel", "send reminders to", "remind me by",
                   "speak faster", "speak slower", "agent timeout", "token budget",
                   "max tool calls", "use this model for", "use that model for",
                   "my settings", "change setting", "change a setting", "set setting",
                   "preference", "preferences", "configure"}):
            {"manage_settings", "ui_control"},
        # API-integration intent → the api_call tool. Mirrors the agent-loop
        # "integrations" domain so api_call still surfaces on the retrieval and
        # keyword-fallback paths (not just the deterministic domain seed) when a
        # user names a connected service.
        frozenset({"api_call", "api call", "integration", "integrations",
                   "home assistant", "homeassistant", "miniflux", "gitea",
                   "linkding", "jellyfin"}):
            {"api_call"},
        # Managing EXISTING research in the Library — open/read/find/delete.
        frozenset({"my research", "the research", "research on", "open research",
                   "read research", "find research", "delete research",
                   "remove research", "list research", "my reports", "the report",
                   "saved research", "research library", "past research",
                   "research i did", "research about"}):
            {"manage_research", "trigger_research"},
        # Document edit/update intent
        frozenset({"edit", "change", "fix", "rewrite", "update",
                   "replace", "add a", "tweak", "modify", "rename", "paragraph",
                   "section", "line", "the doc", "the docs", "the document", "the documents", "in the doc", "in the docs", "in document"}):
            {"edit_document", "update_document", "create_document", "suggest_document"},
        # Document deletion / management — include generic open/find/read/show
        # verbs + file/doc synonyms so "open my <X>", "find the <X>", "delete
        # <X>" reach manage_documents even without the literal word "document".
        frozenset({"delete this doc", "delete the doc", "delete document",
                   "remove document", "remove the doc", "trash", "list document", "list documents",
                   "list doc", "list docs", "all my docs", "my document", "my documents", "my doc", "my docs", "my files",
                   "open the", "open my", "open document", "open doc", "find the",
                   "find my", "find document", "read the", "read my", "show me the",
                   "show my", "the file", "my file", "the report", "the write-up",
                   "the writeup", "saved document", "in my library", "in the library"}):
            {"manage_documents", "edit_document"},
        # Theme / UI control intent
        frozenset({"theme", "color scheme", "colors of the ui", "make it dark",
                   "make it light", "make the ui", "switch theme", "change theme",
                   "dark mode", "light mode", "toggle",
                   "pon el tema", "cambia el tema", "crea un tema", "hazme un tema",
                   "tema oscuro", "tema claro", "paleta", "modo oscuro", "modo claro",
                   "modo chat", "modo agente", "cambia de modelo", "cambia el modelo"}):
            {"ui_control"},
        # Desktop control intent (FAUSTUS): see the screen / drive the mouse
        # and keyboard of the machine the server runs on. ES + EN. Generic
        # English words ("type", "window", "click", "screen") are anchored in
        # short phrases so "what type of file" or "a window function" do not
        # drag seven schemas into an unrelated turn.
        frozenset({"screenshot", "screenshots", "screen shot", "captura", "captura de pantalla",
                   "capturas", "pantallazo", "pantalla", "mi pantalla", "en pantalla",
                   "the screen", "my screen", "on screen", "on my screen", "on the screen",
                   "escritorio", "the desktop", "my desktop", "on the desktop", "desktop app",
                   "ventana", "ventanas", "the window", "a window", "active window",
                   "which window", "what windows", "windows are open", "open windows",
                   "focus the window", "switch to the window", "bring to front",
                   "click", "clic", "haz clic", "click on", "click the", "double-click", "double click",
                   "right-click", "right click", "pulsa", "pulsa el", "presiona", "teclea",
                   "escribe en", "type into", "type in the", "type it in", "press enter",
                   "pulsa enter", "atajo de teclado", "keyboard shortcut", "scroll down",
                   "scroll up", "desplaza", "desplázate", "baja en la", "sube en la"}):
            {"desktop_screenshot", "desktop_list_windows", "desktop_focus_window",
             "desktop_click", "desktop_type", "desktop_key", "desktop_scroll"},
        # Cookbook / model serving intent — user says "kill cookbook",
        # "stop the model", "what's running", etc.
        frozenset({"cookbook", "kill cookbook", "stop cookbook",
                   "stop the model", "kill the model", "kill my model",
                   "what's running", "what is running", "whats running",
                   "running models", "running model", "running server",
                   "shut down vllm", "shutdown vllm", "stop vllm",
                   "stop serving", "kill serve", "cancel serve"}):
            {"list_served_models", "stop_served_model"},
        # Cookbook serve / launch / preset / server selection
        frozenset({"serve", "launch", "spin up", "start the model", "run the model",
                   "debug launch", "launch command", "drivers", "driver",
                   "preset", "presets", "which server", "what servers",
                   "gpu box", "cookbook server", "vllm", "sglang", "mlx", "llama.cpp",
                   "on the server", "on the gpu"}):
            {"serve_preset", "serve_model", "list_serve_presets",
             "list_cookbook_servers", "list_cached_models"},
        # Cookbook downloads
        frozenset({"download", "downloading", "downloads",
                   "cancel download", "stop download", "kill download",
                   "what's downloading", "download progress", "pull model", "grab model"}):
            {"list_downloads", "cancel_download", "download_model",
             "list_cookbook_servers"},
        # HuggingFace search + cached model browse
        frozenset({"huggingface", "hugging face", "hf search",
                   "find a model", "search models", "search for a model",
                   "models for", "best model for"}):
            {"search_hf_models", "list_cached_models"},
        frozenset({"cached models", "list models", "my models",
                   "what models do i have", "is it downloaded",
                   "do i have", "already downloaded", "on disk"}):
            {"list_cached_models", "search_hf_models"},
        # Tool on/off / panel open intent — user says "turn off shell",
        # "disable search", "open library", "show gallery", etc.
        frozenset({"turn off", "turn on", "disable", "enable",
                   "shell off", "shell on", "search off", "search on",
                   "research off", "research on", "incognito",
                   "switch model", "change model", "set mode", "agent mode", "chat mode",
                   "open library", "open documents", "open gallery", "open email",
                   "open inbox", "open settings", "open memories", "open memory",
                   "open skills", "open notes", "open chats", "open sessions",
                   "show library", "show gallery", "show inbox", "show settings",
                   "show memory", "show memories", "show skills", "show notes",
                   "show chats", "show sessions", "show documents"}):
            {"ui_control"},
        # Document creation intent
        frozenset({"write a", "create a doc", "draft", "compose", "poem", "story",
                   "essay", "outline", "letter"}):
            {"create_document", "edit_document", "update_document"},
        # Uncertainty sensor: which observation to make next.
        frozenset({"qué pruebo primero", "que pruebo primero", "qué mido primero", "que mido primero",
                   "what should i test next", "what to test next", "what should i measure next",
                   "which test separates", "prueba más barata que separa",
                   "distinguir entre estas causas", "tell these causes apart",
                   "competing hypotheses", "hipótesis en competencia"}):
            {"uncertainty_next_observation"},
        # Prior art (GIT-08): reuse/adapt/write, verified live against GitHub.
        frozenset({"prior art", "ya existe", "hay alguna librería", "hay una librería",
                   "reutilizar", "reuse or write", "no reinventes la rueda",
                   "don't reinvent the wheel", "qué repos", "que repos",
                   "before i build", "antes de construir", "antes de construirlo",
                   "existing library", "existing libraries", "open source alternative",
                   "alternativa de código abierto", "should i write this or use",
                   "is there a package for", "is there a library for"}):
            {"prior_art"},
        # The project's own published source: has this file moved since this copy?
        frozenset({"upstream", "aguas arriba", "published version", "versión publicada", "version publicada",
                   "later version", "versión posterior", "version posterior", "already fixed", "ya está arreglado",
                   "ya esta arreglado", "has this been fixed", "se arregló después", "se arreglo despues",
                   "since this version", "desde esta versión", "desde esta version", "published repository",
                   "repositorio publicado"}):
            {"project_origin"},
    }

    @classmethod
    def keyword_tools_for_query(
        cls, query: str, *, match_substrings: bool = False,
    ) -> Set[str]:
        """Return deterministic keyword hints with caller-selected matching semantics."""
        from src.spanish_all import without_spanish_all
        ql = without_spanish_all((query or "").lower())
        selected: Set[str] = set()
        for keywords, tools in cls._KEYWORD_HINTS.items():
            if any(kw in ql for kw in keywords) if match_substrings else _any_word(frozenset(keywords)).search(ql):
                selected.update(tools)
        # Inspection is a distinct intent from reading/editing a file. Keep
        # this tool conditional on both an inspection verb and a deliverable
        # extension, so ordinary mentions of presentations do not add it.
        if (cls._DELIVERABLE_INSPECTION_RE.search(ql)
                and cls._DELIVERABLE_EXT_RE.search(ql)):
            selected.add("inspect_deliverable")
        # «Hazme un contador de lavadoras» names no tool; an app the person has is named by its name.
        from src.miniapps.words import tools_for as _miniapp_tools
        selected |= _miniapp_tools(query)
        return selected

    def get_tools_for_query(
        self, query: str, k: int = 8, always_include: Optional[Set[str]] = None,
        *, owner: Optional[str] = None, rerank_tools: bool = False,
    ) -> Set[str]:
        """Get the set of tool names to include for a given user query.

        With ``k=0``, only what its words ask for, without looking for likeness."""
        base = set(always_include or ALWAYS_AVAILABLE)
        routed = self.route(query, k + k // 2) if not (rerank_tools and owner) and k > 0 else None
        if k > 0:
            self.last_route, self._last_asked = routed, query
        if rerank_tools and owner and k > 0:
            candidates = self.retrieve(query, k=min(32, max(k, k * 4)))
            retrieved = rerank_candidates(query, candidates, k=k, owner=owner)
        elif routed is not None:
            retrieved = routed.offer(k)
            logger.info("[tool-router] %s talk=%.2f sure=%.2f %.0fms: %s", routed.app or "faustus", routed.talk, routed.sure, routed.ms, retrieved)
        else:
            retrieved = self.retrieve(query, k=k) if k > 0 else []
        base.update(retrieved)
        # Keyword-based force-include for common intents. Match on word
        # boundaries, not raw substrings, so short hints like "fix", "line",
        # "serve", "reply" or "unread" don't fire inside unrelated words
        # ("prefix", "deadline"/"online", "observe"/"reserve", "replying",
        # "unreadable"). Same word-boundary matching used in topic_analyzer.
        ql = query.lower()
        base.update(self.keyword_tools_for_query(query))
        # Structural scheduling-intent detection — typo-resilient (the literal
        # keyword "every day" misses "every dya"). Catches "every <word>",
        # daily/nightly/etc., or a clock time like "at 7:30 am" / "7am", which
        # all signal a recurring/scheduled task. Force-include manage_tasks so
        # the agent can actually create the cron job instead of fumbling.
        if self._SCHEDULE_RE.search(ql):
            base.add("manage_tasks")
        # TOOL-02: deterministic minimum for on-disk file work. Semantic
        # retrieval is best-effort (embedder down, cold cache, a degraded
        # lane — see this module's own docstring); a request that plainly
        # names a file — an extension token, ES or EN edit/read verb — must
        # keep `read_file`/`write_file` reachable regardless of whether
        # ranking found them, the same way `_WEB_RE`/`_SCHEDULE_RE` above are
        # unconditional. Bilingual because the acceptance case for this is a
        # Spanish request ("editar un archivo .txt").
        if self._FILE_EDIT_RE.search(ql) and self._FILE_EXT_RE.search(ql):
            base.update({"read_file", "write_file"})
        # URL/site requests need web tools even when embedding retrieval is
        # stubbed/unavailable. Keep this structural, not always-on, so trivial
        # prompts do not drag web schemas into the agent context.
        if self._WEB_RE.search(query):
            base.update({"web_search", "web_fetch"})
        # Hard steering: when the query is a clear "save info about a specific
        # person" pattern (address paste + name, phone next to a name, etc.),
        # the model has been observed defaulting to manage_memory even with
        # manage_contact in the toolset. Pull memory out for these queries so
        # the model literally cannot pick it. ALWAYS_AVAILABLE includes
        # manage_memory by default; we override that here.
        # The "for/to <word>" check needs to allow lowercase names (users
        # don't always capitalize) but filter out timing/pronoun stopwords
        # so "save this for later" / "save for tomorrow" don't trigger.
        _CONTACT_STOPWORDS_AFTER_FOR = {
            "later", "tomorrow", "yesterday", "now", "then", "today",
            "tonight", "me", "us", "you", "him", "her", "them", "myself",
            "yourself", "next", "this", "that", "the", "a", "an", "future",
            "real", "use", "uses", "another", "future", "reference",
        }
        # Regex catches "save (this|it|the|her|...|<noun>) for <name>" / "to my
        # contacts" patterns. More forgiving than literal-keyword matching —
        # 'save this address for Alex' uses one extra word between 'save' and
        # 'for' that breaks the contiguous 'save this for' phrase.
        save_for_match = re.search(
            r"\bsave\b(?:\s+\w+){0,3}\s+(?:for|to)\s+([A-Za-z]+)",
            ql,
        )
        # "to my contacts", "into my contacts", "in my address book", etc.
        to_contacts = re.search(r"\b(?:to|in|into)\s+(?:my\s+)?(?:contacts|address\s+book)\b", ql)
        # Possessive: "save (his|her|their) (address|phone|email|number) ..."
        # — strong contact signal even without "for <name>". Force-include
        # manage_contact here too since the keyword fallback misses this
        # construction.
        possessive_contact = re.search(
            r"\bsave\b(?:\s+\w+){0,2}\s+(?:his|her|their)\s+(?:address|phone|number|email|contact|details)",
            ql,
        )
        word_after = (
            save_for_match.group(1).lower() if save_for_match else None
        )
        contact_only_signal = (
            (save_for_match is not None
             and word_after is not None
             and word_after not in _CONTACT_STOPWORDS_AFTER_FOR)
            or to_contacts is not None
            or possessive_contact is not None
        )
        if possessive_contact is not None:
            base.add("manage_contact")
        if contact_only_signal and "manage_contact" in base:
            base.discard("manage_memory")
        picked = PickedTools(base)
        picked.ranked = tuple(name for name in retrieved if name in base)
        return picked


# ── Singleton ──

_tool_index: Optional[ToolIndex] = None
_last_attempt = 0.0
_last_error = ""
_RETRY_INTERVAL = 30.0
# The same failure repeating (no embedder at all: fastembed missing, model
# not downloadable offline) doubles the wait between attempts up to this.
_RETRY_INTERVAL_MAX = 600.0
_retry_interval = _RETRY_INTERVAL
# Held while a build is running. A caller that finds it taken gets None at
# once (keyword fallback) instead of queueing behind a model load; the agent
# loop's per-request timeout therefore never fires on the index itself.
_build_lock = threading.Lock()


def tool_rerank_options(owner: Optional[str]) -> dict:
    """Default-off, owner-bound choice; legacy callers keep their exact signature."""
    if not owner or not str(owner).strip():
        return {}
    try:
        from src.settings import get_user_setting
        if get_user_setting("agent_tool_rerank", owner, False) is True:
            return {"owner": owner, "rerank_tools": True}
    except Exception:
        logger.debug("tool reranker setting unavailable", exc_info=True)
    return {}


def rerank_candidates(query: str, names: List[str], *, k: int, owner: str) -> List[str]:
    """Rescore public built-ins only. MCP positions and descriptions stay local."""
    fallback = list(names[:max(0, k)])
    if not owner or not str(owner).strip() or k <= 0:
        return fallback
    public = [{"id": name, "text": BUILTIN_TOOL_DESCRIPTIONS[name]}
              for name in names if name in BUILTIN_TOOL_DESCRIPTIONS]
    if len(public) < 2:
        return fallback
    try:
        from src.rerank import rerank
        result = rerank(query, public, owner=owner, head=32, timeout=2.0)
        if not result.reranked:
            logger.info("Tool reranking unavailable (%s); keeping retrieval order", result.reason)
            return fallback
        ordered = [row["id"] for row in result.passages]
        if sorted(ordered) != sorted(row["id"] for row in public):
            return fallback
        ranked = iter(ordered)
        return [next(ranked) if name in BUILTIN_TOOL_DESCRIPTIONS else name
                for name in names][:k]
    except Exception:
        logger.warning("Tool reranking failed; keeping retrieval order", exc_info=True)
        return fallback


def _build_index() -> ToolIndex:
    """Build + populate an index; a failing Chroma build retries in memory."""
    idx: Optional[ToolIndex] = None
    try:
        idx = ToolIndex()
        idx.index_builtin_tools()
        return idx
    except ToolIndexUnavailable:
        raise
    except Exception as e:
        if idx is not None and idx.backend == BACKEND_MEMORY:
            raise
        if idx is None:
            # ToolIndex() itself raised: Chroma failures are caught inside
            # the constructor, so this is the lane that was actually built —
            # usually the memory lane. Do not blame a "ChromaDB-backed
            # build"; the retry below decides whether memory works at all.
            logger.warning("tool index: build failed before an index existed (%s); retrying with the in-memory lane", e)
        else:
            logger.warning("tool index: ChromaDB-backed build failed (%s); using the in-memory lane", e)
    idx = ToolIndex(force_memory=True)
    idx.index_builtin_tools()
    return idx


def get_tool_index() -> Optional[ToolIndex]:
    """Get or create the singleton ToolIndex. Returns None if unavailable.

    Never blocks on a build in progress and caches an "unavailable" answer
    for ``_RETRY_INTERVAL`` seconds, so a request thread pays at most one
    build per interval and otherwise returns immediately.
    """
    global _tool_index, _last_attempt, _last_error, _retry_interval

    idx = _tool_index
    if idx is not None and idx.healthy:
        if getattr(idx, "_router", None) is not tool_router.get():
            renew_soon()
        return idx

    now = time.monotonic()
    if now - _last_attempt < _retry_interval:
        return None
    if not _build_lock.acquire(blocking=False):
        return None
    try:
        _last_attempt = now
        try:
            idx = _build_index()
        except Exception as e:
            message = f"{type(e).__name__}: {e}"
            # The first failure is a WARNING; the same failure repeating is
            # noise, so it drops to DEBUG and backs off until the message
            # changes.
            repeated = message == _last_error
            if repeated:
                _retry_interval = min(_retry_interval * 2, _RETRY_INTERVAL_MAX)
            else:
                _retry_interval = _RETRY_INTERVAL
            _last_error = message
            logger.log(
                logging.DEBUG if repeated else logging.WARNING,
                "ToolIndex init failed (will retry in %.0fs): %s", _retry_interval, message,
            )
            _tool_index = None
            return None
        _last_error = ""
        _retry_interval = _RETRY_INTERVAL
        _tool_index = idx
        return idx
    finally:
        _build_lock.release()


_renewing = threading.Lock()


def renew_soon() -> bool:
    """Build the index again in the background and put it in place once it knows
    every tool; the current one answers meanwhile. For a tool router that has
    just been installed, changed or taken away."""
    if not _renewing.acquire(blocking=False):
        return False

    def work() -> None:
        global _tool_index
        try:
            with _build_lock:
                fresh = _build_index()
                from src.tool_utils import get_mcp_manager
                manager = get_mcp_manager()
                if manager is not None:
                    from src.agent_loop import _load_mcp_disabled_map
                    fresh.index_mcp_tools(manager, _load_mcp_disabled_map())
                _tool_index = fresh
            logger.info("Tool index renewed (%s)", fresh._router.model if fresh._router is not None else "no router")
        except Exception as e:  # noqa: BLE001 - the one in place keeps answering
            logger.warning("Tool index not renewed: %s: %s", type(e).__name__, e)
        finally:
            _renewing.release()

    threading.Thread(target=work, name="tool-index-renew", daemon=True).start()
    return True


def reset_tool_index() -> None:
    """Clear the singleton so embedding endpoint changes rebuild tool lanes."""
    global _tool_index, _last_attempt, _last_error, _retry_interval
    _tool_index = None
    _last_attempt = 0.0
    _last_error = ""
    _retry_interval = _RETRY_INTERVAL


_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def tool_index_warmup_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Should app startup pre-build the tool index in the background?

    On by default: building it costs one fastembed model load (the document
    vectors come from the on-disk cache) and it removes the first-request
    penalty. ``ODYSSEUS_TOOL_INDEX_WARMUP=0`` turns it off; an explicit
    ``ODYSSEUS_STARTUP_WARMUPS=0`` (the opt-out for all warmups) is honoured
    too unless the tool-index switch says otherwise.
    """
    env = os.environ if env is None else env
    explicit = (env.get("ODYSSEUS_TOOL_INDEX_WARMUP") or "").strip().lower()
    if explicit:
        return explicit in _TRUTHY
    legacy = (env.get("ODYSSEUS_STARTUP_WARMUPS") or "").strip().lower()
    if legacy in _FALSY:
        return False
    return True


#: Cap on the indexed text of one MCP tool. Long enough for a tool's
#: purpose, when-to-use and the bilingual trigger words servers append; short
#: enough that one verbose server cannot dominate the lexical floor.
MCP_INDEX_DESC_CHARS = 1500


def _builtin_router_tools() -> List["tool_router.Tool"]:
    """Faustus's own tools as the router reads them."""
    params: Dict[str, List[str]] = {}
    try:
        from src.tool_schemas import FUNCTION_TOOL_SCHEMAS
        for entry in FUNCTION_TOOL_SCHEMAS:
            fn = entry.get("function") if isinstance(entry, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                params[str(fn["name"])] = list(((fn.get("parameters") or {}).get("properties") or {}))
    except Exception:  # noqa: BLE001 - names and descriptions are enough
        logger.debug("tool router: native schemas unavailable", exc_info=True)
    return [tool_router.Tool(name, text=tool_router.tool_text(name, desc, "", params.get(name, ()), _TOOL_EXAMPLES.get(name) or ()))
            for name, desc in BUILTIN_TOOL_DESCRIPTIONS.items()]


def _mcp_router_tools(mcp_mgr, disabled_map, metadatas, docs) -> List["tool_router.Tool"]:
    """The connector tools of a listing, in its order, as the router reads them."""
    known: Dict[str, "tool_router.Tool"] = {}
    try:
        for app, tools in (mcp_mgr._grouped_prompt_tools(disabled_map or {}) or {}).items():
            for t in tools or []:
                name = str(t.get("qualified_name") or "").strip()
                params = list(((t.get("input_schema") or {}).get("properties") or {}))
                known[name] = tool_router.Tool(name, app=str(app), server=name.split("__")[1] if name.count("__") >= 2 else str(app),
                                               text=tool_router.tool_text(name, t.get("description") or "", str(app), params))
    except Exception:  # noqa: BLE001 - a manager without a structured listing
        logger.debug("tool router: structured listing unavailable", exc_info=True)
    out = []
    for meta, doc in zip(metadatas, docs):
        name = meta["tool_name"]
        out.append(known.get(name) or tool_router.Tool(name, app="", server=name.split("__")[1] if name.count("__") >= 2 else name,
                                                       text=tool_router.tool_text(name, doc.split("\n", 1)[-1])))
    return out


def _mcp_index_docs(mcp_mgr, disabled_map):
    """(docs, ids, metadatas) for every enabled MCP tool, from the manager's
    structured listing — the FULL description, whitespace collapsed.

    Indexing parsed `get_tool_descriptions_for_prompt()`, which cuts each
    description to 120 characters of its first line. Everything a server
    wrote after that — when to use the tool, the words a user would say
    (often in a second language) — never reached tool-RAG, so a request
    phrased the way people talk did not find the tool. (None, None, None)
    when the manager has no structured listing; the caller keeps the parsed
    text then."""
    grouped = getattr(mcp_mgr, "_grouped_prompt_tools", None)
    if not callable(grouped):
        return None, None, None
    try:
        by_server = grouped(disabled_map or {})
    except Exception:
        return None, None, None
    docs, ids, metadatas = [], [], []
    for server_name, tools in (by_server or {}).items():
        for t in tools or []:
            name = str(t.get("qualified_name") or "").strip()
            if not name or _is_native_twin(name):
                continue
            desc = " ".join(str(t.get("description") or "").split())[:MCP_INDEX_DESC_CHARS]
            server_ctx = f" (server: {server_name})" if server_name else ""
            docs.append(f"Tool: {name}{server_ctx}\n{desc}")
            ids.append(f"mcp_{name}")
            metadatas.append({"tool_name": name, "tool_type": "mcp"})
    if not docs:
        return None, None, None
    return docs, ids, metadatas
