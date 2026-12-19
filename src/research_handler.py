# src/research_handler.py
"""Handler for research service integration with expandable UI support.

Uses the IterResearch-style DeepResearcher (LLM-in-the-loop) as the primary
engine, falling back to the legacy ResearchOrchestrator or basic web search
if needed.

Includes a task registry so research survives page refreshes and can be cancelled.
"""
import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional, Dict

from src.research_utils import strip_thinking, is_low_quality
from src.constants import DEEP_RESEARCH_DIR

logger = logging.getLogger(__name__)

RESEARCH_DATA_DIR = Path(DEEP_RESEARCH_DIR)
_RESEARCH_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")


def _bounded_int(value, *, default: int, minimum: int, maximum: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, n))


def _format_probe_failure(model: str, exc: Exception) -> str:
    """Turn a failed research model probe into a user-facing message."""
    detail = getattr(exc, "detail", None)
    status = getattr(exc, "status_code", None)
    err = str(detail if detail is not None else exc).strip()

    if status in {401, 403} or "401" in err or "API key" in err or "Unauthorized" in err:
        return f"Model '{model}' requires an API key. Check your endpoint configuration."

    if status and err:
        return f"Model '{model}' probe failed: {err}"

    if err:
        return f"Cannot reach model '{model}' — {err}"

    return f"Cannot reach model '{model}' — check that the endpoint is running and accessible."


def _research_json_path(session_id: str) -> Optional[Path]:
    if not isinstance(session_id, str) or not _RESEARCH_SESSION_ID_RE.fullmatch(session_id):
        return None
    root = RESEARCH_DATA_DIR.resolve()
    path = (RESEARCH_DATA_DIR / f"{session_id}.json").resolve()
    try:
        path.relative_to(root)
    except ValueError:
        return None
    return path


