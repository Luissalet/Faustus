"""Cheap speech discovery: never download/load a model merely to open settings."""
from importlib.util import find_spec
import os


def capabilities(settings: dict, kind: str) -> dict:
    provider = settings.get(f"{kind}_provider", "disabled")
    if kind == "tts":
        from services.tts.shared_voice import effective_provider
        provider = effective_provider(settings)
    if not isinstance(provider, str) or not settings.get(f"{kind}_enabled", kind == "tts"):
        provider = "disabled"
    if provider not in ("disabled", "browser", "local", "system", "piper", "command", "parakeet", "prospero", "shared") and not provider.startswith("endpoint:"):
        provider = "disabled"
    if provider == "parakeet" and kind != "stt":
        provider = "disabled"
    if provider in ("prospero", "shared") and kind != "tts":
        provider = "disabled"
    dependency = "faster_whisper" if kind == "stt" else "kokoro"
    installed = provider != "local" or find_spec(dependency) is not None
    if provider == "system":
        installed = os.name == "nt" and kind == "tts"
    if provider == "piper" and kind == "tts":
        from services.tts.piper_voice import active_runtime, list_voices
        installed = active_runtime() is not None and len(list_voices()) > 0
    if provider == "command":
        installed = bool(settings.get(f"{kind}_command_template", "").strip())
    if provider == "prospero":
        from services.tts.prospero_voice import base_url as prospero_base_url
        installed = bool(prospero_base_url(settings.get("tts_prospero_url")))
    if provider == "parakeet":
        from services.stt.parakeet_stt import installed as parakeet_installed
        installed = parakeet_installed()
    result = {
        "provider": provider,
        "configured": provider != "disabled",
        "dependency_installed": installed,
        "ready": False,  # discovery is not a successful inference/health probe
        "execution": "local" if provider in ("local", "system", "piper", "command", "parakeet", "prospero") else "browser" if provider == "browser" else "endpoint" if provider.startswith("endpoint:") else "disabled",
        "model": settings.get(f"{kind}_model", ""),
        "language": settings.get("stt_language", ""),
        "voice": settings.get("tts_voice", ""),
        "streaming": False,
        "audio_retention": "temporary-input" if kind == "stt" else "request-controlled-cache",
    }
    if provider == "shared":
        from services.tts.shared_voice import SharedVoiceConfig
        result.update(execution="endpoint", model="", voice="", streaming=True,
                      dependency_installed=SharedVoiceConfig.from_settings(settings).configured,
                      audio_retention="provider-managed")
    if kind == "stt":
        if provider == "parakeet":
            from services.stt.parakeet_stt import MODEL
            result.update(model=MODEL, language="", language_mode="auto", device="cpu")
        stop_phrases = settings.get("voice_stop_phrases")
        result["stop_phrases"] = stop_phrases if isinstance(stop_phrases, list) else []
    return result
