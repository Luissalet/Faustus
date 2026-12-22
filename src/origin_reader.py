"""Read the published history of the repository a workspace declares, within limits.

`src/project_origin.py` says which repository a workspace declares. This
module reads that repository's later history for the files being worked on,
the way a developer checks whether what they are about to change has moved
since their copy was taken. It is a reader with a narrow door:

* One kind of request leaves the machine: git's own, to the declared
  address, over https, to an address resolved and pinned beforehand and
  checked to be public, with redirects off. No credentials, no inherited
  configuration, headers or proxies. A git too old to pin the address is
  refused rather than trusted.
* What is sent: the address the project itself declares, a date (the day of
  the oldest of a few local commits) and, later, ids of objects that the
  published history itself named. Never the request's text, a diff, a local
  path, or the id of a local commit: the history is fetched into an empty
  repository kept outside the workspace, and everything else is a question
  asked locally of what was fetched.
* Every read of what was fetched runs with all transports disabled, so an
  object that is not there is an error and not a second, unbounded
  connection. Objects are brought only by `_bring`, under the same budget.
* The budget counts network operations, seconds and bytes on disk. The
  size of the fetched store is watched while git runs and checked again
  when it ends; a limit on what a process prints does not limit what it
  downloads. What arrives is checked by git as it arrives; a fetch that
  fails, for that or any other reason, leaves no store behind and is not
  tried again more leniently.

Whether the declared repository holds this workspace's history is decided
here and only here: a local commit, the workspace's HEAD or one of its
first-parent ancestors, must be an ancestor of the published head that was
just fetched. Being held in the store is not enough: an earlier fetch may
have left it there. The commit that was found is named; the local HEAD is
not attributed to the origin unless it is that commit. With unrelated
histories nothing is read. The published head is fixed by its id when the
origin is opened, and every later question is asked of that id, so an
origin opened earlier keeps describing the history it saw.

The history is first asked for from a date. A history joined by merges
comes back cut wherever a line older than that date was merged in, and
whatever lies under such a place is missing from everything listed
afterwards: the workspace's version may be held and still not be joined to
the head. Those places are counted. When there are any, the whole history
of the same head is asked for by its id, into a store of its own, and the
workspace's version is looked for again there; nothing is offered as
already held for that, of the workspace or of anything else. A whole
history already there for that same head is the same history, and is not
fetched twice. It is not started inside an opening that was given a short
time: that one hands over what it has, and the whole is fetched when
something is asked for by name. When the whole cannot be had, what was
fetched stays, and says that it has gaps instead of passing for complete.

An operation is what this module asks of git, not a count of physical
connections: within one, git may itself connect again to the same pinned
address for an object it was promised, behind the same door, clock and
size limit.

Subjects and patches of published commits are other people's text. They are
returned as data, cut to size and stripped of control characters.
"""
from __future__ import annotations

import base64
import datetime
import difflib
import hashlib
import hmac
import os
import shutil
import stat
import tempfile
import uuid
import re
import secrets
import signal
import subprocess
import threading
import select
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from urllib.parse import urlsplit

from src.process_hidden import popen_hidden, run_hidden
from src import project_origin

#: Local commits looked for in the published history: HEAD and its first-parent ancestors.
ANCESTORS = 6
#: The oldest git this reader works with, and the oldest that can itself be told which address a name
#: stands for (`http.curloptResolve`). One between the two is led to that address through a door on
#: this machine (`_Door`); one older than both is not used.
MIN_GIT = (2, 32)
PIN_GIT = (2, 37)
MAX_PATHS = 8
MAX_FILE_BYTES = 1_000_000
#: Characters kept of a whole patch or comparison, and later changes listed at most.
MAX_FULL = 300_000
MAX_LISTED = 5_000
#: Cut places looked at one by one; a history with more than these is not whole.
MAX_CUTS = 400
_HEAD = "refs/published/head"
_DISCARDED = "discarded-by-origin-reader"
_HEX = re.compile(r"^[0-9a-f]{7,40}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]")


class Refused(Exception):
    """The reader will not do this; the message says why in one sentence."""

    #: Network operations an opening had made when it gave up with this; whoever counts attempts counts them.
    operations = 0


@dataclass(frozen=True)
class Budget:
    operations: int = 8         #: network operations for one origin in one session
    seconds: float = 45.0       #: wall clock for any one of them
    megabytes: float = 200.0    #: size on disk of everything fetched into the store, whichever repository holds it


