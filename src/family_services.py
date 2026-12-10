"""Use Hoard service owners through Faustus's configured local Hub."""
from src import hoard_hub
from src.hoard_link import _famsvc, family, fam_web, fam_media, fam_docs
from pathlib import Path
import tempfile
import json
from urllib.parse import urlsplit


def _installed_hub_token():
    """Older installations have family MCP servers but no dedicated Hub connector."""
    try:
        from core.database import SessionLocal, McpServer
        from src.security_scan import _hoard_link_checkouts
        with SessionLocal() as session:
            servers = session.query(McpServer.name, McpServer.args, McpServer.env).filter(McpServer.is_enabled.is_(True)).all()
        paths = []
        for name, arguments, environment in servers:
            if "hoard" not in name.lower():
                continue
            env = json.loads(environment or "{}")
            explicit = env.get("HOARD_HUB_TOKEN_FILE")
            if explicit and Path(explicit).is_file():
                return str(explicit)
            for arg in json.loads(arguments or "[]"):
                if isinstance(arg, str) and Path(arg).is_absolute() and Path(arg).is_file():
                    paths.append(arg)
        for root in _hoard_link_checkouts(paths):
            token = Path(root) / "data" / "mcp-token"
            if token.is_file():
                return str(token)
    except Exception:
        return ""
    return ""


def configure():
    location = hoard_hub.hub_location()
    token_file = location.get("token_file")
    # Discovery authenticates only the default local Hub. Never attach an
    # unrelated installation's credential to a custom endpoint.
    parsed = urlsplit(location.get("url") or hoard_hub.DEFAULT_URL)
    if not token_file and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1") and parsed.port == 8810:
        token_file = _installed_hub_token()
    return family.configure("faustus", token_file=token_file, hub=location.get("url"))


def fetch(url, **kwargs):
    configure()
    return fam_web.fetch(url, **kwargs)


def download(url, **kwargs):
    configure()
    return fam_media.download(url, **kwargs)


def _transcribe_with_owner(owner, path, *, language="auto", model=None, word_timestamps=True, initial_prompt="",
                           timeout_s=600.0, progress=None, vad=True, **_ignored):
    """Speech to text from the registered owner of the family `stt` service.

    The shared client addresses the previous owner's id, which the Hub serves
    as itself (Funes's compatibility identity inside Talos) even while the
    registered owner (Boltagon's Hoard) is running. Asking the registered owner
    first keeps the transcript where the family says it belongs."""
    src = _famsvc.as_path(path)
    if not src:
        return None
    args = _famsvc.clean_args(path=src, language=str(language or "auto").strip() or "auto", model=model,
                              word_timestamps=bool(word_timestamps), initial_prompt=str(initial_prompt or ""), vad=bool(vad))
    res = _famsvc.run_job(owner, "transcribe_file", args, "transcribe_status", timeout_s=float(timeout_s),
                          on_data=fam_media._progress_from(progress))
    if not res.get("ok"):
        # Unavailable (stopped, missing, no such tool) and no job accepted: let the
        # shared client try the compatibility owner and its local fallback.
        return None if (_famsvc.is_unavailable(res) and not res.get("job_id")) else _famsvc.public_error(res, owner)
    data = res["data"] if isinstance(res.get("data"), dict) else {}
    via = res.get("service_owner", owner)
    if str(data.get("status") or "done").lower() not in ("done", "completed", "ok"):
        out = _famsvc.public_error(_famsvc.fail("tool_error", str(data.get("error") or f"transcription {data.get('status')}")), via)
        out.update({"status": data.get("status"), "job_id": data.get("job_id")})
        return out
    return fam_media._transcript(data, via)


def transcribe(path, **kwargs):
    configure()
    owner = _famsvc.owner_of("stt")
    if owner and owner != fam_media.FUNES:
        try:
            got = _transcribe_with_owner(owner, path, **kwargs)
        except Exception:
            got = None
        if got is not None:
            return got
    return fam_media.transcribe(path, **kwargs)


def dictation(tool, arguments, *, owner=None, timeout_s):
    """Call the owner of the common dictation service through the configured Hub."""
    from src.privacy_policy import assert_outbound

    config = configure()
    assert_outbound("stt", config.get("hub_url") or hoard_hub.DEFAULT_URL, owner=owner)
    app = _famsvc.owner_of("dictation")
    # A vendored catalog predating the service has no owner for this key.
    if app == "dictation":
        app = "boltagon"
    result = _famsvc.call_tool(app, tool, arguments, timeout_s=timeout_s)
    # Hubs from before the rename only know the original app id.
    if app == "boltagon" and result.get("kind") == "app_missing":
        result = _famsvc.call_tool("cyrano", tool, arguments, timeout_s=timeout_s)
    data = result.get("data")
    return data if result.get("ok") and isinstance(data, dict) else None


def extract(path, **kwargs):
    configure()
    return fam_docs.extract(path, **kwargs)


def transcribe_bytes(data, *, language="", model=None, timeout_s=150):
    """A temporary file allows the owner to decode the original audio container."""
    with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as handle:
        handle.write(data)
        path = handle.name
    try:
        return transcribe(path, language=language or "auto", model=model, timeout_s=timeout_s, local_fallback=False)
    finally:
        Path(path).unlink(missing_ok=True)
