"""HTTP client for the resident shared voice service."""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import os
import re
import threading
import time
from uuid import uuid4
import wave
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass
from functools import partial

import anyio
import httpx

logger = logging.getLogger(__name__)

PROVIDER = "shared"
SPEAK_PATH = "/api/voice/speak"
HUB_STREAM_PATH = "/api/apps/{app_id}/stream"
VERSION = "cyrano.voice/v0"
MAX_TEXT = 20_000
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_ERROR_CODE = re.compile(r"[a-z0-9_.-]{1,80}")


def effective_provider(settings: dict) -> str:
    provider = settings.get("tts_provider", "disabled")
    if not settings.get("tts_enabled", True):
        return "disabled"
    if settings.get("tts_shared_enabled") is True:
        return PROVIDER
    return provider if isinstance(provider, str) and provider != PROVIDER else "disabled"


def _setting(settings: dict, key: str, environment: str) -> str:
    value = os.getenv(environment, settings.get(key, ""))
    return value.strip() if isinstance(value, str) else ""


def _deadline(value: str, default: float) -> float:
    try:
        seconds = float(value)
    except ValueError:
        return default
    return seconds if math.isfinite(seconds) and seconds > 0 else default


@dataclass(frozen=True)
class SharedVoiceConfig:
    url: str
    token: str
    first_pcm_s: float = 8.0
    idle_s: float = 12.0
    transport: str = "hub"

    @classmethod
    def from_settings(cls, settings: dict) -> SharedVoiceConfig:
        url = _setting(settings, "tts_shared_url", "FAUSTUS_SHARED_VOICE_URL").rstrip("/")
        try:
            parsed = httpx.URL(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.host or parsed.userinfo
                    or parsed.query or parsed.fragment):
                url = ""
        except httpx.InvalidURL:
            url = ""
        transport = os.getenv("FAUSTUS_SHARED_VOICE_TRANSPORT", settings.get("tts_shared_transport", "hub"))
        return cls(
            url,
            _setting(settings, "tts_shared_token", "FAUSTUS_SHARED_VOICE_TOKEN"),
            _deadline(_setting(settings, "", "FAUSTUS_SHARED_VOICE_FIRST_PCM_S"), 8.0),
            _deadline(_setting(settings, "", "FAUSTUS_SHARED_VOICE_IDLE_S"), 12.0),
            transport.strip().lower() if isinstance(transport, str) else "",
        )

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token and self.transport in {"hub", "direct"})


class SharedVoiceUnavailable(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _error_code(value: object, default: str) -> str:
    if isinstance(value, dict):
        detail = value.get("detail")
        if isinstance(detail, dict):
            value = detail
        code = value.get("code") or value.get("error")
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            return code
    return default


def _check_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    fallback = f"http_{response.status_code}"
    try:
        body = response.json()
    except (ValueError, httpx.ResponseNotRead):
        body = None
    raise SharedVoiceUnavailable(_error_code(body, fallback))


def _unknown_gateway_app(response: httpx.Response, app_id: str) -> bool:
    if response.status_code != 404:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    if _error_code(body, "") in {"unknown_app", "app_not_found", "app_missing"}:
        return True
    detail = body.get("detail")
    if not isinstance(detail, str):
        detail = body.get("error")
    # Older family routes used a literal app lookup error instead of a code.
    return isinstance(detail, str) and detail.strip().lower() in {"unknown app", f"unknown app: {app_id}"}


def wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)
    return buffer.getvalue()


