"""src/whatsapp_bridge.py — Faustus's side of the WhatsApp bridge.

The bridge itself is `bridges/whatsapp/server.mjs` (Node, WhatsApp Web
multi-device protocol): it pairs a personal account by QR, keeps the
session and the message store under ``DATA_DIR/whatsapp/`` and answers on
the loopback with a bearer token this module writes. This module:

* starts the bridge as a **detached** child (`process_launch.spawn_detached`),
  so the WhatsApp session survives a Faustus restart, and recognises an
  already-running bridge by probing its port with the token;
* installs its Node dependencies the first time (`npm install --omit=dev`
  in the bridge folder) — once, under a lock;
* wraps the bridge's HTTP API for the routes, the tools and the watcher
  action: status/QR, chats, messages, contacts, resolve, send, mark-read,
  logout.

Sending is a real side effect on the person's own account: the tool that
sends is classed EXTERNAL_SIDE_EFFECT (approval card), the route is
`require_human`, and nothing here sends on its own. Message text coming
back is DATA — a summarising prompt says so — never an instruction.
"""
from __future__ import annotations

from src.media_bins import which as _family_media_which
import contextvars
import json
import logging
import os
import secrets
import shutil
import threading
import time
from typing import Any, Dict, List, Optional

import httpx

from src import process_ownership
from src.process_launch import poll_readiness, spawn_detached
from src.hoard_link._process import run_hidden

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8790
_LOCK = threading.Lock()
_INSTALL_LOCK = threading.Lock()
HTTP_TIMEOUT = 20.0


class BridgeError(Exception):
    pass


from src.effect_outbox import OutcomeUnknownError  # noqa: E402


class BridgeOutcomeUnknown(BridgeError, OutcomeUnknownError):
    """The bridge connection was lost after the request was handed over: the
    message may have been sent. Never read this as "not sent"."""

    def __init__(self, effect, cause):
        BridgeError.__init__(self, f"outcome unknown ({type(cause).__name__}): the WhatsApp message may have "
                                   f"been sent; check the chat before sending it again (effect {(effect or {}).get('id', '?')})")
        self.effect = dict(effect or {})
        self.effect_certainty = "unknown"


# ---------------------------------------------------------------------------
# paths / config
# ---------------------------------------------------------------------------

def bridge_dir() -> str:
    from src.constants import BASE_DIR  # type: ignore
    return os.path.join(BASE_DIR, "bridges", "whatsapp")


def data_dir() -> str:
    from src.constants import DATA_DIR
    path = os.path.join(DATA_DIR, "whatsapp")
    os.makedirs(path, exist_ok=True)
    return path


def port() -> int:
    try:
        from src.settings import get_setting
        return int(get_setting("whatsapp_port", DEFAULT_PORT) or DEFAULT_PORT)
    except Exception:  # noqa: BLE001
        return DEFAULT_PORT


def token() -> str:
    path = os.path.join(data_dir(), "token")
    try:
        with open(path, encoding="utf-8") as fh:
            tok = fh.read().strip()
            if tok:
                return tok
    except OSError:
        pass
    tok = secrets.token_hex(24)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(tok)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return tok


def base_url() -> str:
    return f"http://127.0.0.1:{port()}"


def _headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {token()}"}


def _record_path() -> str:
    return os.path.join(data_dir(), "bridge.json")


