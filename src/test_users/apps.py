"""Throwaway instances of family apps, on this machine, with their own data folder and port.

A checkout is a folder with a ``faustus-plugin.json``. Its ``x-family.isolated_instance`` entry says how the
app takes another data folder and another port (the same entry the Hub reads for ``hub_isolated_app``). The
instance never learns where the real Hub or the real Faustus are, so nothing a test user does leaves it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.process_hidden import popen_hidden, run_hidden

logger = logging.getLogger(__name__)

MANIFEST = "faustus-plugin.json"
IS_WINDOWS = os.name == "nt"
#: An address nobody listens on: the isolated app finds no Hub and no Faustus.
NOWHERE = "http://127.0.0.1:9"
#: Apps whose manifest predates ``isolated_instance``: same variables their service reads.
_KNOWN = {
    "cyrano": {"data_env": "BOLTAGON_DATA_DIR", "port_env": "BOLTAGON_PORT"},
    "hyde": {"data_env": "HYDE_DATA_DIR", "port_env": "HYDE_PORT"},
}
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def clear(folder: Path) -> None:
    """Take a folder away whole. Windows does not remove what git keeps read-only, the objects of a repository, until it stops being so."""
    def unlock(action: Callable[[str], Any], path: str, _error: Any) -> None:
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            action(path)
        except OSError:
            pass
    if folder.exists():
        shutil.rmtree(folder, **{"onexc" if sys.version_info >= (3, 12) else "onerror": unlock})


class AppError(RuntimeError):
    """The app cannot be prepared or started; the message says why."""


@dataclass
class Checkout:
    folder: Path
    manifest: Dict[str, Any]

    @property
    def id(self) -> str:
        return str(self.manifest.get("id") or self.folder.name)

    @property
    def name(self) -> str:
        return str(self.manifest.get("name") or self.id)

    @property
    def app(self) -> Dict[str, Any]:
        return self.manifest.get("app") or {}

    @property
    def health_path(self) -> str:
        return str((self.app.get("health") or {}).get("path") or "/")

    @property
    def isolation(self) -> Dict[str, Any]:
        found = (self.manifest.get("x-family") or {}).get("isolated_instance")
        return found if isinstance(found, dict) else _KNOWN.get(self.id, {})

    def commit(self) -> str:
        try:
            out = run_hidden(["git", "-C", str(self.folder), "rev-parse", "HEAD"], capture_output=True,
                                 text=True, timeout=10)
            return out.stdout.strip() if out.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""


def read_checkout(folder: str | Path) -> Optional[Checkout]:
    path = Path(folder)
    try:
        data = json.loads((path / MANIFEST).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return Checkout(path.resolve(), data) if isinstance(data, dict) and data.get("id") else None


def find_checkouts(roots: List[str | Path]) -> Dict[str, Checkout]:
    """Every app under ``roots`` (a checkout itself, or a folder of checkouts). The first root wins."""
    found: Dict[str, Checkout] = {}
    for root in roots:
        base = Path(root)
        rows = [base] if (base / MANIFEST).is_file() else sorted(p for p in base.glob("*") if (p / MANIFEST).is_file())
        for row in rows:
            checkout = read_checkout(row)
            if checkout:
                found.setdefault(checkout.id, checkout)
    return found


# -- getting it ready ----------------------------------------------------------------------------------------------

def _digest(*files: Path) -> str:
    digest = hashlib.sha256()
    for item in files:
        if item.is_file():
            digest.update(item.name.encode() + b"\0" + item.read_bytes())
    return digest.hexdigest()[:20]


def tool(name: str) -> str:
    """A program of the PATH, or the Node that was placed next to Faustus when it moved to another machine."""
    found = shutil.which(name + ".cmd" if IS_WINDOWS and name == "npm" else name)
    beside = Path(sys.prefix).parent.parent / "node" / "bin" / name
    return found or (str(beside) if beside.is_file() else name)


def _path() -> str:
    node = Path(tool("node"))
    folders = os.environ.get("PATH", "")
    return f"{node.parent}{os.pathsep}{folders}" if node.is_absolute() and str(node.parent) not in folders.split(os.pathsep) else folders


def _run(cmd: List[str], cwd: Path, log: Path, *, timeout: int, env: Optional[Dict[str, str]] = None) -> None:
    with log.open("ab") as out:
        out.write(("\n$ " + " ".join(cmd) + "\n").encode())
        out.flush()
        try:
            done = run_hidden(cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  timeout=timeout, env={**os.environ, "PATH": _path(), **(env or {})})
        except subprocess.TimeoutExpired as exc:
            raise AppError(f"{cmd[0]} took more than {timeout} s; see {log}") from exc
        except OSError as exc:
            raise AppError(f"{cmd[0]}: {exc}") from exc
    if done.returncode:
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-6:]
        raise AppError(f"{' '.join(cmd[:3])} failed: " + " / ".join(tail)[-600:])


def _requirements(folder: Path) -> List[str]:
    listed = folder / "requirements.txt"
    if listed.is_file():
        rows = [line.split(" #")[0].strip() for line in listed.read_text(encoding="utf-8-sig").splitlines()]
        rows = [row for row in rows if row and not row.startswith(("#", "-"))
                and not re.match(r"(pytest|ruff|mypy)\b", row)]
        if rows:
            return rows
    try:
        project = tomllib.loads((folder / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    except (OSError, KeyError, ValueError):
        return []
    return list(project.get("dependencies") or [])


def _python_env(folder: Path, log: Path) -> Path:
    env = folder / ".venv"
    python = env / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")
    rows = _requirements(folder)
    if "httpx" not in "\n".join(rows):
        rows.append("httpx>=0.27")  # the family package every app carries needs it
    stamp = env / ".test-users"
    want = hashlib.sha256("\n".join(rows).encode()).hexdigest()[:20]
    if python.is_file() and stamp.is_file() and stamp.read_text().strip() == want:
        return python
    uv = shutil.which("uv")
    if not python.is_file():
        _run([uv, "venv", str(env)] if uv else [sys.executable, "-m", "venv", str(env)], folder, log, timeout=300)
    if rows:
        listed = env / "requirements.test-users.txt"
        listed.write_text("\n".join(rows) + "\n", encoding="utf-8")
        _run([uv, "pip", "install", "-p", str(python), "-r", str(listed)] if uv
             else [str(python), "-m", "pip", "install", "-q", "-r", str(listed)], folder, log, timeout=1500)
    # Apps launched with ``python -I`` do not look in the working folder.
    for site in env.glob("Lib/site-packages" if IS_WINDOWS else "lib/python*/site-packages"):
        (site / "test-users.pth").write_text(f"{folder}\nimport test_users_fence\n", encoding="utf-8")
    stamp.write_text(want)
    return python


def _node_projects(folder: Path) -> List[Path]:
    """The root project and the ones one level down that install on their own."""
    try:
        root = json.loads((folder / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        root = {}
    shared = {str(item).split("/")[0] for item in root.get("workspaces") or [] if isinstance(item, str)}
    nested = [item.parent for item in sorted(folder.glob("*/package-lock.json"))
              if (item.parent / "package.json").is_file() and item.parent.name not in shared | {"node_modules"}]
    return ([folder] if root else []) + nested


def _node_env(folder: Path, log: Path, rebuild: bool = False) -> None:
    package = json.loads((folder / "package.json").read_text(encoding="utf-8-sig"))
    npm = tool("npm")
    stamp = folder / "node_modules" / ".test-users"
    want = _digest(folder / "package.json", folder / "package-lock.json")
    if not (stamp.is_file() and stamp.read_text().startswith(want)):
        _run([npm, "ci" if (folder / "package-lock.json").is_file() else "install", "--no-audit", "--no-fund"],
             folder, log, timeout=1500)
        stamp.parent.mkdir(exist_ok=True)
        stamp.write_text(want)
    script = next((name for name in ("build", "build:web") if name in (package.get("scripts") or {})), None)
    built = want + " " + (Checkout(folder, {}).commit() or "-")
    if script and (rebuild or stamp.read_text().strip() != built and not _has_compiled_ui(folder)):
        _run([npm, "run", script], folder, log, timeout=1500, env={"CI": "1"})
        stamp.write_text(built)


def _has_compiled_ui(folder: Path) -> bool:
    """A compiled page that git tracks is the one the app ships; building it again would only dirty the checkout."""
    config = next(iter(sorted(folder.glob("vite.config.*"))), None)
    found = re.search(r"outDir:\s*['\"]([^'\"]+)['\"]", config.read_text(encoding="utf-8")) if config else None
    if not found:
        return False
    out_dir = found[1].lstrip("./") or "."
    try:
        out = run_hidden(["git", "-C", str(folder), "ls-files", f"{out_dir}/index.html"],
                             capture_output=True, text=True, timeout=20)
        return bool(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def prepare(checkout: Checkout, log: Path, *, rebuild: bool = False) -> Optional[Path]:
    """Install and compile what the app needs, once per version. Returns its Python, when it has one."""
    log.parent.mkdir(parents=True, exist_ok=True)
    if (checkout.app.get("launch_hint") or {}).get("opens_window"):
        raise AppError("This app only runs in its own window")
    if "unsupported" in checkout.isolation:
        raise AppError(str(checkout.isolation["unsupported"].get("en") or "This app cannot run isolated"))
    for project in _node_projects(checkout.folder):
        _node_env(project, log, rebuild)
    if _launches_node(checkout):
        return None
    return _python_env(checkout.folder, log)


def _fence(checkout: Checkout, python: Optional[Path]) -> None:
    """The fence is written on every start, so an old copy never lets an instance out."""
    if python is None:
        return
    env = Path(python).parent.parent
    sites = list(env.glob("Lib/site-packages" if IS_WINDOWS else "lib/python*/site-packages"))
    if not sites or not (sites[0] / "test-users.pth").is_file():
        raise AppError("This Python was not prepared for test instances")
    for site in sites:
        (site / "test_users_fence.py").write_bytes(Path(__file__).with_name("fence.py").read_bytes())
        (site / "test-users.pth").write_text(f"{checkout.folder}\nimport test_users_fence\n", encoding="utf-8")


def _launches_node(checkout: Checkout) -> bool:
    return str((checkout.app.get("launch_hint") or {}).get("executable") or "").endswith("node")


# -- running it ----------------------------------------------------------------------------------------------------

def free_port(first: int = 0, last: int = 0) -> int:
    for port in (range(first, last + 1) if first else (0,)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise AppError("No free port")


@dataclass
class Instance:
    checkout: Checkout
    folder: Path
    data: Path
    url: str
    token_file: Path
    log: Path
    process: Any = None
    started_s: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def token(self) -> str:
        for candidate in (self.token_file, self.data / "mcp-token", self.folder / "mcp-token"):
            try:
                return candidate.read_text(encoding="utf-8-sig").strip()
            except OSError:
                continue
        return ""

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def call(self, tool: str, arguments: Optional[Dict[str, Any]] = None, timeout: float = 45.0) -> Any:
        """One of the app's own tools, as any agent of the family would call it."""
        body = {"name": tool, "tool": tool, "arguments": arguments or {}, "caller": "test-users",
                "agent": "test-users", "reason": "Prepare or check a test user's errand"}
        status, answer = self.request("POST", "/api/agent/call", body, timeout=timeout, token=True)
        if status == 404 and str(answer.get("detail") or answer.get("error") if isinstance(answer, dict) else "") in ("", "Not Found", "not found"):
            status, answer = self.request("POST", f"/api/agent/{tool}", arguments or {}, timeout=timeout, token=True)
        if status is None or status >= 400 or (isinstance(answer, dict) and answer.get("ok") is False):
            raise AppError(f"{tool}: HTTP {status} {json.dumps(answer, ensure_ascii=False)[:300]}")
        if isinstance(answer, dict) and "result" in answer:
            return answer["result"]
        return answer

    def tools(self) -> List[Dict[str, Any]]:
        status, answer = self.request("GET", "/api/agent/tools", token=True)
        rows = answer.get("tools") if isinstance(answer, dict) else answer
        return rows if status == 200 and isinstance(rows, list) else []

    def request(self, method: str, path: str, body: Any = None, *, timeout: float = 20.0, token: bool = False):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token and self.token():
            headers["Authorization"] = f"Bearer {self.token()}"
        req = urllib.request.Request(self.url + path, method=method, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with _opener.open(req, timeout=timeout) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (OSError, ValueError):
            return None, None
        try:
            return status, json.loads(raw)
        except ValueError:
            return status, raw.decode("utf-8", "replace")

    def stop(self) -> None:
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        try:
            if IS_WINDOWS:
                run_hidden(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=20)
            else:
                os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill() if IS_WINDOWS else os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            except (OSError, subprocess.SubprocessError):
                logger.warning("test_users: %s (pid %s) did not stop", self.checkout.id, proc.pid)


def _expand(text: str, values: Dict[str, str], folder: Path) -> str:
    return re.sub(r"\{([A-Z_]+)\}", lambda m: values.get(m[1], str(folder) if m[1].endswith("_DIR") else m[0]), text)


def start(checkout: Checkout, work: Path, *, port: int = 0, python: Optional[Path] = None,
          wait_s: float = 0.0, on_wait: Optional[Callable[[], None]] = None) -> Instance:
    """Run the app on empty data inside ``work`` and wait until it answers its health check."""
    isolation = checkout.isolation
    if not isolation:
        raise AppError("The app does not say how to run apart from its real data (x-family.isolated_instance)")
    hint = checkout.app.get("launch_hint") or {}
    port = port or free_port()
    url = f"http://127.0.0.1:{port}"
    work.mkdir(parents=True, exist_ok=True)
    data = work / str(isolation.get("data_subdir") or "data")
    data.mkdir(exist_ok=True)
    token = data / "mcp-token"
    values = {"PORT": str(port), "DATA_DIR": str(data), "INSTANCE_DIR": str(work), "TOKEN_FILE": str(token),
              "APP_URL": url, "PYTHON": str(python or sys.executable), "FAUSTUS_PYTHON": str(python or sys.executable)}

    def expand(text: Any) -> str:
        return _expand(str(text), values, checkout.folder)

    argv = isolation.get("argv") or hint.get("argv") or []
    if isinstance(argv, str):
        argv = argv.split()
    executable = expand(hint.get("executable") or "{PYTHON}")
    if python and re.search(r"python(\.exe)?$", executable):
        executable = str(python)
    executable = tool(executable)
    env = {k: v for k, v in os.environ.items()
           if not re.match(r"(HOARD|FAUSTUS|ODYSSEUS|HF_|OPENAI|ANTHROPIC|XDG_|VIRTUAL_ENV|PYTHON)", k)}
    env.update({k: expand(v) for k, v in (hint.get("env") or {}).items()})
    env.update({"PATH": _path(), "HOME": str(work), "USERPROFILE": str(work), "APPDATA": str(work), "LOCALAPPDATA": str(work),
                "HOARD_HUB_URL": NOWHERE, "WRITER_HUB_URL": NOWHERE, "HOARD_HUB_DATA_DIR": str(work / "no-hub"),
                "HOARD_HUB_AUTOSTART": "0", "HOARD_EVENTS": "0", "FAUSTUS_URL": NOWHERE, "HOARD_NO_BROWSER": "1",
                "PORT_STRICT": "1", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
                "HOARD_FAUSTUS_URL": NOWHERE, re.sub(r"\W", "_", checkout.id.upper()) + "_FAUSTUS_URL": NOWHERE,
                "TEST_USERS_PORTS": str(port), "NODE_OPTIONS": f"--require {json.dumps(str(Path(__file__).with_name('fence.cjs')))}"})
    _fence(checkout, python)
    env.update({k: expand(v) for k, v in (isolation.get("env") or {}).items()})
    for key, value in (("data_env", data), ("port_env", port), ("token_env", token)):
        if isolation.get(key):
            env[isolation[key]] = str(value)
    log = work / "process.log"
    begun = time.monotonic()
    with log.open("ab") as out:
        kwargs: Dict[str, Any] = {"start_new_session": True} if not IS_WINDOWS else {"creationflags": 0x08000200}
        try:
            process = popen_hidden([executable, *map(expand, argv)], cwd=checkout.folder, env=env,
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kwargs)
        except OSError as exc:
            raise AppError(f"{executable}: {exc}") from exc
    instance = Instance(checkout, work, data, url, token, log, process)
    limit = wait_s or max(60.0, float((hint.get("readiness") or {}).get("timeout_s") or 30) * 2)
    while time.monotonic() - begun < limit:
        if process.poll() is not None:
            break
        status, _ = instance.request("GET", checkout.health_path, timeout=3)
        if status == 200:
            instance.started_s = round(time.monotonic() - begun, 1)
            return instance
        if on_wait:
            on_wait()
        time.sleep(0.25)
    tail = " / ".join(log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-6:])[-700:]
    instance.stop()
    raise AppError(f"{checkout.name} did not start in {limit:.0f} s: {tail or 'no output'}")