class _Door:
    """For a git that cannot be told which address a name stands for: a listener on this machine, given
    to git as its proxy for one request. It carries one thing, a connection to the declared host on
    port 443, and carries it to the one address chosen for that host; everything else is refused. What
    passes through is the encrypted conversation between git and the origin: git still checks the name
    on the origin's certificate, and nothing here can read or change what is said.

    It is for the one request it was opened for. Whoever asks must show a word made for that request,
    which only that git was given, and through its environment, not on its command line; nobody else on
    this machine gets a way out through here. It holds a few connections at a time and a bounded number
    in all, forgets each when it ends, and closing it ends every one of them, one still being made
    included."""

    PORT = 443
    WAIT = 20.0         #: seconds to get to the address
    ASK = 5.0           #: seconds a caller has, in all, to say what it wants
    QUIET = 120.0       #: seconds a carried connection may say nothing
    HEAD = 8192         #: bytes of request read at most
    AT_ONCE = 4         #: connections held at one time
    IN_ALL = 64         #: connections accepted while it is open
    NAME = "origin"

    def __init__(self, host: str, address: str) -> None:
        self.host, self.address = host.lower(), address
        self._word = secrets.token_urlsafe(24)
        self._expected = b"Basic " + base64.b64encode(f"{self.NAME}:{self._word}".encode("ascii"))
        self._closed = threading.Event()
        self._held: List[socket.socket] = []
        self._threads: List[threading.Thread] = []
        self._now = self._ever = 0
        self._lock = threading.Lock()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._listener.bind(("127.0.0.1", 0))
            self._listener.listen(self.AT_ONCE)
            self._listener.settimeout(0.2)
        except OSError:
            self._listener.close()
            raise
        self.port = self._listener.getsockname()[1]
        self._server = threading.Thread(target=self._serve, daemon=True)
        self._server.start()

    def __repr__(self) -> str:                  # never the word
        return f"<door to {self.host}:443 on port {self.port}>"

    def environment(self) -> Dict[str, str]:
        """What the one git this door is for is given, where no other process is shown it."""
        return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.proxy",
                "GIT_CONFIG_VALUE_0": f"http://{self.NAME}:{self._word}@127.0.0.1:{self.port}"}

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            held, self._held = self._held, []
            threads, self._threads = self._threads, []
        for sock in (self._listener, *held):
            try:
                sock.close()
            except OSError:
                pass
        for thread in (self._server, *threads):
            if thread is not threading.current_thread():
                thread.join(2.0)

    def _hold(self, sock: socket.socket) -> bool:
        with self._lock:
            if self._closed.is_set():
                return False
            self._held.append(sock)
            return True

    def _let_go(self, *socks: Optional[socket.socket]) -> None:
        for sock in socks:
            if sock is None:
                continue
            with self._lock:
                if sock in self._held:
                    self._held.remove(sock)
            try:
                sock.close()
            except OSError:
                pass

    def _serve(self) -> None:
        while not self._closed.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._lock:
                room = (not self._closed.is_set() and self._now < self.AT_ONCE and self._ever < self.IN_ALL)
                if room:
                    self._now += 1
                    self._ever += 1
                    self._held.append(conn)
                    thread = threading.Thread(target=self._carry, args=(conn,), daemon=True)
                    self._threads = [t for t in self._threads if t.is_alive()] + [thread]
            if not room:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            thread.start()

    def _asked(self, conn: socket.socket) -> Optional[tuple]:
        """(request line fields, headers, bytes that came after the request), or None when no whole
        request arrived within the size and the time allowed."""
        until = time.monotonic() + self.ASK
        head = b""
        while b"\r\n\r\n" not in head:
            left = until - time.monotonic()
            if len(head) >= self.HEAD or left <= 0:
                return None
            conn.settimeout(left)           # for the whole request, however many pieces it comes in
            piece = conn.recv(min(4096, self.HEAD - len(head)))
            if not piece:
                return None
            head += piece
        request, after = head.split(b"\r\n\r\n", 1)
        lines = request.decode("latin-1").split("\r\n")
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if not colon:
                return None
            headers[name.strip().lower()] = value.strip()
        return lines[0].split(" "), headers, after

    def _dial(self, far: socket.socket) -> None:
        """Connect, looking every moment at whether this door was closed meanwhile: a connection on its
        way is given up then, not waited for."""
        far.setblocking(False)
        far.connect_ex((self.address, self.PORT))
        until = time.monotonic() + self.WAIT
        while True:
            if self._closed.is_set() or time.monotonic() >= until:
                raise OSError("not connected")
            _, there, failed = select.select([], [far], [far], 0.2)
            if there or failed:
                wrong = far.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if wrong or (failed and not there):
                    raise OSError(wrong or 1, "not connected")
                return

    @staticmethod
    def _say(conn: socket.socket, status: str, extra: str = "") -> None:
        conn.sendall(f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))

    def _carry(self, conn: socket.socket) -> None:
        far: Optional[socket.socket] = None
        try:
            asked = self._asked(conn)
            if asked is None:
                return
            fields, headers, after = asked
            shown = headers.get("proxy-authorization", "").encode("latin-1")
            if not hmac.compare_digest(shown, self._expected):
                # whoever it is learns nothing here, not even where this leads
                self._say(conn, "407 Proxy Authentication Required", 'Proxy-Authenticate: Basic realm="origin"\r\n')
                return
            if (len(fields) != 3 or fields[0] != "CONNECT" or fields[1].lower() != f"{self.host}:443"
                    or fields[2] not in ("HTTP/1.1", "HTTP/1.0")):
                self._say(conn, "403 Forbidden")
                return
            # Held before it is connected, so that closing this door stops it on its way too.
            far = socket.socket(socket.AF_INET6 if ":" in self.address else socket.AF_INET, socket.SOCK_STREAM)
            if not self._hold(far):
                return
            try:
                self._dial(far)
            except OSError:
                if not self._closed.is_set():
                    self._say(conn, "502 Bad Gateway")
                return
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if after:
                far.sendall(after)
            conn.settimeout(self.WAIT)
            far.settimeout(self.WAIT)
            ends = {conn: far, far: conn}
            quiet = 0.0
            while not self._closed.is_set() and quiet < self.QUIET:
                ready, _, _ = select.select([conn, far], [], [], 1.0)
                if not ready:
                    quiet += 1.0
                    continue
                quiet = 0.0
                for sock in ready:
                    data = sock.recv(65536)
                    if not data:
                        return
                    ends[sock].sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            self._let_go(conn, far)
            with self._lock:
                self._now -= 1


