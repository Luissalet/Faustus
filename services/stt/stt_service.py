# services/stt/stt_service.py
"""Multi-provider Speech-to-Text service — dispatches to local Whisper, OpenAI-compatible API, or browser."""

import io
import logging
import re
import httpx
import tempfile
import time
import threading
from pathlib import Path
from typing import Optional, Dict, Any, List

from src import stt_cleanup

logger = logging.getLogger(__name__)


class STTService:
    """Multi-provider STT service.

    Reads provider config from data/settings.json on each call.
    Providers:
      "disabled"        — no STT
      "browser"         — client-side Web Speech API (no server transcription)
      "local"           — faster-whisper on CPU/GPU
      "parakeet"        — optional Parakeet V3 INT8 on CPU, automatic language
      "endpoint:<id>"   — OpenAI-compatible /audio/transcriptions via ModelEndpoint
    """

    def __init__(self):
        self._whisper_model = None  # lazy-init
        self._whisper_name = None
        self._model_lock = threading.RLock()

    # ── Settings ──

    def _load_settings(self) -> dict:
        from src.settings import load_settings
        saved = load_settings()
        return {
            "stt_enabled": saved.get("stt_enabled", False),
            "stt_provider": saved.get("stt_provider", "disabled"),
            "stt_model": saved.get("stt_model", "base"),
            "stt_language": saved.get("stt_language", ""),
            "stt_device": saved.get("stt_device", "auto"),
            "stt_command_template": saved.get("stt_command_template", ""),
            "voice_stop_phrases": saved.get("voice_stop_phrases", []),
        }

    @property
    def available(self) -> bool:
        settings = self._load_settings()
        if settings.get("stt_enabled") is False:
            return False
        provider = settings["stt_provider"]
        if provider == "disabled":
            return False
        if provider == "browser":
            return True  # handled client-side
        if provider == "local":
            return self._get_whisper() is not None
        if provider == "parakeet":
            from .parakeet_stt import installed
            return installed()
        if provider == "command":
            return bool(settings.get("stt_command_template", "").strip())
        if isinstance(provider, str) and provider.startswith("endpoint:"):
            return True  # assume reachable
        return False

    # ── Local Whisper ──

    def _get_whisper(self):
        with self._model_lock:
            return self._load_whisper()

    def _load_whisper(self):
        settings = self._load_settings()
        model_size = settings.get("stt_model", "base")
        requested_device = settings.get("stt_device", "auto")
        model_key = (model_size, requested_device)
        if self._whisper_model is None or self._whisper_name != model_key:
            self._whisper_model = None
            try:
                from faster_whisper import WhisperModel
            except ImportError:
                logger.warning("faster-whisper not installed. Install with: pip install faster-whisper")
                return None
            try:
                settings = self._load_settings()
                model_size = settings.get("stt_model", "base")
                # faster-whisper runs on CTranslate2, not torch. torch is only
                # used (optionally) to detect a CUDA device for acceleration —
                # if it's missing or unusable we just run on CPU. Keeping this
                # probe separate (and tolerant of any failure, e.g. a broken
                # CUDA/torch install that raises OSError on import) means a
                # torch-less or torch-broken machine still does CPU
                # transcription instead of failing with a misleading
                # "faster-whisper not installed" error.
                try:
                    import torch
                    use_cuda = torch.cuda.is_available()
                except Exception:
                    use_cuda = False
                device = "cuda" if use_cuda else "cpu"
                if requested_device in ("cpu", "cuda"):
                    device = requested_device
                compute_type = "float16" if device == "cuda" else "int8"
                self._whisper_model = WhisperModel(model_size, device=device, compute_type=compute_type)
                self._whisper_name = model_key
                logger.info(f"faster-whisper model '{model_size}' loaded on {device}")
            except Exception as e:
                logger.error(f"Failed to load whisper model: {e}")
                return None
        return self._whisper_model

    def _raw_segments_local(self, audio_bytes: bytes, language: str = "", metadata: Optional[dict] = None) -> Optional[List[Dict[str, Any]]]:
        """Local faster-whisper transcription, UNCLEANED: the raw per-segment
        ``{"start", "end", "text"}`` list straight out of the model. Cleanup
        (src/stt_cleanup.py) is applied by the callers below, in one place,
        so every local-STT caller — chat dictation and the meeting-notes
        pipeline alike — sees the same post-processed output."""
        from src import family_services
        try:
            shared = family_services.transcribe_bytes(audio_bytes, language=language,
                model=self._load_settings().get("stt_model", "base"))
            if shared.get("ok"):
                if metadata is not None:
                    metadata["language"] = shared.get("language") or language
                    metadata["stt_source"] = "family"
                    metadata["stt_owner"] = shared.get("via") or ""
                return [{"start": s.get("start_s", 0), "end": s.get("end_s", 0), "text": s.get("text", "")} for s in shared.get("segments", [])]
        except Exception:
            logger.debug("Family STT unavailable; using Faustus's local backend", exc_info=True)
        model = self._get_whisper()
        if not model:
            return None
        tmp_path = None
        try:
            # Write to temp file (faster-whisper needs a file path or file-like)
            with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = tmp.name

            # Conversation, not dictation of a lecture: greedy decoding is
            # several times faster than the 5-beam default and just as good
            # on short utterances; the VAD trims the silence around them
            # (and reduces the "You"/"Thank you" a Whisper model hallucinates
            # on pure silence — src/stt_cleanup.py catches what still gets
            # through). No context carried between calls — one bad turn must
            # not colour the next.
            kwargs = {"beam_size": 1, "condition_on_previous_text": False}
            if language:
                kwargs["language"] = language

            def decode(options):
                try:
                    segments, info = model.transcribe(tmp_path, vad_filter=True, **options)
                    raw = [{"start": seg.start, "end": seg.end, "text": seg.text.strip()} for seg in segments]
                except Exception as vad_error:  # noqa: BLE001 — VAD is optional on some installs
                    logger.warning("Local STT: VAD unavailable (%s); transcribing without it", vad_error)
                    segments, info = model.transcribe(tmp_path, **options)
                    raw = [{"start": seg.start, "end": seg.end, "text": seg.text.strip()} for seg in segments]
                return raw, info

            started = time.perf_counter()
            raw, info = decode(kwargs)
            detected_language, detection_probability = info.language, info.language_probability
            hint = str((metadata or {}).get("language_hint") or "").split("-")[0].lower()
            words = re.findall(r"\w+", " ".join(segment["text"] for segment in raw))
            # A short sound cannot reliably identify its language. Prefer the
            # conversation's recent language only for uncertain short audio;
            # clear language switches and explicit choices still win.
            if not language and hint in ("es", "en") and hint != info.language and \
                    info.language_probability < 0.8 and 0 < len(words) <= 2:
                try:
                    retry, retry_info = decode({**kwargs, "language": hint})
                    if any(segment["text"] for segment in retry):
                        raw, info = retry, retry_info
                        metadata["language_hint_used"] = hint
                except Exception:
                    logger.debug("Local STT: contextual language retry unavailable", exc_info=True)
            logger.info("Local STT took %.2fs", time.perf_counter() - started)
            if metadata is not None:
                metadata["language"] = info.language
                metadata["language_detected"] = detected_language
                metadata["language_probability"] = detection_probability

            char_count = sum(len(s["text"]) for s in raw)
            logger.info(f"Local STT: {char_count} chars, lang={info.language}, prob={info.language_probability:.2f}")
            return raw
        except Exception as e:
            logger.error(f"Local STT transcription failed: {e}", exc_info=True)
            return None
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)

    def _transcribe_local(self, audio_bytes: bytes, language: str = "", metadata: Optional[dict] = None,
                          *, include_raw: bool = False) -> Optional[str]:
        raw = self._raw_segments_local(audio_bytes, language, metadata)
        if raw is None:
            return None
        return self._clean_segment_text(raw, metadata, include_raw=include_raw)

    # ── API endpoint ──

    def _transcribe_api(self, audio_bytes: bytes, endpoint_id: str, model: str, language: str = "") -> Optional[str]:
        from src.database import SessionLocal, ModelEndpoint

        db = SessionLocal()
        try:
            ep = db.query(ModelEndpoint).filter(ModelEndpoint.id == endpoint_id).first()
            if not ep:
                logger.error(f"STT endpoint {endpoint_id} not found")
                return None
            base_url = ep.base_url.rstrip("/")
            api_key = ep.api_key
        finally:
            db.close()

        url = base_url + "/audio/transcriptions"
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        files = {"file": ("audio.webm", io.BytesIO(audio_bytes), "audio/webm")}
        data = {"model": model or "whisper-1"}
        if language:
            data["language"] = language

        try:
            # SEC-04: same shared gate the reranker/compaction/embedding
            # lanes already ask before an outbound call (src/privacy_policy.py).
            from src.privacy_policy import assert_outbound
            assert_outbound("stt", base_url)
            r = httpx.post(url, headers=headers, files=files, data=data, timeout=60)
            r.raise_for_status()
            result = r.json()
            text = result.get("text", "")
            logger.info(f"API STT: {len(text)} chars from {base_url}")
            return text
        except Exception as e:
            logger.error(f"API STT transcription failed: {e}")
            return None

    # ── Public interface ──

    def try_shared_dictation(
        self, audio_bytes: bytes, *, mime_type: str, language: str, owner, project: str, metadata: dict
    ) -> Optional[str]:
        """Try the dictation owner's recognizer for the local provider. None asks the caller to use its usual STT."""
        settings = self._load_settings()
        if settings.get("stt_enabled") is False or settings.get("stt_provider") != "local":
            return None
        if not 0 < len(audio_bytes) <= 12 * 1024 * 1024 or not mime_type:
            return None

        import base64
        from src import family_services
        from src.dictation_vocabulary import recognition_vocabulary

        try:
            result = family_services.dictation("speech_transcribe", {
                "audio": {"mime_type": mime_type, "data_base64": base64.b64encode(audio_bytes).decode("ascii")},
                "language": language or settings.get("stt_language") or "auto",
                "vocabulary": recognition_vocabulary(owner, project),
                "fallback": False,
                "timeout_s": 6,
            }, owner=owner, timeout_s=8)
        except Exception:
            return None
        if not result or not isinstance(result.get("text"), str) or not isinstance(result.get("language"), str):
            return None

        raw = result["text"]
        metadata.update(language=result["language"], stt_source="dictation", raw_text=raw)
        return self._clean_flat_text(raw, metadata)

    def transcribe(self, audio_bytes: bytes, *, expected_provider: str = "", language_override: str = "",
                   metadata: Optional[dict] = None, include_raw: bool = False) -> Optional[str]:
        """Return the transcript and optionally preserve the recognizer text in metadata."""
        settings = self._load_settings()
        if expected_provider and settings.get("stt_provider") != expected_provider:
            raise ValueError("Speech provider changed before transcription")
        if settings.get("stt_enabled") is False:
            return None
        provider = settings["stt_provider"]
        model = settings["stt_model"]
        language = settings.get("stt_language", "")
        if language_override:
            language = "" if language_override == "auto" else language_override.split("-")[0]
        if language and metadata is not None:
            metadata.setdefault("language", language)

        if provider in ("disabled", "browser"):
            return None

        if provider == "local":
            return self._transcribe_local(audio_bytes, language, metadata, include_raw=include_raw)
        elif provider == "parakeet":
            from .parakeet_stt import transcribe_segments
            raw = transcribe_segments(audio_bytes, metadata)
            return self._clean_segment_text(raw, metadata, include_raw=include_raw)
        elif provider == "command":
            from .command_stt import transcribe_command
            template = settings.get("stt_command_template", "")
            text = transcribe_command(audio_bytes, template, language)
            return self._clean_flat_text(text, metadata, include_raw=include_raw)
        elif isinstance(provider, str) and provider.startswith("endpoint:"):
            endpoint_id = provider.split(":", 1)[1]
            text = self._transcribe_api(audio_bytes, endpoint_id, model, language)
            return self._clean_flat_text(text, metadata, include_raw=include_raw)
        else:
            logger.error(f"Unknown STT provider: {provider}")
            return None

    # ── Cleanup (src/stt_cleanup.py) — the single choke point every
    # provider's raw output passes through before it leaves this service ──

    def _hotkey_phrases(self, settings: Optional[dict] = None) -> List[str]:
        settings = settings or self._load_settings()
        phrases = settings.get("voice_stop_phrases") or []
        return [p for p in phrases if isinstance(p, str) and p.strip()]

    def _clean(self, segments: List[Dict[str, Any]]):
        return stt_cleanup.clean_segments(segments, hotkey_phrases=self._hotkey_phrases())

    def _clean_segment_text(self, raw: List[Dict[str, Any]], metadata: Optional[dict], *, include_raw: bool) -> str:
        cleaned, stats = self._clean(raw)
        if metadata is not None:
            metadata["cleanup_stats"] = stats
            if include_raw:
                metadata["raw_text"] = stt_cleanup.segments_to_text(raw)
        return stt_cleanup.segments_to_text(cleaned)

    def _clean_flat_text(self, text: Optional[str], metadata: Optional[dict],
                         *, include_raw: bool = False) -> Optional[str]:
        if text is None:
            return None
        cleaned, stats = stt_cleanup.clean_text(text, hotkey_phrases=self._hotkey_phrases())
        if metadata is not None:
            metadata["cleanup_stats"] = stats
            if include_raw:
                metadata["raw_text"] = text
        return cleaned

    def transcribe_segments(self, audio_bytes: bytes, *, language: str = "", metadata: Optional[dict] = None) -> Optional[List[Dict[str, Any]]]:
        """Cleaned, timestamped segments — for callers that need timestamps
        (the meeting-notes pipeline) rather than a flat string. Local Whisper
        and Parakeet provide segment timestamps (Parakeet uses VAD boundaries);
        command/endpoint providers return everything as a single segment
        with ``start``/``end`` of ``None``.
        """
        settings = self._load_settings()
        if settings.get("stt_enabled") is False:
            return None
        provider = settings["stt_provider"]
        model = settings["stt_model"]
        use_language = language or settings.get("stt_language", "")

        if provider == "local":
            raw = self._raw_segments_local(audio_bytes, use_language, metadata)
            if raw is None:
                return None
            cleaned, stats = self._clean(raw)
        elif provider == "parakeet":
            from .parakeet_stt import transcribe_segments
            cleaned, stats = self._clean(transcribe_segments(audio_bytes, metadata))
        elif provider == "command":
            from .command_stt import transcribe_command
            template = settings.get("stt_command_template", "")
            text = transcribe_command(audio_bytes, template, use_language)
            if text is None:
                return None
            cleaned, stats = stt_cleanup.clean_segments(
                [{"start": None, "end": None, "text": text}], hotkey_phrases=self._hotkey_phrases(settings)
            )
        elif isinstance(provider, str) and provider.startswith("endpoint:"):
            endpoint_id = provider.split(":", 1)[1]
            text = self._transcribe_api(audio_bytes, endpoint_id, model, use_language)
            if text is None:
                return None
            cleaned, stats = stt_cleanup.clean_segments(
                [{"start": None, "end": None, "text": text}], hotkey_phrases=self._hotkey_phrases(settings)
            )
        else:
            logger.error(f"Unknown STT provider: {provider}")
            return None

        if metadata is not None:
            metadata["cleanup_stats"] = stats
        return cleaned

    def get_stats(self) -> Dict[str, Any]:
        settings = self._load_settings()
        provider = settings["stt_provider"]
        stt_enabled = settings.get("stt_enabled", False)
        # If toggle is off, report as disabled
        effective_provider = provider if stt_enabled else "disabled"

        stats = {
            "available": self.available and stt_enabled,
            "provider": effective_provider,
            "model": settings["stt_model"],
            "language": settings.get("stt_language", ""),
        }

        if provider == "local":
            whisper = self._get_whisper()
            stats["model_loaded"] = whisper is not None
        elif provider == "browser":
            stats["model"] = "Browser (Web Speech API)"
        elif provider == "parakeet":
            from .parakeet_stt import MODEL, loaded
            stats.update(model=MODEL, model_loaded=loaded(), language="", device="cpu")
        elif provider == "command":
            stats["model"] = "Command (local)"
        elif isinstance(provider, str) and provider.startswith("endpoint:"):
            stats["endpoint_id"] = provider.split(":", 1)[1]

        return stats


# Module-level singleton
_stt_service = None

def get_stt_service() -> STTService:
    global _stt_service
    if _stt_service is None:
        _stt_service = STTService()
    return _stt_service