class ResearchHandler:
    """Handles research service operations with iterative deep research."""

    def __init__(self):
        self._legacy_engine = None
        self._active_tasks: Dict[str, dict] = {}
        self._initialize_legacy_engine()
        RESEARCH_DATA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            n = self.recover_interrupted()
            if n:
                logger.warning("Research: %d run(s) were interrupted by a restart", n)
        except Exception:
            logger.debug("recover_interrupted failed", exc_info=True)

    # ------------------------------------------------------------------
    # Restart survival
    # ------------------------------------------------------------------
    # A run lives in `_active_tasks`, so a server restart used to erase it
    # without a trace: the screen's card said "The research failed." with
    # the last round message under it, and a reloaded screen showed nothing
    # at all (10-09-2026). A small marker JSON now goes to disk when a run
    # starts, and the next start-up turns every marker still "running" into
    # "interrupted", which /api/research/active reports so the screen can
    # show the card with a Retry.

    INTERRUPTED_MESSAGE = (
        "The server restarted while this research was running. "
        "Nothing was saved; retry starts it again."
    )

    def _write_marker(
        self, session_id: str, entry: dict, *, error: str = "", preserve_checkpoint: bool = True,
    ) -> None:
        """Persist the bare state of a run that has no report (yet)."""
        try:
            path = _research_json_path(session_id)
            if path is None:
                return
            current = {}
            if path.exists():
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    current = {}
                # Never trample a saved report with a marker.
                if current.get("result"):
                    return
            max_rounds = entry.get("max_rounds") or 0
            if entry.get("resumed_kept"):
                max_rounds += entry["resumed_kept"]["rounds_done"]
            data = {
                "marker": True,
                "query": entry.get("query", ""),
                "status": entry.get("status", "running"),
                "error": error or entry.get("error", ""),
                "model": (entry.get("progress") or {}).get("model", ""),
                "category": entry.get("category"),
                "started_at": entry.get("started_at", 0),
                "owner": entry.get("owner", ""),
                "max_rounds": max_rounds,
                "effort": entry.get("effort") or "",
                "connected_options": entry.get("connected_options"),
                "connected_progress": entry.get("connected_progress"),
            }
            # A checkpoint (rounds/findings/report parts confirmed so far) is
            # written separately by `_write_checkpoint`, at round and report
            # boundaries rather than on every status change. This coarser,
            # more frequent write must not erase it — losing the checkpoint
            # here is exactly what would happen on the timeout/error branches
            # of `start_research`, the two paths a run most needs it to
            # survive.
            if preserve_checkpoint and current.get("checkpoint"):
                data["checkpoint"] = current["checkpoint"]
            from core.atomic_io import atomic_write_json
            atomic_write_json(str(path), data, private=True)
        except Exception:
            logger.debug("research marker write failed", exc_info=True)

    def _write_checkpoint(self, session_id: str, checkpoint: dict) -> bool:
        """Merge a resumable snapshot into the run's marker JSON.

        Called from `DeepResearcher`'s checkpoint callback at round and
        report-part boundaries. Merges into whatever is on disk instead of
        replacing it, so it and `_write_marker` never race each other's
        fields away — and it never fires after a report is already saved.
        """
        try:
            path = _research_json_path(session_id)
            if path is None:
                return False
            current = {}
            if path.exists():
                try:
                    current = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    current = {}
            if current.get("result"):
                return False  # never trample a saved report
            if not current.get("marker"):
                return False  # nothing to attach a checkpoint to (run not started yet)
            current["checkpoint"] = checkpoint
            from core.atomic_io import atomic_write_json
            atomic_write_json(str(path), current, private=True)
            return True
        except Exception:
            logger.debug("research checkpoint write failed", exc_info=True)
            return False

    def recover_interrupted(self) -> int:
        """Mark every run that was still running at the last shutdown."""
        count = 0
        for p in RESEARCH_DATA_DIR.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not data.get("marker") or data.get("status") != "running":
                continue
            if p.stem in self._active_tasks:
                continue
            data["status"] = "interrupted"
            data["error"] = self.INTERRUPTED_MESSAGE
            data["interrupted_at"] = time.time()
            try:
                from core.atomic_io import atomic_write_json
                atomic_write_json(str(p), data, private=True)
                count += 1
            except Exception:
                logger.debug("marker update failed for %s", p, exc_info=True)
        return count

    def list_interrupted(self, owner: str) -> list:
        """Interrupted runs of `owner` that the screen has not dismissed."""
        out = []
        for p in RESEARCH_DATA_DIR.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not data.get("marker") or data.get("status") != "interrupted":
                continue
            if data.get("owner", "") != owner or data.get("dismissed"):
                continue
            item = {
                "session_id": p.stem,
                "query": data.get("query", ""),
                "status": "interrupted",
                "error": data.get("error") or self.INTERRUPTED_MESSAGE,
                "progress": {"phase": "error", "message": data.get("error") or self.INTERRUPTED_MESSAGE,
                             "model": data.get("model", "")},
                "started_at": data.get("started_at", 0),
                "category": data.get("category"),
            }
            # Resume is only ever offered when there is something to resume
            # from — the screen decides the third button purely on whether
            # this key is present, never by re-deriving it from the raw
            # checkpoint (see `_checkpoint_summary`).
            summary = self._checkpoint_summary(data.get("checkpoint"))
            if summary:
                item["checkpoint"] = summary
            out.append(item)
        out.sort(key=lambda x: x.get("started_at") or 0)
        return out

    @staticmethod
    def _checkpoint_summary(checkpoint) -> Optional[dict]:
        """Counts for the "Resume" button's one-line summary — never the raw
        checkpoint (findings/evolving_report can be large and are only ever
        needed server-side, by /resume itself)."""
        if not isinstance(checkpoint, dict):
            return None
        findings = checkpoint.get("findings")
        report_parts = checkpoint.get("report_parts")
        rounds_done = checkpoint.get("rounds_done")
        if not isinstance(rounds_done, int) or rounds_done <= 0:
            return None
        return {
            "rounds_done": rounds_done,
            "sources": len(findings) if isinstance(findings, list) else 0,
            "report_parts": len(report_parts) if isinstance(report_parts, list) else 0,
        }

    # ------------------------------------------------------------------
    # TASK-02 / RES-05 / QA-10: resume by confirmed units, not from scratch
    # ------------------------------------------------------------------
    # `recover_interrupted` above only ever marks a run `interrupted` — it
    # does not itself continue anything. This is the other half: given an
    # interrupted session's marker, replay ONLY what its checkpoint proves
    # was confirmed (rounds already run, sources already fetched, queries
    # already asked, report parts already written) into a fresh run whose
    # `max_rounds` is cut down by the rounds already paid for. That is the
    # entire difference between "Reanudar" and "Reintentar": a retry starts
    # the same query with empty history and burns every round again; this
    # burns only the rounds the interrupted run had not reached yet.
    #
    # Previously this logic lived only inline in the `/resume` HTTP route
    # (`routes/research/research_routes.py`), which is why QA-10 stayed
    # xfail — nothing on `ResearchHandler` itself did the resuming, only the
    # route. Moved here so the capability is a method of the class that
    # already owns every other piece of restart survival, and the route
    # becomes a thin caller (HTTP concerns: auth, endpoint resolution, status
    # codes) instead of holding the resume logic itself.

    class NoCheckpointError(ValueError):
        """The marker exists but has no usable checkpoint to resume from."""

    def _is_resumable_marker(self, session_id: str, data: dict, owner: str) -> bool:
        return bool(
            data.get("marker")
            and data.get("owner") == owner
            and not data.get("result")
            and not data.get("dismissed")
            and data.get("status") in {"interrupted", "error", "cancelled"}
            and self._active_tasks.get(session_id, {}).get("status") != "running"
        )

    def resume_interrupted(
        self,
        session_id: str,
        owner: str,
        *,
        resolve_endpoint: "Callable[[Optional[str]], Any]",
        new_session_id: Optional[str] = None,
    ) -> dict:
        """Start a new run seeded from `session_id`'s last confirmed checkpoint.

        Raises `FileNotFoundError` when there is no such session (or it is
        not `owner`'s — the same 404-not-403 answer the route already gave,
        so ownership is never revealed by which error comes back) and
        `ResearchHandler.NoCheckpointError` when the marker carries no
        checkpoint with at least one confirmed round. Both are the exact
        conditions the HTTP route already checked; this only moves where the
        checking happens.

        `resolve_endpoint(model_hint) -> (url, model, headers)` is called
        ONLY after the checkpoint has been validated — resolving an endpoint
        can itself fail (no endpoint configured) or be expensive, and a
        marker with no checkpoint must 409 without ever paying for that,
        exactly as it did before this validation lived here.
        """
        path = _research_json_path(session_id)
        if path is None or not path.exists():
            raise FileNotFoundError(session_id)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise FileNotFoundError(session_id) from exc
        if not self._is_resumable_marker(session_id, data, owner):
            raise FileNotFoundError(session_id)
        checkpoint = data.get("checkpoint")
        if not isinstance(checkpoint, dict) or not checkpoint.get("rounds_done"):
            raise self.NoCheckpointError(
                "no checkpoint to resume from yet — retry from scratch instead")

        llm_endpoint, llm_model, llm_headers = resolve_endpoint(data.get("model") or None)

        findings = checkpoint.get("findings")
        findings = ([f for f in findings if isinstance(f, dict)]
                    if isinstance(findings, list) else [])
        sources_snapshot = checkpoint.get("sources")
        prior_citations: Optional[dict] = None
        if isinstance(sources_snapshot, dict):
            try:
                # Validate before committing to a run: a damaged snapshot is
                # not permission to renumber citations silently.
                from src.research_citations import SourceRegistry
                SourceRegistry.restore(sources_snapshot)
                prior_citations = sources_snapshot
            except Exception:
                logger.warning(
                    "resume_interrupted: dropping unrestorable citation snapshot for %s",
                    session_id)
        prior_urls = {f["url"] for f in findings if f.get("url")}
        report_parts = checkpoint.get("report_parts")
        report_parts = ([p for p in report_parts if isinstance(p, str)]
                        if isinstance(report_parts, list) else [])

        rounds_done = int(checkpoint.get("rounds_done") or 0)
        requested_max_rounds = _bounded_int(data.get("max_rounds"), default=20,
                                            minimum=1, maximum=20)
        remaining_rounds = max(1, min(20, requested_max_rounds - rounds_done))

        target_session_id = new_session_id or f"rp-{uuid.uuid4().hex[:12]}"
        kept = {"rounds_done": rounds_done, "sources": len(findings),
                "report_parts": len(report_parts)}
        self.start_research(
            session_id=target_session_id,
            query=data.get("query", ""),
            llm_endpoint=llm_endpoint,
            llm_model=llm_model,
            llm_headers=llm_headers,
            max_rounds=remaining_rounds,
            category=data.get("category") or None,
            owner=owner,
            prior_report=checkpoint.get("evolving_report") or "",
            prior_findings=findings,
            prior_urls=prior_urls,
            prior_citations=prior_citations,
            prior_queries=set(checkpoint.get("queries_done") or []),
            effort=data.get("effort") or None,
            prior_report_parts=report_parts,
            resumed_from=session_id,
            resumed_kept=kept,
            connected_options=({**data["connected_options"], "prior_progress": data.get("connected_progress")}
                               if isinstance(data.get("connected_options"), dict) else None),
        )
        # Keep the original checkpoint until its replacement is durable.
        # Another restart can happen before the new run confirms a round.
        if self._write_checkpoint(target_session_id, checkpoint):
            try:
                self.dismiss_interrupted(session_id, owner)
            except Exception:
                logger.debug("dismiss_interrupted after resume failed for %s", session_id,
                            exc_info=True)
        return {
            "session_id": target_session_id,
            "status": "running",
            "query": data.get("query", ""),
            "resumed_from": session_id,
            "resumed_kept": kept,
        }

    def dismiss_interrupted(self, session_id: str, owner: str) -> bool:
        """Forget an interrupted run once the screen has shown it."""
        path = _research_json_path(session_id)
        if path is None or not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not self._is_resumable_marker(session_id, data, owner):
            return False
        try:
            path.unlink()
        except OSError:
            data["dismissed"] = True
            from core.atomic_io import atomic_write_json
            atomic_write_json(str(path), data, private=True)
        return True

    def _initialize_legacy_engine(self):
        """Initialize the legacy research engine as a fallback."""
        try:
            from research_engine import ResearchOrchestrator, Config
            config = Config(max_searches=12, max_content_per_page=15000)
            self._legacy_engine = ResearchOrchestrator(config)
            logger.info("Legacy ResearchOrchestrator initialized (fallback)")
        except ImportError:
            logger.info("Legacy research_engine.py not found — DeepResearcher only")
            self._legacy_engine = None
        except Exception as e:
            logger.warning(f"Legacy research engine init failed: {e}")
            self._legacy_engine = None

    # ------------------------------------------------------------------
    # Query synthesis & planning
    # ------------------------------------------------------------------

    async def synthesize_query(
        self, sess, latest_message: str,
        llm_endpoint: str, llm_model: str, llm_headers: dict = None,
    ) -> str:
        """Synthesize the conversation into a single focused research query.

        Reads the session history and latest message to produce a clear,
        specific research question that captures the user's full intent.
        Falls back to the latest message if synthesis fails.
        """
        # Build conversation context from history
        history = getattr(sess, 'history', [])

        # A bare affirmation ("yes", "ok", "go ahead") is the user accepting the
        # clarifying-question round, NOT a research topic — researching the word
        # "yes" is the classic failure here. When synthesis can't run or fails,
        # fall back to the earliest substantive user message (the original ask)
        # rather than the literal follow-up.
        #
        # Match on an explicit affirmation/continuation phrase only (plus the
        # empty/punctuation-only case). We deliberately do NOT use a length
        # heuristic: a short answer like "UK", "C++", or "Rust" is a real topic
        # in a clarification flow and must be left untouched.
        _AFFIRMATIONS = {
            "yes", "y", "yeah", "yep", "yup", "sure", "sure thing", "ok", "okay",
            "k", "kk", "go", "go ahead", "go for it", "do it", "please",
            "yes please", "sounds good", "continue", "proceed", "lets go",
            "let's go", "yes go ahead",
            "sí", "si", "vale", "de acuerdo", "adelante", "hazlo", "dale",
            "continúa", "continua", "sigue", "sí por favor", "si por favor",
        }

        def _normalize(text: str) -> str:
            return (text or "").strip().lower().strip("!.? ")

        def _fallback() -> str:
            normalized = _normalize(latest_message)
            if normalized and normalized not in _AFFIRMATIONS:
                return latest_message  # short or long, it's a real topic
            # Affirmation, or empty/punctuation-only: use the original ask.
            for m in history:
                c = (m.content or "").strip()
                if m.role == "user" and c and _normalize(c) not in _AFFIRMATIONS:
                    return c
            return latest_message

        if len(history) <= 1:
            return _fallback()  # No conversation to synthesize

        # Take last 6 messages max for context
        recent = history[-6:]
        convo = "\n".join(
            f"{'User' if m.role == 'user' else 'Assistant'}: {m.content[:500]}"
            for m in recent if m.content
        )
        convo += f"\nUser: {latest_message}"

        try:
            from src.llm_core import llm_call_async

            response = await llm_call_async(
                url=llm_endpoint,
                model=llm_model,
                messages=[{"role": "user", "content":
                    "Read this conversation and write a single, specific research query that captures "
                    "what the user wants to know. Include all relevant context, constraints, and preferences "
                    "they mentioned. Output ONLY the research query — nothing else.\n\n"
                    f"Conversation:\n{convo}"
                }],
                temperature=0.1,
                max_tokens=200,
                headers=llm_headers,
                timeout=15,
                max_retries=1,
            )
            query = strip_thinking(response).strip().strip('"\'')
            if query and len(query) > 5:
                return query
        except Exception as e:
            logger.warning(f"Query synthesis failed: {e}")

        return _fallback()

    async def generate_plan(
        self, query: str, llm_endpoint: str, llm_model: str, llm_headers: dict = None,
    ) -> Optional[dict]:
        """Generate a research plan for user review before starting research."""
        try:
            from src.deep_research import RESEARCH_PLAN_PROMPT, current_date_context
            from src.llm_core import llm_call_async

            prompt = current_date_context() + RESEARCH_PLAN_PROMPT.format(question=query)
            response = await llm_call_async(
                url=llm_endpoint,
                model=llm_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=1024,
                headers=llm_headers,
                timeout=30,
                max_retries=1,
            )
            response = strip_thinking(response)

            # Try to parse structured plan
            import json as _json
            parsed = None
            try:
                # Try to extract JSON from response
                _clean = response.strip()
                if _clean.startswith("```"):
                    _clean = re.sub(r'^```(?:json)?\s*', '', _clean)
                    _clean = re.sub(r'\s*```$', '', _clean)
                import re as _re
                _match = _re.search(r'\{[\s\S]*\}', _clean)
                if _match:
                    parsed = _json.loads(_match.group())
            except Exception:
                pass

            return {
                "sub_questions": parsed.get("sub_questions", []) if parsed else [],
                "key_topics": parsed.get("key_topics", []) if parsed else [],
                "success_criteria": parsed.get("success_criteria", "") if parsed else "",
                "raw": response,
            }
        except Exception as e:
            logger.warning(f"Research plan generation failed: {e}")
            return None

    # ------------------------------------------------------------------
    # Task registry — background research with persistence
    # ------------------------------------------------------------------

    def rename_owner(self, old_owner: str, new_owner: str) -> int:
        """Move in-flight research tasks from one owner key to another."""
        old_key = str(old_owner or "").strip().lower()
        new_key = str(new_owner or "").strip().lower()
        if not old_key or not new_key:
            return 0

        changed = 0
        for entry in list(self._active_tasks.values()):
            if not isinstance(entry, dict):
                continue
            if str(entry.get("owner", "")).strip().lower() == old_key:
                entry["owner"] = new_key
                changed += 1
        return changed

    def start_research(
        self,
        session_id: str,
        query: str,
        llm_endpoint: str,
        llm_model: str,
        max_time: int = None,
        hard_timeout: int = None,
        llm_headers: dict = None,
        on_complete: callable = None,
        prior_report: str = "",
        prior_findings: list = None,
        prior_urls: set = None,
        max_rounds: int = 20,
        search_provider: str = None,
        category: str = None,
        extraction_timeout: int = None,
        extraction_concurrency: int = None,
        owner: str = "",
        prior_citations: dict = None,
        prior_queries: set = None,
        prior_report_parts: list = None,
        resumed_from: str = None,
        resumed_kept: dict = None,
        effort: str = None,
        connected_options: dict = None,
    ) -> dict:
        """Start research as a background task. Returns task info dict.

        max_rounds is the safety cap; the AI's _should_stop decision (after
        min_rounds) terminates the loop earlier in normal operation.

        `resumed_from` records the original session. `resumed_kept` counts
        confirmed work so the next checkpoint preserves the total already
        used. Both are stored with the result.
        """
        if _research_json_path(session_id) is None:
            raise ValueError("Invalid research session_id")
        if prior_citations is not None:
            from src.research_citations import SourceRegistry
            SourceRegistry.restore(prior_citations)

        # Resolve the hard wall-clock timeout from settings when the caller
        # didn't pin one. Local / edge models routinely need more than the
        # old 600s default to finish a deep-research synthesis. A setting of
        # 0 disables the cap entirely (unlimited run); any other value is
        # bounded to [60, 86400] so a misconfigured settings.json can't
        # explode into a multi-day hang.
        if hard_timeout is None:
            from src.settings import get_setting
            try:
                raw_timeout = int(get_setting("research_run_timeout_seconds", 1800))
            except (TypeError, ValueError):
                raw_timeout = 1800
            if raw_timeout <= 0:
                hard_timeout = None  # 0 = no wall-clock cap (asyncio.wait_for timeout=None)
            else:
                hard_timeout = _bounded_int(
                    raw_timeout,
                    default=1800,
                    minimum=60,
                    maximum=86400,
                )
                # A local 27B writes at 8-15 tok/s: the 09-09 WAD run needed
                # 22 minutes for four rounds and ONE report call, and a report
                # written in parts (deep_research.SECTIONS_PER_PART) needs
                # several. The 1800s that suits a cloud model would cut that
                # honest work off at the knees, so a local endpoint gets the
                # cap times research_local_time_multiplier (default 3).
                try:
                    from src.model_context import is_local_endpoint
                    if is_local_endpoint(llm_endpoint):
                        mult = float(get_setting("research_local_time_multiplier", 3))
                        hard_timeout = _bounded_int(
                            int(hard_timeout * min(10.0, max(1.0, mult))),
                            default=hard_timeout, minimum=60, maximum=86400,
                        )
                except Exception:
                    pass

        # Reasoning costs time: a run that thinks at "max" writes each plan,
        # synthesis and report after up to 16k reasoning tokens, so its clock
        # grows with the level (src/mode_effort.py).
        from src import mode_effort as _mode_effort
        effort_level = _mode_effort.level_for("research", effort)
        _effort_factor = {"max": 2.0, "high": 1.5}.get(effort_level, 1.0)
        if hard_timeout and _effort_factor > 1.0:
            hard_timeout = _bounded_int(int(hard_timeout * _effort_factor), default=hard_timeout,
                                        minimum=60, maximum=86400)

        # How long the rounds may run before the report is written. The old
        # fixed 300 s suited a cloud model that answers in seconds; a local
        # 27B needs 4-5 minutes per round, so the screen's runs got one round
        # and a report from nothing ("Rounds: 2 · URLs Analyzed: 0", 08-09).
        # Unset → 60 % of the wall clock, so the final report has the rest;
        # bounded so a remote endpoint keeps a sane bill and a local one gets
        # its afternoon.
        if max_time is None:
            base = hard_timeout if hard_timeout else 3000
            max_time = _bounded_int(int(base * 0.6), default=900, minimum=300, maximum=7200)
        max_time = _bounded_int(max_time, default=900, minimum=60, maximum=7200)

        # Cancel any existing research for this session
        if session_id in self._active_tasks:
            existing = self._active_tasks[session_id]
            if existing.get("status") == "running":
                self.cancel_research(session_id)

        entry = {
            "task": None,
            "researcher": None,
            "query": query,
            "status": "running",
            "progress": {"model": llm_model},
            "result": None,
            # Why it failed, kept apart from the report so that a reason is
            # never served as one (see the error branches of `_run`).
            "error": "",
            "started_at": time.time(),
            "category": category,
            # SECURITY: track ownership so all reads / saves can filter by user.
            "owner": owner or "",
            # Remaining budget for this run. The marker also counts inherited rounds.
            "max_rounds": max_rounds,
            "effort": effort_level,
            "resumed_from": resumed_from,
            "resumed_kept": resumed_kept,
            "connected_options": ({k: v for k, v in connected_options.items() if k != "prior_progress"}
                                  if connected_options is not None else None),
            # Incremental refresh (#274): origin report + which sections to redo.
            "incremental_from": None,
            "incremental_plan": None,
            "incremental_keep_report": None,
        }
        self._active_tasks[session_id] = entry
        self._write_marker(session_id, entry, preserve_checkpoint=False)

        def on_progress(event):
            entry["progress"] = {**event, "model": llm_model}
            if event.get("data_scope") == "connected":
                entry["connected_progress"] = {k: event[k] for k in ("plan", "timeline", "data_scope") if k in event}

        def on_checkpoint(checkpoint: dict):
            if resumed_kept:
                checkpoint = {
                    **checkpoint,
                    "rounds_done": checkpoint["rounds_done"] + resumed_kept["rounds_done"],
                }
            self._write_checkpoint(session_id, checkpoint)
            if connected_options is not None:
                self._write_marker(session_id, entry)

        _completed = False

        def _guarded_complete(*args, **kwargs):
            nonlocal _completed
            if _completed:
                return
            _completed = True
            if on_complete:
                on_complete(*args, **kwargs)

        async def _run():
            # Hard wall-clock timeout — saves partial results if an LLM call hangs
            # hard_timeout passed from start_research()
            try:
                result = await asyncio.wait_for(
                    self.call_research_service(
                        query, llm_endpoint, llm_model,
                        max_time=max_time,
                        progress_callback=on_progress,
                        _task_entry=entry,
                        llm_headers=llm_headers,
                        prior_report=prior_report,
                        prior_findings=prior_findings,
                        prior_urls=prior_urls,
                        prior_citations=prior_citations,
                        prior_queries=prior_queries,
                        prior_report_parts=prior_report_parts,
                        max_rounds=max_rounds,
                        search_provider=search_provider,
                        category=category,
                        extraction_timeout=extraction_timeout,
                        extraction_concurrency=extraction_concurrency,
                        checkpoint_callback=on_checkpoint,
                        effort=effort_level,
                        connected_options=connected_options,
                    ),
                    timeout=hard_timeout,
                )
                await self._maybe_blind_review(
                    entry, query=query, llm_endpoint=llm_endpoint, llm_model=llm_model,
                    report_text=result,
                )
                entry["result"] = result
                entry["status"] = "done"
                self._save_result(session_id, entry)
                # Persist to DB via callback (ensures result survives even if SSE disconnected)
                try:
                    sources = entry.get("sources", [])
                    researcher = entry.get("researcher")
                    findings = self._extract_raw_findings(researcher.findings) if researcher and researcher.findings else []
                    _guarded_complete(session_id, result, sources, findings)
                except Exception as cb_err:
                    logger.error(f"on_complete callback failed: {cb_err}")
            except asyncio.TimeoutError:
                logger.error(f"Research hard timeout ({hard_timeout}s) for session {session_id}")
                entry["status"] = "error"
                # If we have partial results, save what we have
                researcher = entry.get("researcher")
                if researcher and researcher.evolving_report:
                    entry["result"] = self._format_completed_report(
                        query, researcher.evolving_report,
                        researcher.get_stats(), hard_timeout, researcher,
                    )
                    entry["status"] = "done"
                    self._save_result(session_id, entry)
                    try:
                        sources = self._extract_sources(researcher.findings) if researcher.findings else []
                        findings = self._extract_raw_findings(researcher.findings) if researcher.findings else []
                        _guarded_complete(session_id, entry["result"], sources, findings)
                    except Exception as e:
                        logger.warning(f"on_complete callback failed in timeout branch: {e}")
                else:
                    # A reason is not a report: parking it in `result` made
                    # /api/research/result answer 200 with the failure text as
                    # if it were the report (and clear it), so the screen then
                    # asked for the real one and got a 404. It lives in
                    # `error`, which is what the stream's final event carries.
                    entry["error"] = f"Research timed out after {hard_timeout}s. The model may be too slow for deep research."
                    self._write_marker(session_id, entry)
                on_progress({"phase": "error", "message": f"Research timed out after {hard_timeout}s"})
            except asyncio.CancelledError:
                entry["status"] = "cancelled"
                raise
            except Exception as e:
                logger.error(f"Background research failed: {e}", exc_info=True)
                # Preserve partial findings if available (mirrors timeout branch)
                researcher = entry.get("researcher")
                if researcher and researcher.evolving_report:
                    _elapsed = time.time() - entry["started_at"]
                    entry["result"] = self._format_completed_report(
                        query, researcher.evolving_report,
                        researcher.get_stats(), _elapsed, researcher,
                    )
                    entry["status"] = "done"
                    self._save_result(session_id, entry)
                    try:
                        sources = self._extract_sources(researcher.findings) if researcher.findings else []
                        findings = self._extract_raw_findings(researcher.findings) if researcher.findings else []
                        _guarded_complete(session_id, entry["result"], sources, findings)
                    except Exception as cb_err:
                        logger.warning(f"on_complete callback failed in error branch: {cb_err}")
                    on_progress({"phase": "warning", "message": f"Research finished with errors — partial results saved ({_elapsed:.0f}s elapsed)"})
                else:
                    entry["error"] = str(e)
                    entry["status"] = "error"
                    self._write_marker(session_id, entry)
                    # Without this the reason never left the server: the
                    # timeout branch announced itself, this one went silent and
                    # the screen fell back to a bare "The research failed."
                    on_progress({"phase": "error", "message": str(e)})

        task = asyncio.create_task(_run())
        entry["task"] = task
        return {"session_id": session_id, "status": "running", "query": query}

    def get_status(self, session_id: str) -> Optional[dict]:
        """Get current research status for a session."""
        if session_id in self._active_tasks:
            entry = self._active_tasks[session_id]
            result = {
                "status": entry["status"],
                "progress": entry["progress"],
                "query": entry["query"],
                "started_at": entry["started_at"],
            }
            # avg_duration is a historical figure over completed reports on
            # disk; get_avg_duration() globs and JSON-parses the whole research
            # dir, so compute it at most once per active stream (memoized on the
            # entry) instead of on every ~1s SSE poll. The disk branch below
            # never used it, so it no longer pays that cost at all.
            if "_avg_duration" not in entry:
                entry["_avg_duration"] = self.get_avg_duration()
            avg = entry["_avg_duration"]
            if avg is not None:
                result["avg_duration"] = round(avg, 1)
            return result
        # Check disk for completed research (skip consumed results)
        path = _research_json_path(session_id)
        if path is None:
            return None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("consumed"):
                    return None
                out = {
                    "status": data.get("status", "done"),
                    "progress": data.get("connected_progress") or {},
                    "query": data.get("query", ""),
                    "started_at": data.get("started_at", 0),
                }
                if data.get("marker") and data.get("error"):
                    out["error"] = data["error"]
                    out["progress"] = {"phase": "error", "message": data["error"]}
                return out
            except Exception:
                pass
        return None

    def cancel_research(self, session_id: str) -> bool:
        """Cancel running research for a session."""
        if session_id not in self._active_tasks:
            return False
        entry = self._active_tasks[session_id]
        if entry["status"] != "running":
            return False
        researcher = entry.get("researcher")
        if researcher:
            researcher.cancel()
        task = entry.get("task")
        if task and not task.done():
            task.cancel()
        entry["status"] = "cancelled"
        self._write_marker(session_id, entry)
        return True

    def get_result(self, session_id: str) -> Optional[str]:
        """Get the completed research result."""
        if session_id in self._active_tasks:
            entry = self._active_tasks[session_id]
            if entry["status"] in ("done", "error", "cancelled"):
                return entry.get("result")
        # Check disk (skip consumed results)
        path = _research_json_path(session_id)
        if path is None:
            return None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("consumed"):
                    return None
                return data.get("result")
            except Exception:
                pass
        return None

    def get_blind_review(self, session_id: str) -> Optional[dict]:
        """§144's blind review of a finished run: in memory first, then the
        saved JSON, like `get_sources`. `None` when it never ran (the setting
        is off, or the report predates it) -- a recorded failure is a dict
        with `error`, and is returned as such."""
        entry = self._active_tasks.get(session_id)
        if entry is not None and isinstance(entry.get("blind_review"), dict):
            return entry["blind_review"]
        path = _research_json_path(session_id)
        if path is None or not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        review = data.get("blind_review") if isinstance(data, dict) else None
        return review if isinstance(review, dict) else None

    def get_sources(self, session_id: str) -> Optional[list]:
        """Get deduplicated source list from research findings."""
        # Check in-memory first
        if session_id in self._active_tasks:
            entry = self._active_tasks[session_id]
            if entry.get("sources"):
                return entry["sources"]
            researcher = entry.get("researcher")
            if researcher and researcher.findings:
                return self._extract_sources(researcher.findings)
        # Check disk
        path = _research_json_path(session_id)
        if path is None:
            return None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return data.get("sources")
            except Exception:
                pass
        return None

    def get_raw_findings(self, session_id: str) -> Optional[list]:
        """Get raw per-source findings for display."""
        if session_id in self._active_tasks:
            entry = self._active_tasks[session_id]
            researcher = entry.get("researcher")
            if researcher and researcher.findings:
                return self._extract_raw_findings(researcher.findings)
        # Check disk
        path = _research_json_path(session_id)
        if path is None:
            return None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                return data.get("raw_findings")
            except Exception as e:
                logger.warning(f"Failed to read raw findings for {session_id}: {e}")
        return None

    @staticmethod
    def _extract_sources(findings: list) -> list:
        """Extract deduplicated [{url, title}] from findings, filtering low-quality ones."""
        seen = set()
        sources = []
        for f in findings:
            if not isinstance(f, dict):
                continue
            url = f.get("url", "")
            title = f.get("title", "") or url
            summary = f.get("summary", "") or f.get("evidence", "")
            if url and url not in seen and not is_low_quality(summary):
                seen.add(url)
                entry = {"url": url, "title": title}
                for key in ("source_id", "app_id", "retrieval_lane", "excerpt"):
                    if key in f:
                        entry[key] = f[key]
                # What kind of site this is and whether it is an official one (src/source_authority.py).
                from src.source_authority import stamp as _stamp_authority
                _stamp_authority(entry)
                og_img = f.get("og_image", "")
                if og_img:
                    entry["image"] = og_img
                # WEB-02: duplicate/stale signals `deep_research.py::
                # _stamp_duplicate`/staleness_from_headers already stamp on
                # the finding — studio/src/adapters/research.ts::sourceFrom
                # is already wired to read them, only the passthrough was
                # missing.
                if f.get("duplicate_of"):
                    entry["duplicate_of"] = f["duplicate_of"]
                if "stale" in f:
                    entry["stale"] = bool(f["stale"])
                if f.get("age_days") is not None:
                    entry["age_days"] = f["age_days"]
                # "Look at the page": the evidence was read from a screenshot by the vision model, not extracted text.
                if f.get("from_capture"):
                    entry["from_capture"] = True
                    entry["capture_model"] = str((f.get("capture") or {}).get("model") or "")
                sources.append(entry)
        return sources

    @staticmethod
    def _attach_citation_verdicts(sources: list, researcher: Any) -> None:
        """Stamp each source dict (in place) with `citation_verdict` — the
        per-citation supported/not_supported/unverifiable outcome
        `src.research_citations.check_claims` computed for it during
        `_finalize_citations`, read from the same numbered registry
        `citation_registry` already snapshots below.

        Matched by URL, not position: `_extract_sources` dedupes/filters
        `researcher.findings` into its own order, which does not have to
        equal the registry's citation numbering — the URL is the one
        identity both share. Best-effort like every other optional field
        here (`duplicate_of`, `stale`): no registry, no checked claims, or
        no match for a source's URL all leave it without the field, never a
        guessed verdict.
        """
        registry = getattr(researcher, "citations", None) if researcher is not None else None
        checked = getattr(researcher, "citation_checked", None) if researcher is not None else None
        if not sources or registry is None or not checked:
            return
        try:
            from src.research_citations import per_source_verdicts
            verdicts_by_number = per_source_verdicts(checked)
        except Exception:  # noqa: BLE001 - never fail the save over a display extra
            return
        if not verdicts_by_number:
            return
        try:
            checks_by_number = ResearchHandler._citation_checks_by_number(checked)
        except Exception:  # noqa: BLE001 - the detail is optional, the verdict is not
            checks_by_number = {}
        for src in sources:
            url = src.get("url")
            if not url:
                continue
            number = registry.number_for(url)
            if number and number in verdicts_by_number:
                src["citation_verdict"] = verdicts_by_number[number]
                detail = checks_by_number.get(number)
                if detail:
                    src["citation_check_counts"] = detail["counts"]
                    src["citation_checks"] = detail["checks"]

    #: How many citing sentences each source keeps as readable detail. The
    #: counts always cover every one of them; only the list is capped, so a
    #: source cited forty times does not bloat the saved JSON.
    CITATION_CHECKS_PER_SOURCE = 12

    @staticmethod
    def _citation_checks_by_number(checked: list) -> dict:
        """Per numbered source: how many citing sentences checked out, did
        not, or could not be checked (`counts`), and the sentences themselves
        with the checker's own reason (`checks`, worst first, capped).

        `per_source_verdicts` reduces a source to ONE word and lets
        `supported` win over `not_supported`, which is right for a badge but
        hides a source that backs one sentence and contradicts another. The
        counts keep that visible ("partially verified" in the report view)
        and the sentence + reason are what a reader needs to judge it.
        Uses the same API words as `citation_verdict`.
        """
        from src.research_citations import (
            VERDICT_REFUTED, VERDICT_SUPPORTED, VERDICT_UNCHECKED,
            CITATION_VERDICT_NOT_SUPPORTED, CITATION_VERDICT_SUPPORTED,
            CITATION_VERDICT_UNVERIFIABLE, strip_markers,
        )
        api_word = {
            VERDICT_SUPPORTED: CITATION_VERDICT_SUPPORTED,
            VERDICT_REFUTED: CITATION_VERDICT_NOT_SUPPORTED,
            VERDICT_UNCHECKED: CITATION_VERDICT_UNVERIFIABLE,
        }
        # Worst first: what a reader most needs to see is what failed.
        order = {CITATION_VERDICT_NOT_SUPPORTED: 0, CITATION_VERDICT_UNVERIFIABLE: 1,
                 CITATION_VERDICT_SUPPORTED: 2}
        out: dict = {}
        for item in checked or []:
            number = getattr(item, "number", 0)
            verdict = api_word.get(getattr(item, "verdict", None))
            if not number or verdict is None:
                continue
            slot = out.setdefault(number, {
                "counts": {CITATION_VERDICT_SUPPORTED: 0, CITATION_VERDICT_NOT_SUPPORTED: 0,
                           CITATION_VERDICT_UNVERIFIABLE: 0},
                "checks": [],
            })
            slot["counts"][verdict] += 1
            claim = getattr(item, "claim", None)
            sentence = strip_markers(getattr(claim, "text", "") if claim is not None else "")
            layer = getattr(item, "layer", None)
            slot["checks"].append({
                "verdict": verdict,
                "sentence": sentence[:400],
                "why": str(getattr(item, "why", "") or "")[:300],
                "layer": layer if isinstance(layer, int) else None,
            })
        for slot in out.values():
            slot["checks"].sort(key=lambda c: order[c["verdict"]])
            del slot["checks"][ResearchHandler.CITATION_CHECKS_PER_SOURCE:]
        return out

    @staticmethod
    def _extract_raw_findings(findings: list) -> list:
        """Extract [{url, title, summary}] for per-source findings display, filtering junk."""
        try:
            items = []
            for f in findings:
                if not isinstance(f, dict):
                    continue
                url = f.get("url", "")
                title = f.get("title", "") or "Untitled"
                summary = f.get("summary", "")
                evidence = f.get("evidence", "")
                content = summary if summary else (evidence[:2000] if evidence else "")
                if url and content and not is_low_quality(content):
                    item = {"url": url, "title": title, "summary": content}
                    # WEB-02: same passthrough as _extract_sources above.
                    if f.get("duplicate_of"):
                        item["duplicate_of"] = f["duplicate_of"]
                    if "stale" in f:
                        item["stale"] = bool(f["stale"])
                    if f.get("age_days") is not None:
                        item["age_days"] = f["age_days"]
                    if f.get("from_capture"):
                        item["from_capture"] = True
                    items.append(item)
            return items
        except Exception as e:
            logger.warning(f"Failed to extract raw findings: {e}")
            return []

    def get_avg_duration(self) -> Optional[float]:
        """Compute average research duration from completed results on disk."""
        durations = []
        try:
            for p in RESEARCH_DATA_DIR.glob("*.json"):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if data.get("status") == "done":
                        started = data.get("started_at", 0)
                        completed = data.get("completed_at", 0)
                        if started and completed and completed > started:
                            durations.append(completed - started)
                except Exception:
                    continue
        except Exception:
            pass
        if durations:
            return sum(durations) / len(durations)
        return None

    def clear_result(self, session_id: str):
        """Mark result as consumed so it won't be re-rendered on refresh.

        Keeps the JSON on disk so visual reports can be generated later.
        """
        self._active_tasks.pop(session_id, None)
        path = _research_json_path(session_id)
        if path is None:
            return
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                data["consumed"] = True
                from core.atomic_io import atomic_write_json
                atomic_write_json(str(path), data, private=True)
            except Exception:
                pass

    async def _maybe_blind_review(self, entry: dict, *, query: str,
                                   llm_endpoint: str, llm_model: str,
                                   report_text: Optional[str] = None) -> None:
        """Run src.research_review.blind_review over the just-finished report
        and attach it to `entry["blind_review"]`, right next to
        `citation_registry` in the JSON `_save_result` writes below.

        Gated on the `research_blind_review` setting (off by default) and
        never allowed to affect the research run: any exception here is
        swallowed, exactly like `blind_review` itself never raises for a
        model/network failure.
        """
        try:
            from src.settings import get_setting
            if not get_setting("research_blind_review", False):
                return
        except Exception:
            return
        try:
            from src.research_review import blind_review, normalize_writer_self_score

            researcher = entry.get("researcher")
            if report_text is None:
                report_text = entry.get("result") or ""
            sources = (self._extract_sources(researcher.findings)
                       if researcher and researcher.findings else [])
            coverage = None
            audit = getattr(researcher, "citation_audit", None) if researcher else None
            if audit is not None:
                coverage = getattr(audit, "coverage", None)
            if coverage:
                verdicts = coverage.get("verdicts") or {}
                sources = list(sources) + [{
                    "title": "Citation verdict summary (from this run's own checking pass)",
                    "verdict": ", ".join(f"{k}={v}" for k, v in verdicts.items()),
                }]

            evidence_quality = getattr(researcher, "evidence_quality", None) if researcher else None
            writer_self_score = normalize_writer_self_score(evidence_quality)

            entry["blind_review"] = await blind_review(
                query, report_text, sources,
                owner=entry.get("owner") or None,
                writer_endpoint_url=llm_endpoint, writer_model=llm_model,
                writer_self_score=writer_self_score,
            )
        except Exception as e:  # noqa: BLE001 - never fail the research run over this
            logger.warning("[research_handler] blind review failed: %s", e)
            entry["blind_review"] = {"error": f"{type(e).__name__}: {e}"[:300]}

    def _save_result(self, session_id: str, entry: dict):
        """Persist completed research result to disk."""
        try:
            path = _research_json_path(session_id)
            if path is None:
                logger.error("Refusing to save research result for invalid session_id: %r", session_id)
                return
            # Extract and cache sources + raw findings
            sources = []
            raw_findings = []
            researcher = entry.get("researcher")
            if researcher and researcher.findings:
                sources = self._extract_sources(researcher.findings)
                raw_findings = self._extract_raw_findings(researcher.findings)
            self._attach_citation_verdicts(sources, researcher)
            entry["sources"] = sources

            report_text = entry.get("result") or entry.get("raw_report") or ""
            # Incremental refresh: splice only the redone sections into the
            # kept prior report so fresh sections stay verbatim.
            incremental_meta = None
            if entry.get("incremental_from") and entry.get("incremental_keep_report"):
                try:
                    report_text, incremental_meta = self._merge_incremental_report(
                        keep_report=entry["incremental_keep_report"],
                        new_report=report_text,
                        plan=entry.get("incremental_plan") or {},
                    )
                    entry["result"] = report_text
                    if entry.get("raw_report"):
                        entry["raw_report"] = report_text
                except Exception:
                    logger.warning(
                        "incremental merge failed for %s; saving full new report",
                        session_id, exc_info=True,
                    )

            data = {
                "query": entry["query"],
                "status": entry["status"],
                "result": report_text if report_text else entry["result"],
                "raw_report": entry.get("raw_report", "") or report_text,
                "sources": sources,
                "raw_findings": raw_findings,
                "report_language": getattr(researcher, "report_language", None) if researcher else None,
                "citation_registry": (researcher.citations.snapshot()
                    if researcher and getattr(researcher, "citations", None) is not None else None),
                "blind_review": entry.get("blind_review"),
                "stats": entry.get("stats"),
                # Why the run stopped and what it measured (per-page pruning
                # numbers, per-round saturation/confidence), when known.
                "stop_reason": getattr(researcher, "stop_reason", None) if researcher else None,
                "trace": getattr(researcher, "research_trace", None) if researcher else None,
                "category": entry.get("category"),
                "started_at": entry["started_at"],
                "completed_at": time.time(),
                # SECURITY: stamp owner so route handlers can filter by user.
                "owner": entry.get("owner", ""),
                "connected_options": entry.get("connected_options"),
                "connected_progress": entry.get("connected_progress"),
            }
            # A run resumed from a checkpoint says so and what it kept — the
            # honest record of where its findings actually came from.
            if entry.get("resumed_from"):
                data["resumed_from"] = entry["resumed_from"]
                data["resumed_kept"] = entry.get("resumed_kept")
            if entry.get("incremental_from"):
                data["incremental_from"] = entry["incremental_from"]
                data["incremental_refresh"] = incremental_meta or {
                    "redo_count": (entry.get("incremental_plan") or {}).get("redo_count"),
                    "keep_count": (entry.get("incremental_plan") or {}).get("keep_count"),
                }
            # Section ↔ source ledger for the next incremental refresh (#274).
            try:
                from src.research_incremental import build_section_ledger
                from datetime import datetime, timezone
                built_at = datetime.fromtimestamp(
                    float(data["completed_at"]), timezone.utc,
                ).replace(tzinfo=None)
                data["section_ledger"] = build_section_ledger(
                    data.get("raw_report") or data.get("result") or "",
                    sources=sources,
                    findings=raw_findings,
                    citation_registry=data.get("citation_registry"),
                    completed_at=data.get("completed_at"),
                    built_at=built_at,
                )
            except Exception:
                logger.debug("section_ledger build failed for %s", session_id, exc_info=True)
            from core.atomic_io import atomic_write_json
            atomic_write_json(str(path), data, private=True)
            logger.info(f"Research result saved to {path}")
            try:
                from src.event_bus import fire_event
                fire_event("research_completed", entry.get("owner") or None)
            except Exception:
                logger.debug("research_completed event dispatch failed", exc_info=True)
        except Exception as e:
            logger.error(f"Failed to save research result: {e}")

    def _get_session_json(self, session_id: str, *, owner: Optional[str] = None) -> Optional[dict]:
        """Load the saved research JSON for a session, if it exists."""
        path = _research_json_path(session_id)
        if path is None:
            return None
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or (owner is not None and data.get("owner", "") != owner):
                    return None
                return data
            except Exception:
                pass
        return None

    def plan_incremental_refresh(
        self,
        session_id: str,
        owner: str,
        *,
        max_age_days: int = 7,
        url_status: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """Return which sections of a saved report are stale and should be redone."""
        data = self._get_session_json(session_id, owner=owner)
        if data is None:
            raise FileNotFoundError(session_id)
        from src.research_incremental import plan_from_saved
        plan = plan_from_saved(
            data, max_age_days=max_age_days, url_status=url_status,
        )
        plan["session_id"] = session_id
        plan["status"] = data.get("status")
        return plan

    def start_incremental_refresh(
        self,
        session_id: str,
        owner: str,
        *,
        resolve_endpoint: "Callable[[Optional[str]], Any]",
        max_age_days: int = 7,
        url_status: Optional[Dict[str, Any]] = None,
        new_session_id: Optional[str] = None,
        force: bool = False,
        max_rounds: Optional[int] = None,
        effort: Optional[str] = None,
    ) -> dict:
        """Start a new research run that only redoes stale sections.

        Seeds the engine with the prior report and with prior_urls limited to
        sources still considered fresh, so those pages are not re-fetched.
        On save, redone section bodies are spliced back into the kept report.
        """
        data = self._get_session_json(session_id, owner=owner)
        if data is None:
            raise FileNotFoundError(session_id)
        if data.get("status") not in (None, "done", "completed"):
            # Interrupted markers are for resume_interrupted; refresh needs a
            # finished report with a body.
            if not (data.get("result") or data.get("raw_report")):
                raise FileNotFoundError(session_id)

        from src.research_incremental import plan_from_saved, split_sections
        plan = plan_from_saved(
            data, max_age_days=max_age_days, url_status=url_status,
        )
        if plan.get("noop") and not force:
            return {
                "session_id": session_id,
                "status": "noop",
                "query": plan.get("query") or data.get("query") or "",
                "incremental": True,
                "plan": {
                    "redo_count": 0,
                    "keep_count": plan.get("keep_count") or 0,
                    "section_count": plan.get("section_count") or 0,
                    "noop": True,
                    "max_age_days": plan.get("max_age_days"),
                },
            }

        keep_report = data.get("raw_report") or data.get("result") or ""
        if force and plan.get("noop"):
            # Force a full refresh: mark every section as redo.
            sections = split_sections(keep_report)
            plan = {
                **plan,
                "noop": False,
                "redo": [
                    {"id": s["id"], "title": s["title"], "stale": True, "fresh": False}
                    for s in sections
                ],
                "keep": [],
                "redo_count": len(sections),
                "keep_count": 0,
                "complete_refresh": True,
            }
            from src.research_incremental import refresh_query
            plan["refresh_query"] = refresh_query(plan.get("query") or data.get("query") or "", plan)

        llm_endpoint, llm_model, llm_headers = resolve_endpoint(data.get("model") or None)

        # Fresh sources stay in prior_urls (skipped); stale ones are omitted
        # so the engine may re-fetch them for the redone sections.
        keep_ids = {
            str(s.get("id"))
            for s in (plan.get("keep") or [])
            if isinstance(s, dict) and s.get("id")
        }
        ledger_sections = (plan.get("ledger") or {}).get("sections") or []
        fresh_urls: set = set()
        stale_urls: set = set()
        for sec in ledger_sections:
            if not isinstance(sec, dict):
                continue
            bucket = fresh_urls if sec.get("id") in keep_ids else stale_urls
            for src in sec.get("sources") or []:
                if isinstance(src, dict) and src.get("url"):
                    bucket.add(str(src["url"]).strip())
        # A URL cited in both a fresh and a stale section must be re-checked.
        prior_urls = {u for u in fresh_urls if u and u not in stale_urls}

        findings = data.get("raw_findings") if isinstance(data.get("raw_findings"), list) else []
        prior_findings = [f for f in findings if isinstance(f, dict)]
        prior_citations = data.get("citation_registry")
        if not isinstance(prior_citations, dict):
            prior_citations = None

        target = new_session_id or f"rp-{uuid.uuid4().hex[:12]}"
        effective_rounds = _bounded_int(
            max_rounds if max_rounds is not None else data.get("max_rounds"),
            default=20, minimum=1, maximum=20,
        )
        # Smaller budget when only a few sections need work.
        if plan.get("redo_count") and plan.get("section_count"):
            ratio = max(1, int(plan["redo_count"])) / max(1, int(plan["section_count"]))
            effective_rounds = max(1, min(20, int(round(effective_rounds * max(0.35, ratio)))))

        self.start_research(
            session_id=target,
            query=plan.get("refresh_query") or data.get("query") or "",
            llm_endpoint=llm_endpoint,
            llm_model=llm_model,
            llm_headers=llm_headers,
            max_rounds=effective_rounds,
            category=data.get("category") or None,
            owner=owner,
            prior_report=keep_report,
            prior_findings=prior_findings,
            prior_urls=prior_urls,
            prior_citations=prior_citations,
            effort=effort or data.get("effort") or None,
            connected_options=data.get("connected_options"),
        )
        entry = self._active_tasks.get(target) or {}
        entry["incremental_from"] = session_id
        entry["incremental_plan"] = {
            "redo_count": plan.get("redo_count"),
            "keep_count": plan.get("keep_count"),
            "section_count": plan.get("section_count"),
            "max_age_days": plan.get("max_age_days"),
            "redo": plan.get("redo") or [],
            "keep": plan.get("keep") or [],
            "complete_refresh": plan.get("complete_refresh"),
        }
        entry["incremental_keep_report"] = keep_report
        self._active_tasks[target] = entry
        return {
            "session_id": target,
            "status": "running",
            "query": entry.get("query") or plan.get("refresh_query") or "",
            "incremental": True,
            "incremental_from": session_id,
            "plan": entry["incremental_plan"],
            "prior_urls_kept": len(prior_urls),
            "stale_urls": len(stale_urls),
        }

    @staticmethod
    def _merge_incremental_report(
        *,
        keep_report: str,
        new_report: str,
        plan: dict,
    ) -> tuple:
        """Replace only redone section bodies; return (merged, meta)."""
        from src.research_incremental import merge_updated_sections, split_sections
        redo_titles = {
            str(s.get("title") or "").strip().lower()
            for s in (plan.get("redo") or [])
            if isinstance(s, dict) and s.get("title")
        }
        if not redo_titles:
            return keep_report, {
                "merged": False,
                "updated_sections": [],
                "reason": "no_redo_titles",
            }
        old_sections = split_sections(keep_report)
        new_by_title = {
            str(s.get("title") or "").strip().lower(): s
            for s in split_sections(new_report)
        }
        updates: Dict[str, str] = {}
        updated_titles: list = []
        for sec in old_sections:
            key = str(sec.get("title") or "").strip().lower()
            if key not in redo_titles:
                continue
            replacement = new_by_title.get(key)
            if not replacement:
                continue
            updates[sec["id"]] = replacement.get("body") or ""
            updated_titles.append(sec.get("title"))
        if not updates:
            # Complete refresh or heading rewrite: keep the new report as-is.
            if plan.get("complete_refresh"):
                return new_report, {
                    "merged": False,
                    "updated_sections": list(redo_titles),
                    "reason": "complete_refresh_unmatched",
                }
            return keep_report, {
                "merged": False,
                "updated_sections": [],
                "reason": "no_title_matches",
            }
        merged = merge_updated_sections(
            keep_report, updates, updated_ids=list(updates.keys()),
        )
        return merged, {
            "merged": True,
            "updated_sections": updated_titles,
            "updated_count": len(updated_titles),
            "kept_count": max(0, len(old_sections) - len(updated_titles)),
        }

    def get_report_html(self, session_id: str) -> Optional[str]:
        """Generate the visual HTML report for a session (always fresh from JSON)."""
        json_path = _research_json_path(session_id)
        if json_path is None:
            return None
        if not json_path.exists():
            logger.warning(f"No JSON found for visual report: {json_path}")
            return None

        try:
            from src.visual_report import generate_visual_report

            data = json.loads(json_path.read_text(encoding="utf-8"))
            report_md = data.get("raw_report") or data.get("result", "")
            html_content = generate_visual_report(
                question=data.get("query", ""),
                report_markdown=report_md,
                sources=data.get("sources"),
                stats=data.get("stats"),
                category=data.get("category"),
                session_id=session_id,
                hidden_images=data.get("hidden_images") or [],
            )
            logger.info(f"Visual report generated for {session_id}")
            # A finished podcast of this report gets a player at the end.
            try:
                from src.research_podcast import inject_report_audio
                html_content = inject_report_audio(html_content, session_id, data)
            except Exception:
                logger.debug("podcast player injection failed", exc_info=True)
            return html_content
        except Exception as e:
            logger.error(f"Failed to generate visual report: {e}")
            return None

    def hide_image(self, session_id: str, image_url: str) -> bool:
        """Add image_url to the persisted hidden_images list for a research."""
        path = _research_json_path(session_id)
        if path is None:
            return False
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            hidden = data.get("hidden_images") or []
            if image_url not in hidden:
                hidden.append(image_url)
                data["hidden_images"] = hidden
                path.write_text(json.dumps(data), encoding="utf-8")
                logger.info(f"Hid image {image_url[:80]} for research {session_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to hide image: {e}")
            return False

    def unhide_all_images(self, session_id: str) -> bool:
        """Clear the hidden_images list for a research."""
        path = _research_json_path(session_id)
        if path is None:
            return False
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["hidden_images"] = []
            path.write_text(json.dumps(data), encoding="utf-8")
            logger.info(f"Cleared hidden_images for research {session_id}")
            return True
        except Exception as e:
            logger.error(f"Failed to unhide images: {e}")
            return False

    @staticmethod
    def _probe_plan(endpoint: str) -> tuple:
        """(seconds to wait, is the model being loaded locally?).

        A local model that is not resident is READ OFF DISK before it can
        answer anything: 29 GB of weights do not reach VRAM inside the 15s
        this used to allow, so "the model is loading" surfaced as "the
        research failed" before round one (08-09-2026, qwen3.8:27b-q8_0 —
        13-17s to load, probe budget 15s). The chat never had that problem
        because it does not race the load, it waits (LLMConfig.STREAM_TIMEOUT);
        the pre-flight now waits the same way. A remote endpoint loads nothing,
        so there a silent call still means a dead endpoint — short budget.
        """
        from src.llm_core import LLMConfig
        from src.settings import get_setting
        try:
            from src.model_context import is_local_endpoint
            local = bool(is_local_endpoint(endpoint))
        except Exception:
            local = False
        default = int(LLMConfig.STREAM_TIMEOUT) if local else 60
        budget = _bounded_int(
            get_setting("research_model_load_timeout_seconds", default),
            default=default,
            minimum=15,
            maximum=7200,
        )
        return budget, local

    @staticmethod
    async def _probe_endpoint(endpoint: str, model: str, headers: dict = None,
                              progress_callback=None, owner: str = ""):
        """Load the model and wait until it answers — research starts after.

        This is a load, not a race: see `_probe_plan` for why the budget is
        the chat's and not a fixed 15s. And before the load, the admission
        gate: if the model does not fit next to what is resident, the person
        picks what to unload and the load waits for that (OBJ-1).
        """
        from src.llm_core import llm_call_async
        budget, local = ResearchHandler._probe_plan(endpoint)
        if local:
            from src.vram_admission import admit
            # Raises AdmissionCancelled when nobody makes room: that surfaces
            # as the run's error, with the reason, instead of a spilled load.
            await admit(endpoint, model, owner=owner, on_progress=progress_callback)
        if progress_callback:
            # The screen says "loading the model" for as long as this takes,
            # instead of a spinner that gives up.
            progress_callback({
                "phase": "loading_model" if local else "probing",
                "model": model,
            })
        started = time.time()
        try:
            logger.info(
                f"{'Loading' if local else 'Probing'} {model} at {endpoint} "
                f"(budget={budget}s, has_auth={bool(headers and 'Authorization' in (headers or {}))})"
            )
            await llm_call_async(
                url=endpoint,
                model=model,
                messages=[{"role": "user", "content": "hi"}],
                temperature=0,
                max_tokens=5,
                headers=headers,
                timeout=budget,
                max_retries=1,
            )
            logger.info(f"Model ready: {model} ({time.time() - started:.1f}s)")
        except Exception as e:
            logger.error(f"Probe failed for {model} after {time.time() - started:.1f}s: {e}")
            raise RuntimeError(_format_probe_failure(model, e)) from e

    @staticmethod
    async def _ensure_search_backend(search_provider, progress_callback=None) -> None:
        """Start the self-hosted search backend if it is down, and wait for it.

        Never raises: a run whose backend refuses to come up still has the
        fallback chain, and a thinner report beats no report. What it must not
        do is spend four minutes searching against a service nobody started.
        """
        try:
            from services.search.appliance import ensure_backend
            from src.settings import get_setting
            provider = (search_provider or get_setting("search_provider", "searxng") or "").strip()
            if not provider or provider == "disabled":
                return
            ready, reason = await ensure_backend(provider, on_progress=progress_callback)
            if not ready and reason:
                logger.warning(f"Search backend not ready: {reason}")
                if progress_callback:
                    progress_callback({"phase": "warning", "message": reason})
        except Exception as e:
            logger.warning(f"Search backend preflight failed: {e}")

    async def call_research_service(
        self,
        query: str,
        llm_endpoint: str,
        llm_model: str,
        max_time: int = 300,
        progress_callback=None,
        _task_entry: dict = None,
        llm_headers: dict = None,
        prior_report: str = "",
        prior_findings: list = None,
        prior_urls: set = None,
        max_rounds: int = 20,
        search_provider: str = None,
        category: str = None,
        extraction_timeout: int = None,
        extraction_concurrency: int = None,
        prior_citations: dict = None,
        prior_queries: set = None,
        prior_report_parts: list = None,
        checkpoint_callback=None,
        effort: str = None,
        connected_options: dict = None,
    ) -> str:
        """
        Run iterative deep research using the LLM-in-the-loop DeepResearcher.

        Args:
            query: Research question
            llm_endpoint: LLM endpoint URL for chat completions
            llm_model: Model name/ID
            max_time: Maximum research time in seconds (default 5 minutes)
            _task_entry: Internal - registry entry to store researcher ref
            prior_report: Previous report to continue from.
            prior_findings: Previous findings to build on.
            prior_urls: URLs already visited (won't re-fetch).

        Returns:
            Formatted research report with expandable section and summary
        """
        if prior_citations is not None:
            # Validate before a provider probe and outside the fallback handler:
            # corrupted saved numbering is not permission to start over.
            from src.research_citations import SourceRegistry
            SourceRegistry.restore(prior_citations)
        is_continuation = bool(prior_report)
        logger.info(f"{'Continuing' if is_continuation else 'Starting'} IterResearch Deep Research")
        logger.info(f"Query: {query}")
        logger.info(f"LLM: {llm_endpoint} / {llm_model}")
        logger.info(f"Max time: {max_time}s")
        if is_continuation:
            logger.info(f"Prior: {len(prior_findings or [])} findings, {len(prior_urls or set())} URLs")

        # Load the model (and wait for it) before committing to a long run
        await self._probe_endpoint(llm_endpoint, llm_model, llm_headers, progress_callback,
                                   owner=str((_task_entry or {}).get("owner") or ""))
        # …and do the same for the search backend. A run that plans, searches
        # seven times and reads nothing because its own SearXNG container was
        # down is not a search failure, it is a dependency nobody started.
        if connected_options is None:
            await self._ensure_search_backend(search_provider, progress_callback)

        try:
            from src.deep_research import DeepResearcher
            researcher_class = DeepResearcher
            researcher_options = {}
            if connected_options is not None:
                from src.connected_research import ConnectedResearcher
                researcher_class = ConnectedResearcher
                researcher_options = connected_options

            from src.settings import get_setting
            _max_report_tokens = int(get_setting("research_max_tokens", 16384))
            _extraction_timeout = _bounded_int(
                extraction_timeout if extraction_timeout is not None else get_setting("research_extraction_timeout_seconds", 90),
                default=90,
                minimum=15,
                maximum=3600,
            )
            _extraction_concurrency = _bounded_int(
                extraction_concurrency if extraction_concurrency is not None else get_setting("research_extraction_concurrency", 3),
                default=3,
                minimum=1,
                maximum=12,
            )
            _planning_timeout = _bounded_int(
                get_setting("research_planning_timeout_seconds", _extraction_timeout),
                default=_extraction_timeout,
                minimum=15,
                maximum=3600,
            )
            _query_timeout = _bounded_int(
                get_setting("research_query_timeout_seconds", _extraction_timeout),
                default=_extraction_timeout,
                minimum=15,
                maximum=3600,
            )
            _research_perspectives = bool(get_setting("research_perspectives", False))
            _research_perspectives_max = _bounded_int(
                get_setting("research_perspectives_max", 3),
                default=3,
                minimum=2,
                maximum=6,
            )

            _prune_pages = bool(get_setting("research_prune_pages", True))
            _prune_max_chars = _bounded_int(
                get_setting("research_prune_max_chars", 6000), default=6000, minimum=500, maximum=60000)
            try:
                _prune_threshold = min(1.0, max(0.0, float(get_setting("research_prune_threshold", 0.48))))
            except (TypeError, ValueError):
                _prune_threshold = 0.48
            _look_at_pages = bool(get_setting("research_look_at_pages", True))
            _look_min_chars = _bounded_int(
                get_setting("research_look_min_chars", 600), default=600, minimum=50, maximum=20000)
            _look_strips_page = _bounded_int(
                get_setting("research_look_max_strips_per_page", 4), default=4, minimum=1, maximum=40)
            _look_strips_run = _bounded_int(
                get_setting("research_look_max_strips_per_run", 16), default=16, minimum=0, maximum=400)
            _look_pages_run = _bounded_int(
                get_setting("research_look_max_pages_per_run", 8), default=8, minimum=0, maximum=100)
            _saturation_stop = bool(get_setting("research_saturation_stop", True))
            _saturation_min_new = _bounded_int(
                get_setting("research_saturation_min_new_facts", 2), default=2, minimum=0, maximum=50)
            _saturation_patience = _bounded_int(
                get_setting("research_saturation_patience", 1), default=1, minimum=1, maximum=10)
            try:
                _confidence_stop = min(1.0, max(0.0, float(get_setting("research_confidence_stop", 0.7))))
            except (TypeError, ValueError):
                _confidence_stop = 0.7

            researcher = researcher_class(
                **researcher_options,
                llm_endpoint=llm_endpoint,
                llm_model=llm_model,
                llm_headers=llm_headers,
                max_rounds=max_rounds,
                min_rounds=max(2, max_rounds - 2),
                max_time=max_time,
                max_report_tokens=_max_report_tokens,
                extraction_timeout=_extraction_timeout,
                planning_timeout=_planning_timeout,
                query_timeout=_query_timeout,
                extraction_concurrency=_extraction_concurrency,
                progress_callback=progress_callback,
                checkpoint_callback=checkpoint_callback,
                search_provider=search_provider,
                category=category,
                owner=str((_task_entry or {}).get("owner") or ""),
                research_perspectives=_research_perspectives,
                research_perspectives_max=_research_perspectives_max,
                effort=effort,
                prune_pages=_prune_pages,
                prune_max_chars=_prune_max_chars,
                prune_threshold=_prune_threshold,
                saturation_stop=_saturation_stop,
                saturation_min_new_facts=_saturation_min_new,
                saturation_patience=_saturation_patience,
                confidence_stop=_confidence_stop,
                look_at_pages=_look_at_pages,
                look_min_chars=_look_min_chars,
                look_max_strips_per_page=_look_strips_page,
                look_max_strips_per_run=_look_strips_run,
                look_max_pages_per_run=_look_pages_run,
            )
            if _task_entry is not None:
                _task_entry["researcher"] = researcher

            start_time = time.time()
            report = await researcher.research(
                query,
                prior_report=prior_report,
                prior_findings=prior_findings,
                prior_urls=prior_urls,
                prior_citations=prior_citations,
                prior_queries=prior_queries,
                prior_report_parts=prior_report_parts,
            )
            elapsed = time.time() - start_time

            stats = researcher.get_stats()
            logger.info("IterResearch completed successfully")
            for key, value in stats.items():
                logger.info(f"  {key}: {value}")

            # Store raw report and stats for visual report generation
            if _task_entry is not None:
                _task_entry["raw_report"] = strip_thinking(report)
                _task_entry["stats"] = stats

            return self._format_completed_report(query, report, stats, elapsed, researcher)

        except Exception as e:
            from src.deep_research import ResearchFailed
            if isinstance(e, ResearchFailed):
                # An empty run that already knows why. Dressing it as a
                # "Research Failed" document and returning it as the report
                # is how 0 queries / 0 URLs got logged "completed
                # successfully" (08-09-2026). It goes up as the run's error,
                # and the screen shows the reason.
                logger.error(f"DeepResearcher gathered nothing: {e.reason}"
                             + (f" — causes: {'; '.join(e.causes[:4])}" if e.causes else ""))
                raise
            logger.error(f"DeepResearcher failed: {e}", exc_info=True)
            if connected_options is not None:
                raise  # A private-data run must never fall back to a web query.
            return await self._fallback_research(query, llm_endpoint, llm_model, max_time, str(e))

    async def _fallback_research(
        self, query: str, llm_endpoint: str, llm_model: str,
        max_time: int, primary_error: str,
    ) -> str:
        """Fall back to legacy engine, then to basic web search."""
        # Try legacy orchestrator
        if self._legacy_engine:
            try:
                logger.info("Falling back to legacy ResearchOrchestrator...")
                loop = asyncio.get_running_loop()
                result = await loop.run_in_executor(
                    None, self._legacy_engine.start_research, query, max_time
                )
                stats = self._get_legacy_stats()
                elapsed = float(stats.get("Duration", "0").rstrip("s") or 0)
                return self._format_research_report(query, result, stats, elapsed)
            except Exception as e:
                logger.error(f"Legacy engine also failed: {e}")

        # Fall back to basic web search
        return await asyncio.to_thread(self._handle_research_failure, query, primary_error)

    def _get_legacy_stats(self) -> dict:
        """Get statistics from the legacy research engine."""
        if not self._legacy_engine:
            return {}
        try:
            tracker = self._legacy_engine.progress_tracker
            return {
                "Findings": len(self._legacy_engine.findings),
                "Sources": len(self._legacy_engine.source_reports),
                "Searches": tracker.counters['searches_executed'],
                "URLs": tracker.counters['urls_processed'],
            }
        except Exception:
            return {}

    def _format_completed_report(self, query, report, stats, elapsed, researcher):
        """Presentation seam; service reports also include the source appendix."""
        if getattr(researcher, "connected_plan", None) is not None:
            return strip_thinking(report)
        return self._format_research_report(query, report, stats, elapsed)

    def _format_research_report(
        self, query: str, full_report: str, stats: dict, elapsed: float,
    ) -> str:
        """Format research report (markdown only — sources/findings handled by frontend)."""
        full_report = strip_thinking(full_report)
        summary_lines = [
            f"**Duration:** {elapsed:.1f}s",
            f"**Rounds:** {stats.get('Rounds', stats.get('Findings', '?'))}",
            f"**Queries:** {stats.get('Queries', stats.get('Searches', '?'))}",
            f"**URLs Analyzed:** {stats.get('URLs', '?')}",
        ]
        for key in ('Citations', 'Claims cited', 'Pruned', 'Confidence', 'Stopped'):
            if stats.get(key) is not None:
                summary_lines.append(f"**{key}:** {stats[key]}")
        summary_text = " | ".join(summary_lines)

        formatted = f"""---

## Research Summary

{summary_text}

---

{full_report}
"""
        return formatted

    def _format_error_response(self, error_msg: str, query: str) -> str:
        """Format error response in a user-friendly way."""
        return f"""## Research Engine Unavailable

**Query:** {query}

**Error:** {error_msg}

**Please check:**
1. LLM endpoint is reachable
2. SearXNG is running at the configured instance
3. Application logs for detailed error information

**Troubleshooting:**
- Test basic search: Try the web search toggle first
- Check search config: `/api/search/config`
- Review logs for initialization errors
"""

    def _handle_research_failure(self, query: str, error: str) -> str:
        """Handle research failure with fallback to basic search."""
        try:
            logger.info("Attempting fallback to basic web search...")
            from src.search import comprehensive_web_search

            search_result = comprehensive_web_search(query)

            return f"""## Research Failed - Basic Search Fallback

**Query:** {query}

**Error:** {error}

**Note:** The deep research engine encountered an error. Here are basic search results instead:

---

### Basic Web Search Results

{search_result}

---

**To fix deep research:**
1. Check that your LLM endpoint and search provider are properly configured
2. Verify network connectivity
3. Review application logs for detailed error information

Try the web search toggle for simpler queries, or fix the research engine for comprehensive analysis.
"""

        except Exception as e2:
            logger.error(f"Fallback search also failed: {e2}", exc_info=True)
            return f"""## Complete Research Failure

**Primary Error:** {error}
**Fallback Error:** {str(e2)}

**Please check:**
1. Search provider configuration in Settings -> Search Settings
2. Network connectivity to search APIs
3. Application logs for detailed error information
4. That SearXNG is running (if using SearXNG)

**Debug Info:**
- Search config endpoint: `/api/search/config`
- Test basic search toggle with a simple query first
"""
