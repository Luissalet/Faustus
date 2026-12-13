"""Explicit local API voice discovery and PCM WAV synthesis."""
import io
import ipaddress
import json
import struct
import time
import wave

import httpx

from src.endpoint_resolver import endpoint_cost_tracked
from src.hoard_link.web.safety import OPERATOR_LOCAL, classify_ip, pinned_transport, resolve_public
from src.owner_identity import single_user_mode
from src.privacy_policy import assert_outbound, is_local_destination

SAMPLE_TEXT = "Prueba de voz."
MAX_HEADER = 65536


class VoiceUnavailable(Exception):
    """Keep endpoint details, bodies and exception messages server-side."""


def _local_endpoint(endpoint_id):
    from src.database import ModelEndpoint, SessionLocal

    # TTS is an installation-wide setting. Only shared, credential-free
    # endpoints are eligible on multi-user installations.
    with SessionLocal() as db:
        query = db.query(ModelEndpoint.base_url, ModelEndpoint.endpoint_kind).filter(
            ModelEndpoint.id == endpoint_id, ModelEndpoint.is_enabled.is_(True),
            ModelEndpoint.provider_auth_id.is_(None),
            (ModelEndpoint.api_key.is_(None) | (ModelEndpoint.api_key == "")),
        )
        if not single_user_mode():
            query = query.filter(ModelEndpoint.owner.is_(None))
        row = query.first()
    if not row:
        raise VoiceUnavailable
    base, kind = row
    if (kind not in (None, "auto", "local") or endpoint_cost_tracked(base, kind)
            or not is_local_destination(base) or "?" in base or "#" in base):
        raise VoiceUnavailable
    assert_outbound("tts", base)
    addresses = resolve_public(base, OPERATOR_LOCAL)
    # The shared policy also unwraps IPv4 addresses carried inside IPv6.
    if not addresses or any(not ipaddress.ip_address(ip).is_private or classify_ip(ip) is None for ip in addresses):
        raise VoiceUnavailable
    return base.rstrip("/"), addresses[0]


def _fetch(endpoint_id, payload=None):
    """Pin the approved IP. Capture byte arrival times only around the WAV header."""
    speech = payload is not None
    limit = 32 * 1024 * 1024 if speech else 65536
    timeout = 60 if speech else 8
    data, arrivals = bytearray(), []
    try:
        base, ip = _local_endpoint(endpoint_id)
        path = "/audio/speech" if speech else "/audio/voices"
        with httpx.Client(transport=pinned_transport(ip), trust_env=False, follow_redirects=False,
                          headers={"Accept-Encoding": "identity"}, timeout=timeout) as client:
            start = time.perf_counter()
            with client.stream("POST" if speech else "GET", base + path, json=payload) as response:
                if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                    raise VoiceUnavailable
                for chunk in response.iter_raw():
                    elapsed = time.perf_counter() - start
                    if len(data) + len(chunk) > limit or elapsed > timeout:
                        raise VoiceUnavailable
                    if speech and len(data) < MAX_HEADER + 4:
                        arrivals.append((len(data) + len(chunk), round(elapsed * 1000, 2)))
                    data.extend(chunk)
            total = round((time.perf_counter() - start) * 1000, 2)
    except Exception:
        # Neither raw HTTP errors nor server bodies should reach logs or clients.
        raise VoiceUnavailable from None
    return data, arrivals, total


def list_voices(endpoint_id):
    data, _, _ = _fetch(endpoint_id)
    try:
        items = json.loads(data)
    except (ValueError, RecursionError):
        raise VoiceUnavailable from None
    if isinstance(items, dict):
        items = items.get("voices", items.get("data"))
    if not isinstance(items, list):
        raise VoiceUnavailable
    voices = {}
    for item in items:
        name = item.get("id") if isinstance(item, dict) else item
        if isinstance(name, str) and 0 < len(name) <= 128 and name.isprintable() and name.strip():
            voices[name] = None
        if len(voices) == 256:
            break
    return list(voices)


def synthesize_wav(endpoint_id, text, model, voice, speed):
    data, arrivals, total = _fetch(endpoint_id, {
        "input": text, "model": model, "voice": voice, "speed": speed, "response_format": "wav",
    })
    # wave.open locates the actual data chunk, including after optional
    # metadata. Count the first complete PCM frame, never the RIFF header.
    try:
        buf = io.BytesIO(data)
        with wave.open(buf, "rb") as wav:
            offset = buf.tell()
            channels = wav.getnchannels()
            if (offset > MAX_HEADER or wav.getsampwidth() != 2 or channels not in (1, 2)
                    or not 8000 <= wav.getframerate() <= 192000):
                raise VoiceUnavailable
    except (EOFError, wave.Error, ValueError, struct.error, RuntimeError):
        raise VoiceUnavailable from None
    size = struct.unpack_from("<I", data, offset - 4)[0]
    # Streaming servers may declare both sizes unknown. Finalize them for
    # ordinary read-aloud clients that expect a complete seekable file.
    if size == 0xFFFFFFFF:
        size = len(data) - offset
        struct.pack_into("<I", data, offset - 4, size)
    if not size or size % (2 * channels) or size > len(data) - offset:
        raise VoiceUnavailable
    struct.pack_into("<I", data, 4, len(data) - 8)
    first = next(ms for count, ms in arrivals if count >= offset + 2 * channels)
    return bytes(data), {"first_audio_ms": first, "total_ms": total}