class SharedVoice:
    def __init__(self) -> None:
        self._references: dict[tuple[str, str], str] = {}
        self._reference_lock = threading.Lock()

    def _pin_reference(self, conversation: tuple[str, str] | None, reference: object) -> None:
        if conversation is None or not conversation[1] or reference is None:
            return
        if not isinstance(reference, str) or not reference or len(reference) > 256:
            raise SharedVoiceUnavailable("invalid_voice_reference")
        with self._reference_lock:
            if self._references.setdefault(conversation, reference) != reference:
                raise SharedVoiceUnavailable("voice_reference_changed")

    async def stream(
        self, config: SharedVoiceConfig, text: str, language: str = "",
        conversation: tuple[str, str] | None = None,
    ) -> AsyncIterator[dict]:
        try:
            async with aclosing(self._stream(config, text, language, conversation)) as events:
                async for event in events:
                    yield event
        except (TimeoutError, httpx.TimeoutException):
            error = SharedVoiceUnavailable("timeout")
        except (httpx.HTTPError, httpx.InvalidURL):
            error = SharedVoiceUnavailable("service_unreachable")
        except (ValueError, TypeError, UnicodeError):
            error = SharedVoiceUnavailable("invalid_voice_stream")
        except SharedVoiceUnavailable as exc:
            error = exc
        else:
            return
        logger.info("Shared voice unavailable: %s", error.code)
        raise error from None

    async def _stream(
        self, config: SharedVoiceConfig, text: str, language: str,
        conversation: tuple[str, str] | None,
    ) -> AsyncIterator[dict]:
        if not config.configured:
            raise SharedVoiceUnavailable("shared_voice_unconfigured")
        if not text.strip() or len(text) > MAX_TEXT:
            raise SharedVoiceUnavailable("invalid_voice_text")
        from src.privacy_policy import PrivacyPolicyError, assert_outbound
        owner, session_id = conversation or ("", "")
        project = None
        if session_id:
            from services.projects import project_for_session
            project = await anyio.to_thread.run_sync(project_for_session, session_id, owner or None)
        try:
            await anyio.to_thread.run_sync(partial(assert_outbound, "tts", config.url, project=project, owner=owner or None))
        except PrivacyPolicyError:
            raise SharedVoiceUnavailable("privacy.blocked_outbound") from None

        payload = {"version": VERSION, "text": text, "wait": False}
        locales = {"es": "es", "es-es": "es-ES", "en": "en", "en-gb": "en-GB", "en-us": "en-US"}
        requested = language.lower()
        if requested:
            lang = locales.get(requested) or locales.get(requested.split("-")[0])
            if lang is None:
                raise SharedVoiceUnavailable("unsupported_voice_language")
            payload["lang"] = lang

        deadline = time.monotonic() + config.first_pcm_s
        job_path = ""
        finished = False
        use_gateway = config.transport == "hub"
        job_base = config.url
        headers = {"Authorization": f"Bearer {config.token}"}
        if use_gateway:
            job_base += HUB_STREAM_PATH.format(app_id="boltagon")
            headers["X-Hoard-Trace"] = uuid4().hex
        async with httpx.AsyncClient(
            headers=headers, timeout=config.idle_s, follow_redirects=False, trust_env=False,
        ) as client:
            try:
                with anyio.fail_after(config.first_pcm_s):
                    reply = await client.post(job_base + SPEAK_PATH, json=payload)
                    if use_gateway and _unknown_gateway_app(reply, "boltagon"):
                        job_base = config.url + HUB_STREAM_PATH.format(app_id="cyrano")
                        reply = await client.post(job_base + SPEAK_PATH, json=payload)
                _check_status(reply)
                job = reply.json()
                job_id = job.get("job_id") if isinstance(job, dict) else None
                if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
                    raise SharedVoiceUnavailable("invalid_voice_receipt")
                job_path = f"/api/voice/jobs/{job_id}"
                stream_path = job_path + "/stream"
                if job.get("version") != VERSION or job.get("stream_url") != stream_path:
                    raise SharedVoiceUnavailable("invalid_voice_receipt")
                if job.get("state") in {"error", "cancelled"}:
                    finished = True
                    raise SharedVoiceUnavailable(_error_code(job.get("error"), "voice_job_failed"))

                with anyio.fail_after(max(0, deadline - time.monotonic())):
                    request = client.build_request("GET", job_base + stream_path)
                    response = await client.send(request, stream=True)
                try:
                    _check_status(response)
                    if response.headers.get("content-type", "").split(";")[0].strip() != "application/x-ndjson":
                        raise SharedVoiceUnavailable("invalid_voice_stream")
                    lines = response.aiter_lines()
                    sample_rate = 0
                    offset = 0
                    while True:
                        remaining = config.idle_s if offset else max(0, deadline - time.monotonic())
                        with anyio.fail_after(remaining):
                            line = await anext(lines, None)
                        if line is None:
                            raise SharedVoiceUnavailable("incomplete_voice_stream")
                        event = json.loads(line)
                        kind = event.get("type") if isinstance(event, dict) else None
                        if kind == "start" and not sample_rate:
                            rate = event.get("sample_rate")
                            target = event.get("buffer_frames")
                            if (event.get("version") != VERSION or event.get("job_id") != job_id
                                    or event.get("encoding") != "pcm_s16le" or event.get("channels") != 1
                                    or type(rate) is not int or not 8000 <= rate <= 96000
                                    or type(target) is not int or target < 1):
                                raise SharedVoiceUnavailable("invalid_voice_stream")
                            self._pin_reference(conversation, event.get("voice_reference"))
                            sample_rate = rate
                            yield {"type": "start", "sample_rate": rate, "buffer_frames": target}
                        elif kind == "audio" and sample_rate:
                            frames = event.get("frames")
                            encoded = event.get("data_base64")
                            if (event.get("offset_frames") != offset or type(frames) is not int
                                    or not 0 < frames <= sample_rate or not isinstance(encoded, str)
                                    or len(base64.b64decode(encoded, validate=True)) != frames * 2):
                                raise SharedVoiceUnavailable("invalid_voice_stream")
                            yield {"type": "audio", "offset_frames": offset, "frames": frames, "data_base64": encoded}
                            offset += frames
                        elif kind == "end":
                            if event.get("version") != VERSION or event.get("job_id") != job_id:
                                raise SharedVoiceUnavailable("invalid_voice_stream")
                            finished = True
                            if event.get("state") != "succeeded":
                                raise SharedVoiceUnavailable(_error_code(event.get("error"), "voice_job_failed"))
                            if not offset:
                                raise SharedVoiceUnavailable("empty_voice_audio")
                            yield {"type": "end", "state": "succeeded"}
                            return
                        else:
                            raise SharedVoiceUnavailable("invalid_voice_stream")
                finally:
                    with anyio.CancelScope(shield=True):
                        await response.aclose()
            finally:
                if job_path and not finished:
                    with anyio.move_on_after(1, shield=True):
                        try:
                            await client.delete(job_base + job_path)
                        except httpx.HTTPError:
                            pass

    async def wav(self, config: SharedVoiceConfig, text: str, language: str) -> bytes:
        sample_rate = 0
        pcm = bytearray()
        async with aclosing(self.stream(config, text, language)) as events:
            async for event in events:
                if event["type"] == "start":
                    sample_rate = event["sample_rate"]
                elif event["type"] == "audio":
                    pcm.extend(base64.b64decode(event["data_base64"]))
        return wav_bytes(pcm, sample_rate)