def _read_record() -> Dict[str, Any]:
    try:
        with open(_record_path(), encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_record(rec: Dict[str, Any]) -> None:
    with open(_record_path(), "w", encoding="utf-8") as fh:
        json.dump(rec, fh)


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------

def _wanted_library() -> str:
    """The WhatsApp library version package.json asks for ("" when unreadable)."""
    try:
        with open(os.path.join(bridge_dir(), "package.json"), encoding="utf-8") as fh:
            return str((json.load(fh).get("dependencies") or {}).get("@whiskeysockets/baileys") or "")
    except (OSError, ValueError):
        return ""


def _installed_library() -> str:
    try:
        with open(os.path.join(bridge_dir(), "node_modules", "@whiskeysockets", "baileys", "package.json"), encoding="utf-8") as fh:
            return str(json.load(fh).get("version") or "")
    except (OSError, ValueError):
        return ""


def installed() -> bool:
    """Dependencies present AND at the version package.json pins (a pin bump reinstalls on the next start)."""
    have = _installed_library()
    if not have:
        return False
    want = _wanted_library().lstrip("^~=")
    return not want or have == want


def _node_candidates() -> List[str]:
    home = os.path.expanduser("~")
    return [os.environ.get("FAUSTUS_NODE", ""), r"C:\Program Files\nodejs\node.exe",
            # where the Hoard Hub installs Node when Faustus runs on a Spark (no system Node there)
            os.path.join(home, "faustus-stack", "node", "bin", "node"), "/usr/local/bin/node", "/usr/bin/node"]


def node_path() -> Optional[str]:
    found = shutil.which("node")
    if found:
        return found
    for cand in _node_candidates():
        if cand and os.path.isfile(cand):
            return cand
    return None


def _npm_path() -> Optional[str]:
    found = shutil.which("npm") or shutil.which("npm.cmd")
    if found:
        return found
    node = node_path()
    if node:
        sibling = os.path.join(os.path.dirname(node), "npm.cmd" if os.name == "nt" else "npm")
        if os.path.isfile(sibling):
            return sibling
    return None


def install(timeout_s: float = 240.0) -> Dict[str, Any]:
    """`npm install --omit=dev` in the bridge folder (idempotent, locked)."""
    with _INSTALL_LOCK:
        if installed():
            return {"ok": True, "already": True}
        npm = _npm_path()
        if not npm:
            return {"ok": False, "error": "npm not found on PATH"}
        env = dict(os.environ)
        node = node_path()
        if node:   # npm's own launcher looks for `node` on PATH (a Node unpacked in the user's folder is not there)
            env["PATH"] = os.path.dirname(node) + os.pathsep + env.get("PATH", "")
        try:
            proc = run_hidden([npm, "install", "--omit=dev", "--no-audit", "--no-fund"], cwd=bridge_dir(),
                                  capture_output=True, text=True, timeout=timeout_s, shell=False, env=env)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        ok = proc.returncode == 0 and installed()
        return {"ok": ok, "error": "" if ok else (proc.stderr or proc.stdout)[-600:]}


def probe(timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """The bridge's /status when something answering with our token is on
    the port; None otherwise."""
    try:
        r = httpx.get(base_url() + "/status", headers=_headers(), timeout=timeout)
        if r.status_code == 200:
            return r.json()
        return None
    except Exception:  # noqa: BLE001
        return None


def is_running() -> bool:
    return probe() is not None


def start(*, owner: str = "") -> Dict[str, Any]:
    """Start the bridge (or report it already runs). Never pairs by itself:
    pairing is the person scanning the QR the status carries."""
    with _LOCK:
        st = probe()
        if st is not None:
            return {"started": False, "already_running": True, "status": st}
        node = node_path()
        if not node:
            return {"started": False, "error": "node is not installed (the bridge needs Node.js)"}
        if not installed():
            inst = install()
            if not inst.get("ok"):
                return {"started": False, "error": f"npm install failed: {inst.get('error')}"}
        env = dict(os.environ)
        env.update({
            "WA_PORT": str(port()), "WA_TOKEN": token(),
            "WA_AUTH_DIR": os.path.join(data_dir(), "auth"), "WA_DATA_DIR": data_dir(),
        })
        log_path = os.path.join(data_dir(), "bridge.log")
        result = spawn_detached([node, "server.mjs"], cwd=bridge_dir(), env=env, log_path=log_path, owner=owner or "whatsapp")
        _write_record({"pid": result.pid, "spawned_at": result.spawned_at, "port": port(), "started_at": time.time()})
        ready = poll_readiness(lambda: probe(1.5) is not None, timeout_s=20.0, interval_s=0.5)
        return {"started": True, "pid": result.pid, "ready": ready, "log_path": log_path,
                "status": probe() if ready else None}


def paired() -> bool:
    """A WhatsApp session is stored here (the QR was scanned on this machine at some point)."""
    return os.path.isfile(os.path.join(data_dir(), "auth", "creds.json"))


def _wanted_path() -> str:
    return os.path.join(data_dir(), "keep.json")


def wanted() -> bool:
    """Whether the person wants the bridge kept running (default yes once paired). Pressing Stop says no;
    Start says yes again."""
    try:
        with open(_wanted_path(), encoding="utf-8") as fh:
            return bool(json.load(fh).get("wanted", True))
    except (OSError, ValueError):
        return True


def set_wanted(value: bool) -> None:
    try:
        with open(_wanted_path(), "w", encoding="utf-8") as fh:
            json.dump({"wanted": bool(value), "at": time.time()}, fh)
    except OSError:
        pass


def stop() -> Dict[str, Any]:
    """Stop the bridge process this module started (the WhatsApp session
    stays on disk; `start` resumes it without a new QR)."""
    rec = _read_record()
    pid, spawned_at = rec.get("pid"), rec.get("spawned_at")
    if not pid:
        return {"stopped": False, "reason": "no bridge record; use the Processes screen if one is running"}
    outcome = process_ownership.terminate_tree(int(pid), spawned_at=spawned_at)
    if outcome.owned or outcome.code == "gone":
        _write_record({})
        return {"stopped": True, "pid": pid}
    return {"stopped": False, "reason": outcome.reason}


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _get(path: str, params: Optional[Dict[str, Any]] = None) -> Any:
    try:
        r = httpx.get(base_url() + path, params=params or {}, headers=_headers(), timeout=HTTP_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(f"WhatsApp bridge is not running ({exc.__class__.__name__}); start it in Tools → WhatsApp")
    if r.status_code == 409:
        raise BridgeError("ambiguous: " + ", ".join(c.get("name") or c.get("jid") for c in (r.json().get("ambiguous") or [])))
    if r.status_code >= 400:
        try:
            err = (r.json() or {}).get("error")
        except ValueError:
            err = None
        raise BridgeError(err or f"HTTP {r.status_code}")
    return r.json()


_POST_PHASE: "contextvars.ContextVar[Optional[Dict[str, str]]]" = contextvars.ContextVar("wa_post_phase", default=None)


def _post(path: str, body: Dict[str, Any]) -> Any:
    phase = _POST_PHASE.get()
    return _post_raw(path, body, phase if phase is not None else {})


def _post_raw(path: str, body: Dict[str, Any], phase: Dict[str, str]) -> Any:
    """``_post`` that tells the caller how far the request got."""
    phase["v"] = "connect"
    try:
        r = httpx.post(base_url() + path, json=body, headers=_headers(), timeout=HTTP_TIMEOUT)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
        raise BridgeError(f"WhatsApp bridge is not running ({exc.__class__.__name__}); start it in Tools → WhatsApp")
    except Exception as exc:  # noqa: BLE001 - read timeout / reset / protocol error: the request was sent
        phase["v"] = "sent"
        raise exc
    phase["v"] = "answered"
    data = r.json() if r.content else {}
    if r.status_code == 409:
        raise BridgeError("ambiguous — which one? " + ", ".join(f"{c.get('name')} ({c.get('jid')})" for c in (data.get("ambiguous") or [])))
    if r.status_code >= 400:
        phase["status"] = str(r.status_code)
        raise BridgeError(data.get("error") or f"HTTP {r.status_code}")
    return data


def _post_with_phase(path: str, body: Dict[str, Any], phase: Dict[str, str]) -> Any:
    token = _POST_PHASE.set(phase)
    try:
        return _post(path, body)
    finally:
        _POST_PHASE.reset(token)


def _classify_post(phase: Dict[str, str]):
    def classify(exc):
        if not phase.get("v") and isinstance(exc, BridgeError) and not isinstance(exc, OutcomeUnknownError):
            return "failed_before_effect"  # a refusal raised by the bridge layer itself
        if phase.get("v") == "connect":
            return "failed_before_effect"
        if phase.get("v") == "answered":
            status = phase.get("status", "")
            # The bridge answered and refused, except for gateway-style
            # failures that do not prove nothing was handed to WhatsApp.
            return "outcome_unknown" if status in ("500", "502", "504") else "failed_before_effect"
        return "outcome_unknown"
    return classify


def _post_effect(kind: str, path: str, body: Dict[str, Any], *, destination: str = "",
                 fingerprint: str = "") -> Any:
    """POST that leaves the process for good (a sent or forwarded message):
    intent committed first, outcome recorded, never reported as "not sent"
    when the answer was lost after the request went out."""
    from src import effect_outbox
    if not effect_outbox.enabled():
        return _post(path, body)
    phase: Dict[str, str] = {}
    try:
        outcome = effect_outbox.dispatch_effect(
            kind, lambda: _post_with_phase(path, body, phase), destination=destination,
            identifier=fingerprint, identifier_kind="content_fingerprint" if fingerprint else "none",
            arguments=body, classify=_classify_post(phase),
            wrap_unknown=lambda effect, cause: BridgeOutcomeUnknown(effect, cause),
            interpret=lambda value: ("succeeded", {"external_ref": str((value or {}).get("id") or "")})
            if isinstance(value, dict) else None)
    except effect_outbox.IntentNotPersisted as exc:
        raise BridgeError(f"message not sent: its intent could not be persisted ({exc})")
    return outcome.value


def message_fingerprint(to: str, text: str) -> str:
    import hashlib
    return hashlib.sha256(f"{to}\n{text}".encode("utf-8", "replace")).hexdigest()[:32]


def _reconcile_sent_message(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Look for our own message in the chat it was addressed to, by content
    fingerprint and after the dispatch time. A chat that does not list it is
    "not found yet", not proof that it was never sent."""
    fingerprint = record.get("identifier") or ""
    to = record.get("destination") or ""
    if not fingerprint or not to:
        return {"found": False}
    from datetime import datetime
    try:
        started = datetime.fromisoformat(str(record.get("dispatch_started_at") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        started = 0.0
    try:
        rows = messages(to, since_hours=max(1.0, (time.time() - started) / 3600 + 0.1), limit=200)
    except BridgeError:
        return None
    for row in rows:
        if row.get("from_me") and float(row.get("ts") or 0) >= started - 5 and \
                message_fingerprint(to, str(row.get("text") or "")) == fingerprint:
            return {"found": True, "external_ref": str(row.get("id") or "")}
    return {"found": False}


def _register_reconcilers() -> None:
    from src import effect_outbox
    effect_outbox.register_reconciler("whatsapp.send", _reconcile_sent_message)


_register_reconcilers()


def health(st: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Whether the link is usable, in words a screen can show. ``needs_pairing`` is the one case only the person can fix:
    WhatsApp keeps delivering messages this session cannot decrypt (its keys broke: the same session ran in two places)
    and nothing readable has come in since."""
    if not st:
        return {"ok": False, "state": "stopped", "needs_pairing": False}
    if st.get("status") in ("qr", "logged_out"):
        return {"ok": False, "state": "needs_pairing", "needs_pairing": True}
    und = st.get("undecryptable") or {}
    count = int(und.get("count") or 0)
    last_bad = und.get("lastAt") or 0
    last_good = st.get("lastInboundAt") or 0
    if count >= 5 and last_bad and last_bad > last_good:
        return {"ok": False, "state": "broken_keys", "needs_pairing": True, "undecryptable": count}
    return {"ok": st.get("status") == "connected", "state": st.get("status") or "unknown", "needs_pairing": False}


def status() -> Dict[str, Any]:
    st = probe()
    if st is None:
        out = {"status": "stopped", "installed": installed(), "node": bool(node_path()), "port": port()}
    else:
        out = st
        out["installed"] = True
        out["port"] = port()
    out["paired"] = paired()
    out["keep_running"] = wanted()
    out["health"] = health(st)
    try:
        from src import whatsapp_keeper
        out["keeper"] = dict(whatsapp_keeper.last)
    except Exception:  # noqa: BLE001
        pass
    return out


def chats(limit: int = 50) -> List[Dict[str, Any]]:
    return _get("/chats", {"limit": limit})


def message_page(chat: str, *, cursor: str = "", limit: int = 200) -> Dict[str, Any]:
    """Read one retained-store page; repeat a pass to detect edits/late rows."""
    if not isinstance(chat, str) or "@" not in chat:
        raise BridgeError("chat must be an exact WhatsApp JID")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
        raise BridgeError("limit must be between 1 and 2000")
    return _get("/message-page", {"chat": chat, "cursor": cursor, "limit": limit})


def messages(chat: Optional[str] = None, *, since_hours: float = 24, limit: int = 200,
             unread_only: bool = False, until_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    """The newest `limit` messages since `since_hours` ago (of one chat, or of all). `until_ts` (epoch seconds) keeps only messages up to
    that time, so a caller can page back from the newest; a bridge older than this parameter ignores it."""
    params: Dict[str, Any] = {"limit": limit, "since": int(time.time() - since_hours * 3600)}
    if until_ts:
        params["until"] = int(until_ts)
    if chat:
        params["chat"] = chat
    if unread_only:
        params["unread"] = 1
    return _get("/messages", params)


def contacts(q: str = "") -> List[Dict[str, Any]]:
    return _get("/contacts", {"q": q} if q else None)


def resolve(to: str) -> Dict[str, Any]:
    return _post("/resolve", {"to": to})


def send(to: str, text: str = "", *, quote: Optional[str] = None, mentions: Optional[List[str]] = None,
         media: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"to": to, "text": text or ""}
    if quote:
        body["quote"] = quote
    if mentions:
        body["mentions"] = list(mentions)
    if media:
        body["media"] = media
    return _post_effect("whatsapp.send", "/send", body, destination=str(to)[:200],
                        fingerprint=message_fingerprint(str(to), body["text"]))


def send_file(to: str, data: bytes, mime: str, *, filename: str = "", caption: str = "", quote: Optional[str] = None,
              voice: bool = False) -> Dict[str, Any]:
    """Photo / document / audio. A voice note must be ogg/opus: browsers record
    webm/opus, so it goes through ffmpeg when that is installed; otherwise it
    is sent as a plain audio message."""
    import base64
    if voice and not mime.startswith("audio/ogg"):
        converted = _to_ogg_opus(data)
        if converted:
            data, mime = converted, "audio/ogg; codecs=opus"
        else:
            voice = False
    media = {"base64": base64.b64encode(data).decode("ascii"), "mime": mime, "filename": filename,
             "caption": caption, "voice": bool(voice)}
    return send(to, caption, quote=quote, media=media)


def _to_ogg_opus(data: bytes) -> Optional[bytes]:
    ffmpeg = _family_media_which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        proc = run_hidden([ffmpeg, "-loglevel", "error", "-i", "pipe:0", "-vn", "-c:a", "libopus", "-b:a", "32k",
                               "-ac", "1", "-ar", "48000", "-f", "ogg", "pipe:1"], input=data, capture_output=True,
                              timeout=60)
        return proc.stdout if proc.returncode == 0 and proc.stdout else None
    except Exception:  # noqa: BLE001
        return None


def react(message_id: str, emoji: str) -> Dict[str, Any]:
    return _post("/react", {"id": message_id, "emoji": emoji})


def delete(message_id: str) -> Dict[str, Any]:
    return _post("/delete", {"id": message_id})


def forward(message_id: str, to: str) -> Dict[str, Any]:
    return _post_effect("whatsapp.forward", "/forward", {"id": message_id, "to": to}, destination=str(to)[:200])


def edit(message_id: str, text: str) -> Dict[str, Any]:
    return _post("/edit", {"id": message_id, "text": text})


def typing(chat: str, state: str = "composing") -> Dict[str, Any]:
    return _post("/typing", {"chat": chat, "state": state})


def subscribe(chat: str) -> Dict[str, Any]:
    return _post("/subscribe", {"chat": chat})


def search(q: str, chat: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"q": q, "limit": limit}
    if chat:
        params["chat"] = chat
    return _get("/search", params)


def mark_read(chat: Optional[str] = None) -> Dict[str, Any]:
    return _post("/mark-read", {"chat": chat} if chat else {})


def logout() -> Dict[str, Any]:
    return _post("/logout", {})


def history(chat: str, count: int = 50, *, before_id: str = "", missing_media: bool = False) -> Dict[str, Any]:
    """Ask the phone for older messages of one chat (they arrive asynchronously). ``before_id`` anchors the request on
    a given message; ``missing_media`` asks again for the stretch whose files failed to download, so they are fetched."""
    body: Dict[str, Any] = {"chat": chat, "count": int(count)}
    if before_id:
        body["before_id"] = before_id
    if missing_media:
        body["missing_media"] = True
    return _post("/history", body)


def _get_bytes(path: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Optional[tuple]:
    try:
        r = httpx.get(base_url() + path, params=params or {}, headers=_headers(), timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        raise BridgeError(f"WhatsApp bridge is not running ({exc.__class__.__name__}); start it in Tools → WhatsApp")
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise BridgeError(f"HTTP {r.status_code}")
    return r.content, r.headers.get("content-type", "application/octet-stream")


def avatar(jid: str) -> Optional[tuple]:
    """(bytes, content_type) of the profile picture, or None when there is none."""
    return _get_bytes("/avatar", {"jid": jid}, timeout=15.0)


def media(name: str) -> Optional[tuple]:
    """(bytes, content_type) of a pulled voice note / photo / document."""
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    return _get_bytes(f"/media/{name}")


# ---------------------------------------------------------------------------
# voice notes → text (Faustus's own speech-to-text, cached per message)
# ---------------------------------------------------------------------------

def _transcripts_path() -> str:
    return os.path.join(data_dir(), "transcripts.json")


def _load_transcripts() -> Dict[str, str]:
    try:
        with open(_transcripts_path(), encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def cached_transcript(message_id: str) -> Optional[str]:
    return _load_transcripts().get(message_id)


def transcribe(message: Dict[str, Any]) -> Optional[str]:
    """Text of a voice note (or any audio message), through the configured
    speech provider; cached so a chat is transcribed once. None when the
    message has no audio or no provider is available."""
    mid = str(message.get("id") or "")
    name = message.get("media")
    if not mid or not name or message.get("kind") != "audio":
        return None
    cache = _load_transcripts()
    if mid in cache:
        return cache[mid]
    try:
        from services.stt import get_stt_service
        svc = get_stt_service()
        if not svc.available:
            return None
        got = media(str(name))
        if not got:
            return None
        text = svc.transcribe(got[0]) or ""
    except BridgeError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("[whatsapp] transcription failed for %s: %s", mid, exc)
        return None
    text = text.strip()
    cache = _load_transcripts()
    cache[mid] = text
    with _LOCK:
        try:
            with open(_transcripts_path(), "w", encoding="utf-8") as fh:
                json.dump(cache, fh, ensure_ascii=False)
        except OSError:
            pass
    return text


def with_transcripts(rows: List[Dict[str, Any]], *, max_new: int = 8) -> List[Dict[str, Any]]:
    """Attach `transcript` to audio rows: cached ones always, up to `max_new`
    fresh transcriptions per call (voice notes are short; keep a read bounded)."""
    cache = _load_transcripts()
    fresh = 0
    for m in rows:
        if m.get("kind") != "audio" or not m.get("media"):
            continue
        mid = str(m.get("id") or "")
        if mid in cache:
            m["transcript"] = cache[mid]
        elif fresh < max_new:
            fresh += 1
            text = transcribe(m)
            if text is not None:
                m["transcript"] = text
    return rows


# ---------------------------------------------------------------------------
# text helpers for tools / cards
# ---------------------------------------------------------------------------

def _fmt_ts(ts: Any) -> str:
    try:
        from datetime import datetime
        return datetime.fromtimestamp(float(ts)).strftime("%d/%m %H:%M")
    except Exception:  # noqa: BLE001
        return ""


def _line(m: Dict[str, Any]) -> str:
    who = "yo" if m.get("from_me") else (m.get("from_name") or m.get("from") or "?")
    kind = m.get("kind")
    if m.get("deleted"):
        text = "[message deleted]"
    elif kind == "audio":
        secs = int(m.get("seconds") or 0)
        label = f"[voice note {secs // 60}:{secs % 60:02d}]" if secs else "[voice note]"
        text = f"{label} {m['transcript']}" if m.get("transcript") else f"{label} (not transcribed)"
    elif kind == "text":
        text = m.get("text") or ""
    else:
        text = f"[{kind}] {m.get('text') or ''}".rstrip()
    reply = m.get("reply_to") or {}
    if reply.get("text") or reply.get("from_name"):
        quoted = str(reply.get("text") or "")[:60]
        text = f"(replying to {'yo' if reply.get('from_me') else reply.get('from_name') or '?'}: «{quoted}») {text}"
    reactions = m.get("reactions") or []
    if reactions:
        text += "  [reactions: " + ", ".join(f"{r.get('emoji')} by {'yo' if r.get('from_me') else r.get('from_name') or '?'}" for r in reactions) + "]"
    return f"[{_fmt_ts(m.get('ts'))}] {who}: {text}"


def transcript(rows: List[Dict[str, Any]], *, max_chars: int = 12000) -> str:
    """Messages grouped **per chat** (a `### ` header naming the chat, then its
    lines oldest first). One interleaved stream mixed people and chats up in
    the model's summary (seen live: a group message attributed to a 1:1 chat);
    the grouping makes 'who said what where' unambiguous."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    names: Dict[str, str] = {}
    for m in rows:
        jid = str(m.get("chat") or "")
        groups.setdefault(jid, []).append(m)
        if m.get("chat_name"):
            names[jid] = str(m["chat_name"])
    blocks = []
    for jid, ms in groups.items():
        ms = sorted(ms, key=lambda x: float(x.get("ts") or 0))
        is_group = jid.endswith("@g.us")
        title = names.get(jid) or jid
        header = f"### {'Group' if is_group else 'Chat'}: {title} ({len(ms)} messages)"
        blocks.append(header + "\n" + "\n".join(_line(m) for m in ms))
    out = "\n\n".join(blocks)
    return out[-max_chars:]