class Https:
    """The only transport outside tests."""
    protocol = "https"
    _door: Optional[_Door] = None

    def accepts(self, url: str) -> bool:
        return project_origin.normalise(url) == url

    def done(self) -> None:
        """The request these arguments were for has ended: nothing stays open on this machine for it."""
        door, self._door = self._door, None
        if door is not None:
            door.close()

    def environment(self) -> Dict[str, str]:
        """What the git of the request is given besides its arguments, where other processes are not
        shown it. Nothing, unless the request goes through a door."""
        return self._door.environment() if self._door is not None else {}

    def arguments(self, url: str) -> List[str]:
        self.done()
        version = _git_version()
        if version < MIN_GIT:
            raise Refused("this git cannot pin the address it connects to")
        from src import outbound_fetch
        try:
            zone, addresses = outbound_fetch.classify_destination(url, profile="public_untrusted")
        except Exception as exc:  # noqa: BLE001 - any refusal or failure to resolve blocks
            raise Refused(f"the declared address is not a public destination ({type(exc).__name__})") from None
        if zone != outbound_fetch.ZONE_PUBLIC or not addresses:
            raise Refused("the declared address is not a public destination")
        host = urlsplit(url).hostname or ""
        address = str(addresses[0])
        if version >= PIN_GIT:
            if ":" in address:
                address = "[" + address + "]"
            reach = ["-c", f"http.curloptResolve={host}:443:{address}", "-c", "http.proxy="]
        else:
            # This git takes no address for a name. It is given a door on this machine that leads to the
            # chosen address and nowhere else. Where the door is, and the word it asks for, reach git by
            # its environment (`environment`), which names no host that may go round a proxy; a proxy
            # named here, on the command line, would be read after that one and take its place.
            try:
                self._door = _Door(host, address)
            except OSError:
                raise Refused("no way to the declared address could be opened on this machine") from None
            reach = ["-c", "http.proxyAuthMethod=basic"]
        return ["-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                "-c", "http.followRedirects=false", *reach,
                "-c", "http.extraHeader=", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=20"]


_ALWAYS = ["-c", "credential.helper=", "-c", "core.askPass=", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
           "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "fetch.recurseSubmodules=false"]
_OFFLINE = ["-c", "protocol.allow=never"]
_version: Optional[tuple] = None


def _git_version() -> tuple:
    global _version
    if _version is None:
        try:
            out = run_hidden(["git", "--version"], capture_output=True, text=True, timeout=10).stdout
            found = re.search(r"(\d+)\.(\d+)", out)
            _version = (int(found.group(1)), int(found.group(2))) if found else (0, 0)
        except (OSError, subprocess.SubprocessError):
            _version = (0, 0)
    return _version


def _environment(home: str, trace: Optional[str], allow: str = "") -> Dict[str, str]:
    """A git that knows nothing of the user's: no configuration, credentials,
    proxies or agents. `allow` names the one transport it may use; empty, as
    for every read, means none at all, whatever any configuration says."""
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC", "TEMP", "TMP", "TMPDIR")
           if k in os.environ}
    env.update(HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home, GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull, GIT_ATTR_NOSYSTEM="1",
               GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="", GCM_INTERACTIVE="never",
               GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_SSH_COMMAND="false", LC_ALL="C",
               GIT_ALLOW_PROTOCOL=allow)
    if trace:
        env["GIT_TRACE"] = trace
        env["GIT_TRACE_PACKET"] = trace + ".packet"
    return env


def _size(path: Path) -> int:
    total = 0
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(folder, name))
            except OSError:
                pass
    return total


