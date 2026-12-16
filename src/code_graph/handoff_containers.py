"""src/code_graph/handoff_containers.py -- the container half of a client handoff.

When the repository carries a Dockerfile or a compose file, its instructions are
worth no more than anyone else's until somebody builds and starts them. These
steps do it on the verifying machine's container engine and leave nothing
behind:

* the build context is the throwaway copy `handoff` already made;
* images, containers, networks and volumes get a name of their own for the run
  and are removed at the end, whatever happened;
* published ports are moved to free ones on the loopback address, so a service
  already listening on this machine is neither disturbed nor mistaken for the
  one being checked;
* a compose file that mounts folders outside the repository, or uses volumes or
  networks that exist before it, is not started: that would touch data that is
  not part of the delivery. The step says so.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

#: A build downloads a base image and the dependencies; the caller's limit still
#: wins when it is longer.
MIN_TIMEOUT_S = 300.0
_PROBE_S = 45.0
_PLACEHOLDER = "changeme"

Run = Callable[..., Tuple[int, str, float, bool]]


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app"


def plan(files: Any, name: str, env: Sequence[Dict[str, Any]], step: Callable[..., Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The container steps this repository supports, as its reader would type them."""
    steps: List[Dict[str, Any]] = []
    image = _slug(name)
    dockerfile = next((p for p in ("Dockerfile", "docker/Dockerfile") if p in files.paths), None)
    if dockerfile:
        option = "" if dockerfile == "Dockerfile" else f" -f {dockerfile}"
        exposed, line = None, 1
        for i, text in enumerate(files.lines(dockerfile), 1):
            m = re.match(r"^\s*EXPOSE\s+(\d+)", text, re.I)
            if m:
                exposed, line = int(m.group(1)), i
        required = [e["name"] for e in env if e.get("required")]
        steps.append(step("containers", "Build the image", f"docker build -t {image}{option} .", f"{dockerfile}:1",
                          kind="docker_build", dockerfile=dockerfile))
        command = f"docker run --rm{f' -p {exposed}:{exposed}' if exposed else ''}" \
            + "".join(f" -e {n}={_PLACEHOLDER}" for n in required) + f" {image}"
        steps.append(step("containers", "Start the image", command, f"{dockerfile}:{line}", kind="docker_run",
                          port=exposed, env_names=required))
    compose = next((p for p in ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml") if p in files.paths), None)
    if compose:
        steps.append(step("containers", "Start the services together", "docker compose up -d --build", f"{compose}:1",
                          kind="compose", compose_file=compose))
    return steps


def engine(run: Run, cwd: str, env: Dict[str, str]) -> str:
    """"" when a container engine answers, or why it cannot be used."""
    if not shutil.which("docker"):
        return "no container engine is installed on the verifying machine"
    code, out, _secs, _late = run(["docker", "version", "--format", "{{.Server.Os}}"], cwd, env, 20)
    if code != 0:
        return "the container engine is installed but not running on the verifying machine"
    return "" if "linux" in out.lower() else f"the container engine runs {out.strip()[:20]} containers here"


class Containers:
    """Runs the planned steps and cleans up after itself."""

    def __init__(self, work: str, env: Dict[str, str], timeout: float, run: Run,
                 free_port: Callable[[], int], probe: Callable[[int, float], Tuple[Optional[str], str]]):
        self.work, self.env, self.run, self.free_port, self.probe = work, env, run, free_port, probe
        self.timeout = max(timeout, MIN_TIMEOUT_S)
        self.tag = f"handoff-{uuid.uuid4().hex[:10]}"
        self.built = False
        self.unavailable: Optional[str] = None

    def execute(self, step: Dict[str, Any]) -> Dict[str, Any]:
        """`{verdict, reason, exit_code, output, seconds, url?, note?}` of one step."""
        if self.unavailable is None:
            self.unavailable = engine(self.run, self.work, self.env)
        if self.unavailable:
            return {"verdict": "not run", "reason": self.unavailable}
        return {"docker_build": self._build, "docker_run": self._start, "compose": self._compose}[step["kind"]](step)

    def _result(self, verdict: str, reason: str, code: Optional[int], out: str, secs: float, **extra: Any) -> Dict[str, Any]:
        return {"verdict": verdict, "reason": reason, "exit_code": code, "output": out, "seconds": secs, **extra}

    def _build(self, step: Dict[str, Any]) -> Dict[str, Any]:
        code, out, secs, late = self.run(["docker", "build", "-t", self.tag, "-f", step["dockerfile"], "."],
                                         self.work, self.env, self.timeout)
        self.built = code == 0
        return self._result("verified" if self.built else "failed",
                            "timed out" if late else ("" if self.built else f"exit code {code}"), code, out, secs)

    def _start(self, step: Dict[str, Any]) -> Dict[str, Any]:
        if not self.built:
            return {"verdict": "not run", "reason": "the image was not built"}
        t0, port = time.time(), self.free_port()
        publish = ["-p", f"127.0.0.1:{port}:{step['port']}"] if step.get("port") else []
        variables = [x for n in step.get("env_names") or [] for x in ("-e", f"{n}={self.env.get(n) or _PLACEHOLDER}")]
        code, out, _secs, _late = self.run(["docker", "run", "-d", "--name", self.tag, *publish, *variables, self.tag],
                                           self.work, self.env, 60)
        if code != 0:
            return self._result("failed", f"exit code {code}", code, out, time.time() - t0)
        url, how, state = None, "", "running 0"
        deadline = t0 + (_PROBE_S if publish else 6)
        while time.time() < deadline:
            _c, state, _s, _l = self.run(["docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", self.tag],
                                         self.work, self.env, 20)
            if not state.strip().startswith("running"):
                break
            if publish:
                url, how = self.probe(port, deadline)
                if url:
                    break
            time.sleep(0.5)
        _c, logs, _s, _l = self.run(["docker", "logs", "--tail", "40", self.tag], self.work, self.env, 20)
        secs, (status, _, exit_code) = time.time() - t0, state.strip().partition(" ")
        if url:
            return self._result("verified", f"answered {how} on the port the image exposes", None, logs, secs)
        if status == "exited":
            ok = exit_code.strip() == "0"
            return self._result("verified" if ok else "failed", "ran to completion with exit code 0" if ok
                                else f"the container exited with code {exit_code.strip()}", int(exit_code or 1), logs, secs)
        if not publish:
            return self._result("verified", "the container stayed up; the image exposes no port to ask", None, logs, secs)
        return self._result("failed", f"no HTTP answer on the exposed port within {int(_PROBE_S)} s", None, logs, secs)

    # ── compose ──────────────────────────────────────────────────────────

    def isolated(self, config: Dict[str, Any]) -> Tuple[Dict[str, Any], str, Dict[str, List[int]]]:
        """(the compose project to run here, why it must not run, {service: container ports})."""
        root = os.path.normcase(os.path.realpath(self.work))
        ports: Dict[str, List[int]] = {}
        for kind in ("volumes", "networks"):
            for key, spec in (config.get(kind) or {}).items():
                if isinstance(spec, dict):
                    if spec.get("external"):
                        return config, f"it uses the existing {kind[:-1]} `{key}`, which belongs to this machine", {}
                    spec.pop("name", None)
        for service, spec in (config.get("services") or {}).items():
            spec.pop("container_name", None)
            if spec.get("network_mode") == "host" or spec.get("privileged"):
                return config, f"service `{service}` asks for this machine's network or privileges", {}
            for mount in spec.get("volumes") or []:
                if isinstance(mount, dict) and mount.get("type") == "bind":
                    source = os.path.normcase(os.path.realpath(str(mount.get("source") or "")))
                    if source != root and not source.startswith(root + os.sep):
                        return config, f"service `{service}` mounts a folder outside the repository ({mount.get('target')})", {}
            moved = []
            for entry in spec.get("ports") or []:
                if isinstance(entry, dict) and entry.get("target") and entry.get("published"):
                    moved.append({**{k: v for k, v in entry.items() if k != "published"}, "host_ip": "127.0.0.1",
                                  "published": str(self.free_port())})
                    ports.setdefault(service, []).append(int(moved[-1]["published"]))
            if "ports" in spec:
                spec["ports"] = moved
        config.pop("name", None)
        return config, "", ports

    def _compose(self, step: Dict[str, Any]) -> Dict[str, Any]:
        base = ["docker", "compose", "-p", self.tag]
        code, out, secs, _late = self.run([*base, "-f", step["compose_file"], "config", "--format", "json"], self.work, self.env, 60)
        try:
            config = json.loads(out[out.index("{"):out.rindex("}") + 1]) if code == 0 else None
        except ValueError:
            config = None
        if not isinstance(config, dict):
            return self._result("failed", "the compose file is not valid as it is delivered", code, out, secs)
        config, refusal, ports = self.isolated(config)
        if refusal:
            return {"verdict": "not run", "reason": refusal}
        path = os.path.join(self.work, "handoff-check.compose.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(config, handle)
        files, t0 = [*base, "-f", path], time.time()
        try:
            code, out, _secs, late = self.run([*files, "up", "-d", "--build"], self.work, self.env, self.timeout)
            if code != 0:
                return self._result("failed", "timed out" if late else f"exit code {code}", code, out, time.time() - t0)
            answers: Dict[str, str] = {}
            states: Dict[str, str] = {}
            deadline = time.time() + _PROBE_S
            while time.time() < deadline:
                states = self._states(files)
                for service, published in ports.items():
                    if service not in answers:
                        for port in published:
                            url, how = self.probe(port, deadline)
                            if url:
                                answers[service] = how
                if any(s.startswith("exited") and not s.endswith(" 0") for s in states.values()):
                    break
                if set(answers) >= set(ports) and not any("starting" in s for s in states.values()):
                    if ports or time.time() - t0 > 6:
                        break
                time.sleep(1.0)
            _c, logs, _s, _l = self.run([*files, "logs", "--no-color", "--tail", "15"], self.work, self.env, 30)
            secs = time.time() - t0
            down = [f"{n} ({s})" for n, s in states.items()
                    if not (s.startswith("running") or s == "exited 0") or "unhealthy" in s]
            if down or not states:
                return self._result("failed", "not every service stayed up: " + (", ".join(down) or "none was created"), None, logs, secs)
            said = ", ".join(f"`{s}` answered {h}" for s, h in answers.items())
            quiet = [s for s in ports if s not in answers]
            reason = f"{len(states)} service(s) up" + (f"; {said}" if said else "") \
                + (f"; no HTTP answer from {', '.join(f'`{s}`' for s in quiet)} (it may speak another protocol)" if quiet else "")
            return self._result("verified", reason, 0, logs, secs,
                                note="checked with free ports on this machine instead of the published ones")
        finally:
            self.run([*files, "down", "-v", "--remove-orphans", "--rmi", "local", "-t", "5"], self.work, self.env, 120)

    def _states(self, files: List[str]) -> Dict[str, str]:
        _code, out, _secs, _late = self.run([*files, "ps", "-a", "--format", "json"], self.work, self.env, 30)
        rows: List[Dict[str, Any]] = []
        for line in out.splitlines():
            try:
                value = json.loads(line)
            except ValueError:
                continue
            rows.extend(value if isinstance(value, list) else [value])
        return {str(r.get("Service")): " ".join(x for x in (
            str(r.get("State") or ""), str(r.get("ExitCode")) if r.get("State") == "exited" else "", str(r.get("Health") or "")) if x)
            for r in rows if isinstance(r, dict) and r.get("Service")}

    def close(self) -> None:
        """Remove what `docker_build` and `docker_run` created."""
        if self.unavailable or self.unavailable is None:
            return
        self.run(["docker", "rm", "-f", self.tag], self.work, self.env, 60)
        if self.built:
            self.run(["docker", "rmi", "-f", self.tag], self.work, self.env, 60)


__all__ = ["plan", "engine", "Containers", "MIN_TIMEOUT_S"]