def _remove(path: Path) -> None:
    """Take a store out of use and delete it. Git's files are read-only and may
    be held for a moment longer by a process just stopped, so it is first
    moved aside under a name nothing looks for, then emptied; a store that can
    be neither moved nor emptied is marked, and never opened again."""
    if not path.exists():
        return
    grave = path.with_name(path.name + ".gone-" + uuid.uuid4().hex[:8])
    try:
        os.replace(path, grave)
    except OSError:
        grave = path

    def unlock(func, target, _error):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            pass
    for _ in range(4):
        try:
            shutil.rmtree(grave, onexc=unlock)
        except TypeError:       # before Python 3.12
            shutil.rmtree(grave, onerror=unlock)
        except OSError:
            pass
        if not grave.exists():
            break
        time.sleep(0.25)
    if path.exists():
        try:
            (path / _DISCARDED).write_text("", encoding="utf-8")
        except OSError:
            pass


def _stop(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            run_hidden(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _clean(text: str, limit: int) -> str:
    text = _CONTROL.sub(" ", text).strip()
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _paths(paths: Sequence[str]) -> List[str]:
    out: List[str] = []
    for raw in paths or ():
        path = str(raw).replace("\\", "/").strip()
        while path.startswith("./"):
            path = path[2:]
        parts = path.split("/")
        if (not path or path.startswith(("/", "-")) or ":" in path or any(p in ("", ".", "..") for p in parts)
                or _CONTROL.search(path) or len(path) > 400):
            raise Refused("a path must be a plain file path relative to the project")
        if path not in out:
            out.append(path)
    if not out or len(out) > MAX_PATHS:
        raise Refused(f"between 1 and {MAX_PATHS} paths at a time")
    return out


@dataclass
class Origin:
    """A declared repository and what is known of it in this session."""
    url: str
    store: Path
    budget: Budget
    transport: object
    status: str = "declared"      #: "verified", "unrelated", "declared" (no local history to compare), "unavailable"
    base: str = ""                #: the local commit found in the published history
    behind: int = 0               #: first-parent commits between the workspace's HEAD and `base`
    head: str = ""                #: the published head that was fetched
    gaps: int = 0                 #: places after `base` where what was fetched stops short of what is published
    whole: bool = False           #: read from the store that holds the whole history of `head`, not the one cut by date
    again: bool = False           #: the whole history was not asked for, the opening having a short time; it is when asked by name
    operations: int = 0
    log: List[dict] = field(default_factory=list)   #: every attempt: what, whether it worked, why not
    trace: Optional[str] = None
    #: While opening only: the moment (monotonic clock) after which nothing may be started.
    not_after: Optional[float] = None

    @property
    def repo(self) -> Path:
        # The whole history of a head is kept by that head: another head is another history, and is not
        # fetched on top of this one.
        name = hashlib.sha256(self.url.encode()).hexdigest()[:16]
        return self.store / (name + ("." + self.head[:12] if self.whole else "") + ".git")

    def _git(self, args: Sequence[str], *, network: bool = False, binary: bool = False, config: Sequence[str] = ()):
        """(return code, stdout, stderr). A network call is counted, timed and watched for size."""
        try:
            return self._run(args, network=network, binary=binary, config=config)
        finally:
            if network:
                # whatever the transport opened on this machine for the request is closed with it,
                # however the request ended
                done = getattr(self.transport, "done", None)
                if done is not None:
                    done()

    def _run(self, args: Sequence[str], *, network: bool, binary: bool, config: Sequence[str]):
        home = str(self.store)
        allow = ""
        if network:
            if self.operations >= self.budget.operations:
                raise Refused("this session's budget of network operations for the origin is spent")
            if self.not_after is not None and time.monotonic() >= self.not_after:
                # not even the address is looked up for a request nobody waits for any more
                raise Refused("the time allowed ran out before the origin was asked")
            # may refuse before anything is sent
            door = [*self.transport.arguments(self.url), "-c", "fetch.fsckObjects=true"]
            allow = self.transport.protocol
            seconds = self.budget.seconds
            if self.not_after is not None:
                # asked here, after the address was resolved: whoever set the limit may have stopped
                # waiting already, and a request started late would be one nobody is there for
                seconds = min(seconds, self.not_after - time.monotonic())
                if seconds <= 0:
                    raise Refused("the time allowed ran out before the origin was asked")
            self.operations += 1
        else:
            door = _OFFLINE
        options = list(getattr(self.transport, "options", lambda: [])()) if network else []
        cmd = ["git", *_ALWAYS, *door, *config, "--literal-pathspecs", "--git-dir", str(self.repo), args[0], *options, *args[1:]]
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        env = _environment(home, self.trace, allow)
        if network:
            env.update(getattr(self.transport, "environment", dict)())
        proc = popen_hidden(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                env=env, cwd=home, **group)
        over = threading.Event()
        if network:
            limit = self.budget.megabytes * 1_000_000

            def watch() -> None:
                while proc.poll() is None:
                    if _size(self.store) > limit:      # all of it: what was fetched before still takes its room
                        over.set()
                        _stop(proc)
                        return
                    time.sleep(0.2)
            threading.Thread(target=watch, daemon=True).start()
        try:
            out, err = proc.communicate(timeout=seconds if network else 30.0)
        except subprocess.TimeoutExpired:
            _stop(proc)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass    # something it started still holds the pipes; it was told to stop and is not waited for
            if network:
                self._discard()
            raise Refused("the origin did not answer within the time allowed" if network else "a local read took too long") from None
        if over.is_set() or (network and _size(self.store) > self.budget.megabytes * 1_000_000):
            self._discard()
            raise Refused("the origin's history is larger than this session may download")
        text_err = err.decode("utf-8", "replace")
        return proc.returncode, (out if binary else out.decode("utf-8", "replace")), text_err

    def _note(self, what: str, ok: bool, detail: str = "") -> None:
        self.log.append({"what": what, "ok": ok, "detail": _clean(detail, 200),
                         "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")})

    def _discard(self) -> None:
        """After a fetch that did not end well the store may hold anything: it goes, and with it this origin."""
        self.status, self.base = "unavailable", ""
        _remove(self.repo)

    def _abandon(self) -> None:
        """Nobody is to be given this origin: everything it fetched goes, the history cut by date and
        the whole one alike."""
        head = self.head if re.fullmatch(r"[0-9a-f]{40}", self.head or "") else ""
        for whole in ((True, False) if head else (False,)):
            self.whole = whole
            _remove(self.repo)
        self.status, self.base = "unavailable", ""

    def _has(self, name: str) -> bool:
        return self._git(["cat-file", "-e", name])[0] == 0

    def _bring(self, ids: Sequence[str], what: str) -> None:
        """Objects the published history named, fetched through the one door."""
        missing = [i for i in ids if re.fullmatch(r"[0-9a-f]{40}", i) and set(i) != {"0"} and not self._has(i)]
        if not missing:
            return
        if len(missing) > 2 * MAX_PATHS:
            raise Refused("too many files at once")
        code, _, err = self._git(["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--filter=blob:none",
                                  self.url, *missing], network=True,
                                 # Nothing is offered as already held: the origin would then leave out a
                                 # file that the fetched head also contains, and it is exactly what is asked for.
                                 config=["-c", "fetch.negotiationAlgorithm=noop"])
        self._note(what, code == 0, err)
        if code != 0:
            self._discard()
            raise Refused("the origin did not provide the files asked for")
        if not all(self._has(i) for i in missing):
            raise Refused("the origin did not provide the files asked for")


def _local_commits(workspace: str) -> List[tuple]:
    """(id, commit time) of the workspace's HEAD and first-parent ancestors; []
    without a history of its own. A folder inside someone else's repository is
    not that repository, and reading the workspace's history connects to nothing."""
    # Asked with nothing of the user's configuration and no transport at all. That leaves out the
    # user's word on which folders they trust, and it is not replaced by this module's: where git
    # declines a folder kept by someone else, the workspace has no history to offer here and
    # nothing is looked up on its behalf. The work in the workspace goes on as it would.
    base = ["git", "--no-optional-locks", *_ALWAYS, *_OFFLINE, "-C", workspace]
    env = _environment(tempfile.gettempdir(), None)
    try:
        top = run_hidden([*base, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10, env=env)
        if top.returncode != 0 or not top.stdout.strip():
            return []
        if Path(top.stdout.strip()).resolve() != Path(workspace).resolve():
            return []
        proc = run_hidden([*base, "log", "--first-parent", f"-n{ANCESTORS}", "--format=%H %ct", "HEAD"],
                              capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return []
    found = []
    for line in proc.stdout.splitlines() if proc.returncode == 0 else []:
        commit, _, stamp = line.partition(" ")
        if re.fullmatch(r"[0-9a-f]{40}", commit) and stamp.isdigit():
            found.append((commit, int(stamp)))
    return found


def open_origin(url: str, workspace: str, store: str, *, budget: Optional[Budget] = None,
                transport: Optional[object] = None, trace: Optional[str] = None,
                not_after: Optional[float] = None) -> Origin:
    """Fetch the published history since the workspace's version (commits and
    trees, no file contents) and say whether the workspace belongs to it. If
    what comes back has gaps, the whole history of the same head is fetched
    as well, when an operation and the time are left for it.
    `not_after`, a moment on the monotonic clock, bounds the opening alone:
    past it nothing is started, and what is running is given no longer. It
    does not carry over to what is asked of the opened origin afterwards."""
    transport = transport or Https()
    if not transport.accepts(url):
        raise Refused("not an address this reader connects to")
    origin = Origin(url, Path(store), budget or Budget(), transport, trace=trace, not_after=not_after)
    fresh = not origin.repo.exists()    # then whatever it holds afterwards came with this opening
    _start(origin)
    local = _local_commits(workspace)
    if not local:
        origin.not_after = None
        return origin       # declared only: nothing is fetched until something is asked for by name
    try:
        day = datetime.datetime.fromtimestamp(min(stamp for _, stamp in local), datetime.timezone.utc).date()
        since = (day - datetime.timedelta(days=1)).isoformat()
        code, _, err = origin._git(["fetch", "--quiet", "--no-tags", "--filter=blob:none", "--shallow-since=" + since,
                                    url, "+HEAD:" + _HEAD], network=True)
        origin._note("history since " + since, code == 0, err)
        if code != 0:
            origin._discard()
            raise Refused("the declared origin could not be read")
        head = origin._git(["rev-parse", "--verify", "--quiet", _HEAD + "^{commit}"])[1].strip()
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise Refused("the declared origin could not be read")
        origin.head = head      # by id from here on: the name it was fetched under may move
        _place(origin, local)
        origin.gaps = _cuts(origin)
        if origin.gaps and (origin.status == "verified" or (fresh and _arrived(origin, local))):
            # Within the same count of operations, and only in an opening nobody is waiting on for a
            # moment. With no version found it is done only when a commit of the workspace came with this
            # very fetch and is not joined to the head: then a cut stands between them. A workspace the
            # repository does not hold brings nothing of the kind, and is not made to cost the whole
            # history every time to be told the same. In a store that was there before, a commit being
            # held does not say when it came; nothing is concluded from it, and what is said of such a
            # workspace is only what the fetched part can bear.
            mend(origin, local)
        return origin
    except Refused as exc:
        exc.operations = origin.operations
        raise
    finally:
        origin.not_after = None     # the time allowed was for the opening, all of it, and for nothing after


def _start(origin: Origin) -> None:
    """The store about to be fetched into: an empty repository, unless it is already there."""
    origin.store.mkdir(parents=True, exist_ok=True)
    if (origin.repo / _DISCARDED).exists():
        raise Refused("what an earlier fetch left behind could not be cleared")
    if not origin.repo.exists():
        made = run_hidden(["git", *_ALWAYS, *_OFFLINE, "init", "--quiet", "--bare", str(origin.repo)],
                              capture_output=True, env=_environment(str(origin.store), None), timeout=20)
        if made.returncode != 0:
            raise Refused("the store for the published history could not be created")


def _place(origin: Origin, local: Sequence[tuple]) -> None:
    """Find the workspace's version in the history that hangs from the fetched head."""
    origin.status, origin.base, origin.behind = "unrelated", "", 0
    for behind, (commit, _) in enumerate(local):
        # an ancestor of THIS head; a commit merely held from an earlier fetch proves nothing
        if origin._git(["merge-base", "--is-ancestor", commit, origin.head])[0] == 0:
            origin.status, origin.base, origin.behind = "verified", commit, behind
            return


def _marks(origin: Origin) -> List[str]:
    """The commits at which the store in use was cut: held, but without the commits they were made from."""
    try:
        marks = (origin.repo / "shallow").read_text(encoding="ascii", errors="replace").split()
    except OSError:
        return []
    return [m for m in marks if re.fullmatch(r"[0-9a-f]{40}", m)]


def _arrived(origin: Origin, local: Sequence[tuple]) -> bool:
    """Whether the store in use holds any of the workspace's commits that were looked for."""
    return any(origin._has(commit + "^{commit}") for commit, _ in local)


def _cuts(origin: Origin) -> int:
    """Places where the fetched history stops short, other than behind the workspace's version, which is
    where it was asked to stop. With the version found, they are the cut commits between it and the head:
    under each of them, published changes are missing. With no version found there is nothing to measure
    them against: any of them may be what keeps the workspace's version out of sight, or none."""
    marks = _marks(origin)
    if not marks or origin.status != "verified" or len(marks) > MAX_CUTS:
        return len(marks)
    code, out, _ = origin._git(["rev-list", f"{origin.base}..{origin.head}"])
    if code != 0:
        return len(marks)
    return len(set(marks).intersection(out.split()))


def _whole_held(origin: Origin) -> bool:
    """The store in use holds the history of the fixed head, and none of it cut."""
    got = origin._git(["rev-parse", "--verify", "--quiet", _HEAD + "^{commit}"])[1].strip()
    return got == origin.head and not (origin.repo / "shallow").exists()


def mend(origin: Origin, local: Sequence[tuple]) -> bool:
    """Fetch the whole history of the head already fixed, into a store of its own, and find the
    workspace's version in it again. The origin is asked for that head by its id and nothing is offered
    as already held, so nothing of the workspace is named for it. True when what is held afterwards is
    whole. When it cannot be had (no operation left, no time, too large, an origin that is itself cut
    short) what was fetched before stays as it was, and goes on saying that it has gaps.

    A whole history can be many times what was fetched by date, and how long it takes is not known
    beforehand. Inside an opening that was given a moment to end by, it is not started: what is there is
    handed over in time, gaps said, and the whole is fetched when something is asked for by name."""
    if not origin.gaps or origin.whole or not re.fullmatch(r"[0-9a-f]{40}", origin.head or ""):
        return not origin.gaps
    if origin.not_after is not None:
        origin.again = True
        return False
    kept = (origin.status, origin.base, origin.behind)
    origin.whole = True
    made = False
    try:
        if origin.repo.exists() and not (origin.repo / _DISCARDED).exists() and not _whole_held(origin):
            _remove(origin.repo)        # what an attempt that never ended left there is not built upon
        made = not origin.repo.exists()
        _start(origin)
        if made:
            code, _, err = origin._git(["fetch", "--quiet", "--no-tags", "--filter=blob:none", origin.url,
                                        "+" + origin.head + ":" + _HEAD], network=True,
                                       config=["-c", "fetch.negotiationAlgorithm=noop"])
            origin._note("whole history of " + origin.head[:12], code == 0, err)
            if code != 0:
                origin._discard()
                raise Refused("the declared origin could not be read")
            if not _whole_held(origin):
                origin._discard()
                raise Refused("the declared origin did not give the whole history of that head")
        _place(origin, local)
    except Refused as exc:
        if made:
            _remove(origin.repo)    # made for this attempt and holding nothing that was asked for
        origin.whole = False
        origin.status, origin.base, origin.behind = kept
        origin.again = False
        return False
    origin.gaps, origin.again = 0, False
    return True


def _require(origin: Origin) -> None:
    if origin.status != "verified":
        raise Refused("this workspace's version was not found in "
                      + ("the part of the declared origin's history that could be fetched" if origin.gaps
                         else "the declared origin's history"))


def later_changes(origin: Origin, paths: Sequence[str], limit: int = 12) -> dict:
    """Published changes after the workspace's version that touch `paths`,
    oldest first. A merge is among them only when what it left in those
    paths is in none of the lines it joined: then the merge is the change."""
    _require(origin)
    wanted = _paths(paths)
    span = f"{origin.base}..{origin.head}"
    code, count, _ = origin._git(["rev-list", "--count", span, "--", *wanted])
    if code != 0 or not count.strip().isdigit():
        raise Refused("the fetched history could not be read")
    if int(count) > MAX_LISTED:
        return {"origin": origin.url, "base": origin.base[:12], "behind": origin.behind, "gaps": origin.gaps, "again": origin.again, "paths": wanted,
                "total": int(count), "changes": [], "listed": False}
    code, out, _ = origin._git(["log", "--reverse", "--format=%H%x1f%ct%x1f%s%x1e", span, "--", *wanted])
    if code != 0:
        raise Refused("the fetched history could not be read")
    rows = []
    # A commit the history was cut at has nothing under it to be compared with: it would read as having
    # written every file it holds. It is a place where changes are missing, not one of them.
    cut = set(_marks(origin)) if origin.gaps else set()
    for record in out.split("\x1e"):
        parts = record.strip("\n").split("\x1f")
        if len(parts) == 3 and re.fullmatch(r"[0-9a-f]{40}", parts[0]) and parts[1].isdigit() and parts[0] not in cut:
            day = datetime.datetime.fromtimestamp(int(parts[1]), datetime.timezone.utc).date().isoformat()
            rows.append({"id": parts[0][:12], "date": day, "subject": _clean(parts[2], 120)})
    return {"origin": origin.url, "base": origin.base[:12], "behind": origin.behind, "gaps": origin.gaps, "again": origin.again, "paths": wanted,
            "total": len(rows), "changes": rows[:max(1, min(int(limit), 30))], "listed": True}


def _published(origin: Origin, commit: str) -> str:
    """The full id of a published change after the base, or a refusal."""
    if not _HEX.match(commit or ""):
        raise Refused("a change is named by its id")
    full = origin._git(["rev-parse", "--verify", "--quiet", commit + "^{commit}"])[1].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", full):
        raise Refused("no such change in the fetched history")
    inside = origin._git(["merge-base", "--is-ancestor", full, origin.head])[0] == 0
    after = origin._git(["rev-list", "--count", f"{origin.base}..{full}"])[1].strip()
    if not inside or not after.isdigit() or int(after) == 0:
        raise Refused("that is not a published change after this workspace's version")
    return full


def change(origin: Origin, commit: str, paths: Sequence[str], max_chars: int = 12_000) -> dict:
    """One published change: its patch for `paths`, and the names of everything else it touched."""
    _require(origin)
    wanted = _paths(paths)
    full = _published(origin, commit)
    parent = origin._git(["rev-parse", "--verify", "--quiet", full + "^1^{commit}"])[1].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", parent):
        raise Refused("the change before that one is outside what was fetched")
    code, names, _ = origin._git(["diff-tree", "-r", "-z", "--no-commit-id", "--name-only", parent, full])
    code2, raw, _ = origin._git(["diff-tree", "-r", "-z", "--no-commit-id", parent, full, "--", *wanted])
    if code != 0 or code2 != 0:
        raise Refused("the fetched history could not be read")
    fields = raw.split("\x00")
    ids: List[str] = []
    for meta, path in zip(fields[0::2], fields[1::2]):
        # A folder would stand for every file under it; what is brought and shown is what was named.
        if not meta.startswith(":") or path not in wanted:
            raise Refused("a path must name a file, not a folder")
        ids.extend(meta.split()[2:4])
    origin._bring(ids, "files of change " + full[:12])
    for blob in ids:
        size = origin._git(["cat-file", "-s", blob])[1].strip() if set(blob) != {"0"} else "0"
        if not size.isdigit() or int(size) > MAX_FILE_BYTES:
            raise Refused("a file of that change is too large to show")
    code, patch, _ = origin._git(["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-U3", parent, full, "--", *wanted])
    if code != 0:
        raise Refused("the patch of that change could not be read")
    code, head, _ = origin._git(["log", "-1", "--format=%ct%x1f%s", full])
    stamp, _, subject = head.strip().partition("\x1f")
    day = datetime.datetime.fromtimestamp(int(stamp), datetime.timezone.utc).date().isoformat() if stamp.isdigit() else ""
    patch = _CONTROL.sub(" ", patch)
    # Compare full paths before shortening them for display. Some of the
    # requested paths may not have changed at all.
    touched = [name for name in names.split("\x00") if name.strip()]
    others = [name for name in touched if name not in wanted]
    return {"origin": origin.url, "id": full[:12], "date": day, "subject": _clean(subject, 120), "paths": wanted,
            "also_touched": [_clean(name, 200) for name in others[:40]], "also_touched_total": len(others),
            "touched_total": len(touched),
            "patch": patch[:max_chars], "truncated": len(patch) > max_chars, "full_patch": patch[:MAX_FULL],
            "patch_chars": len(patch)}


def touched(origin: Origin, commit: str) -> List[str]:
    """The names of every file a published change touched. Asked of what was
    already fetched: names are in the history itself, nothing is brought."""
    _require(origin)
    full = _published(origin, commit)
    parent = origin._git(["rev-parse", "--verify", "--quiet", full + "^1^{commit}"])[1].strip()
    if not re.fullmatch(r"[0-9a-f]{40}", parent):
        raise Refused("the change before that one is outside what was fetched")
    code, names, _ = origin._git(["diff-tree", "-r", "-z", "--no-commit-id", "--name-only", parent, full])
    if code != 0:
        raise Refused("the fetched history could not be read")
    return [_clean(name, 200) for name in names.split("\x00") if name.strip()]


def current(origin: Origin, path: str, local_text: str, max_chars: int = 12_000) -> dict:
    """How the workspace's file differs from its latest published version. The
    comparison is made here; the workspace's text goes nowhere."""
    _require(origin)
    wanted = _paths([path])[0]
    entry = origin._git(["ls-tree", "-z", origin.head, "--", wanted])[1].split("\x00")[0]
    meta, _, name = entry.partition("\t")
    words = meta.split()
    if len(words) != 3 or name != wanted:
        return {"origin": origin.url, "path": wanted, "published": False}
    if words[1] != "blob" or not re.fullmatch(r"[0-9a-f]{40}", words[2]):
        raise Refused("a path must name a file, not a folder")
    blob = words[2]
    origin._bring([blob], "latest published " + wanted)
    size = origin._git(["cat-file", "-s", blob])[1].strip()
    if not size.isdigit() or int(size) > MAX_FILE_BYTES:
        raise Refused("the published file is too large to compare")
    code, data, _ = origin._git(["cat-file", "blob", blob], binary=True)
    if code != 0 or b"\x00" in data:
        raise Refused("the published file is not text")
    # Compared as they are; only what is shown is cleaned, or two different files could read as one.
    theirs = data.decode("utf-8", "replace").replace("\r\n", "\n")
    ours = (local_text or "").replace("\r\n", "\n")
    diff = _CONTROL.sub(" ", "\n".join(difflib.unified_diff(
        ours.split("\n"), theirs.split("\n"), "workspace/" + wanted, "published/" + wanted, n=3, lineterm="")))
    return {"origin": origin.url, "path": wanted, "published": True, "head": origin.head[:12], "same": ours == theirs,
            "diff": diff[:max_chars], "truncated": len(diff) > max_chars, "full_diff": diff[:MAX_FULL],
            "diff_chars": len(diff)}
