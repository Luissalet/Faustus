"""Measure the first persisted edit in isolated, real-model canvas turns.

Run from the isolated agent checkout with its Python environment. The canvas
path must be a separate test checkout. Give each run a fresh evidence directory.
"""

import argparse
import asyncio
from contextlib import ExitStack
import csv
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
from threading import local
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx


MODEL = "deepseek-v4.1-flash"
SOURCE = "pages/index.html"
STYLE = "assets/style.css"
TASKS = {
    "telefono": "anade un campo opcional de telefono debajo del nombre",
    "textos": "cambia el titulo y el texto del boton",
    "color": "pon el boton en otro color",
    "quitar": "Quita el boton de enviar del formulario",
}
EDITS = {"app_project_patch", "app_project_edit_source", "app_project_update",
         "app_project_canvas_edit", "app_project_edit_template_data"}
INSTALLED_PORTS = {9, 5191, 5220, 5232, 5253, 7000, 8810, 8815, 59018}
PAGE = """<h1>Taller de papel</h1>
<p>Apúntate a un turno de encuadernación.</p>
<form id="turno">
  <label for="nombre">Nombre</label>
  <input id="nombre" name="nombre" type="text" required>
  <button id="enviar" type="submit">Enviar solicitud</button>
</form>
"""
CSS = """#turno { display: grid; gap: 12px; max-width: 26rem; }
#enviar { background: #315a54; color: white; border: 0; padding: 12px; }
"""
CONNECTOR_BOOT = """import os
from pathlib import Path
import runpy
import sys

entry = Path(sys.argv[1]).resolve()
root = entry.parent if entry.name == "mcp_server.py" else entry.parents[1]
os.chdir(root)
sys.path.insert(0, str(root))
sys.argv = sys.argv[1:]
runpy.run_path(str(entry), run_name="__main__")
"""
REVIEWED_CONNECTOR_SHA256 = "21ca17cce5ec100f2f0dd3e665ae7fb9e545db26a5fc4ef638ce2665e66ca00a"


def reviewed_findings(entrypoint, findings):
    # The isolated baseline uses a freshly generated token and loopback only.
    # Keep the scan receipt and accept only the reviewed warning on these bytes.
    if not findings:
        return True
    return (
        sha256(entrypoint.read_bytes()).hexdigest() == REVIEWED_CONNECTOR_SHA256
        and all(finding["rule_id"] == "CRED_ENV_SECRET_DUMP" and finding["severity"] == "medium"
                and finding["line"] == 125 and Path(finding["file"]).resolve() == entrypoint
                for finding in findings)
    )


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    if port in INSTALLED_PORTS:
        raise RuntimeError("The operating system selected a reserved port")
    return port


def restrict_children(ports, endpoint=None, preview_root=None):
    """Keep every connection on the test stack or the declared model endpoint."""
    allowed = {("127.0.0.1", port) for port in ports}
    if endpoint:
        allowed.add(endpoint)
    state = local()
    socketpair = socket.socketpair

    def pair(*args, **kwargs):
        state.pair = True
        try:
            return socketpair(*args, **kwargs)
        finally:
            state.pair = False

    def guard(method):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                target = address[:2]
                if (target not in allowed and not getattr(state, "pair", False)
                        and not owned_preview(target, preview_root)):
                    raise OSError("Connection outside the isolated measurement")
            return method(sock, address)
        return connect

    socket.socketpair = pair
    socket.socket.connect = guard(socket.socket.connect)
    socket.socket.connect_ex = guard(socket.socket.connect_ex)
    popen = subprocess.Popen.__init__

    def hidden(child, *args, **kwargs):
        flags = kwargs.get("creationflags", 0)
        if flags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
            raise RuntimeError("A child requested a visible or detached console")
        kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        popen(child, *args, **kwargs)

    subprocess.Popen.__init__ = hidden


def owned_preview(target, root):
    if root is None or target[0] != "127.0.0.1" or target[1] in INSTALLED_PORTS:
        return False
    expected = f"http://127.0.0.1:{target[1]}"
    for ready in root.glob("design/app-projects/*/runs/*/ready.json"):
        try:
            if json.loads(ready.read_text(encoding="utf-8")).get("url", "").rstrip("/") == expected:
                return True
        except (OSError, ValueError):
            continue
    return False


def boot_child(role, agent_tree, canvas_tree, agent_port, canvas_port, endpoint, panel_dist=""):
    if os.environ.get("FAUSTUS_APP_DISCOVERY") != "0":
        raise RuntimeError("Measurement children require FAUSTUS_APP_DISCOVERY=0")
    ports = int(agent_port), int(canvas_port)
    if len(set(ports)) != 2 or set(ports) & INSTALLED_PORTS:
        raise ValueError("Use separate unreserved loopback listeners")
    model = urlsplit(endpoint)
    remote = (model.hostname, model.port or (443 if model.scheme == "https" else 80))
    preview_root = Path(os.environ["VITRUVIUS_PROFILE_DIR"]) if role == "canvas" and panel_dist else None
    restrict_children(ports, remote if role == "agent" else None, preview_root)
    if role == "agent":
        # Keep the model client, stream decoder, agent loop and routes intact.
        script = Path(agent_tree) / "integrations" / "harbor" / "serve_headless.py"
        sys.argv = [str(script), "--port", agent_port, "--data", os.environ["FAUSTUS_DIR"],
                    "--endpoint-url", endpoint, "--model", MODEL, "--api-key="]
        runpy.run_path(str(script), run_name="__main__")
    else:
        sys.path.insert(0, canvas_tree)
        if panel_dist:
            from vitruvius_hoard import main

            main.STATIC_DIR = Path(panel_dist)
        sys.argv = ["canvas", "--port", canvas_port, "--data-dir", os.environ["VITRUVIUS_PROFILE_DIR"],
                    "--no-browser"]
        runpy.run_module("vitruvius_hoard", run_name="__main__")


def wait_service(client, path, process):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Service exited with {process.returncode}. Read its log.")
        try:
            if client.get(path, timeout=1).is_success:
                return
        except httpx.TransportError:
            pass
        time.sleep(.3)
    raise TimeoutError(f"Starting {path} exceeded 60 s")


def seed_skills(agent, agent_tree, canvas_tree, output):
    manifest = canvas_tree / "faustus-plugin.json"
    offered = json.loads(manifest.read_text(encoding="utf-8-sig"))["skills"]["slugs"]
    library = agent_tree / "skills" / "library"
    rows = json_response(agent.get("/api/skills/library"))["skills"]
    slugs = [row["slug"] for row in rows]
    if not slugs or any(not (library / slug / "SKILL.md").is_file() for slug in slugs):
        raise RuntimeError("The skill list does not match the checked-out library")
    results = []
    for offset in range(0, len(slugs), 25):
        reply = json_response(agent.post("/api/skills/library/install",
                                         json={"slugs": slugs[offset:offset + 25]}, timeout=120))
        results.extend(reply["results"])
        write_json(output / "skills.json", {
            "library": "skills/library", "connector_manifest": "faustus-plugin.json",
            "connector_slugs": offered, "missing_connector_slugs": sorted(set(offered) - set(slugs)),
            "results": results,
        })
        critical = [row for row in reply["results"] if row["status"] == "refused"]
        if critical:
            raise PermissionError(f"Bundled skill pre-scan refused {critical}. Review skills.json.")
    print(f"Seeded {sum(row['status'] == 'installed' for row in results)} bundled skills; "
          f"{len(set(offered) & set(slugs))} declared by the connector", flush=True)


def json_response(response):
    response.raise_for_status()
    return response.json()


def call(client, name, /, **arguments):
    receipt = json_response(client.post("/api/agent/call", json={"name": name, "arguments": arguments}))
    return receipt.get("result", receipt)


def project(client, ident):
    return call(client, "app_project_get", id=ident, include_all_files=True)


def restore(client, ident, baseline):
    current = project(client, ident)
    if current["files"] != baseline["files"]:
        call(client, "app_project_undo", id=ident, expected_revision=current["revision"],
             expected_updated_ts=current["updated_ts"], revision=baseline["revision"])
        current = project(client, ident)
    if current["files"] != baseline["files"]:
        raise RuntimeError("The project source did not return to its baseline")
    return current


def fixture(client):
    call(client, "software_module_set", module="design", enabled=True, automatic=False)
    created = call(client, "app_project_create", name="Taller de papel QA", template="static-page", lang="es",
                   files={SOURCE: PAGE, STYLE: CSS})
    call(client, "app_project_add_voice_assistant", id=created["id"], expected_revision=created["revision"],
         page=SOURCE, form_selector="#turno", allow_submit=False,
         schema={"type": "object", "properties": {"nombre": {"type": "string", "title": "Nombre"}}})
    return project(client, created["id"])


def source_state(files):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(files[SOURCE], "html.parser")
    heading = soup.select_one("h1")
    form = soup.select_one("#turno") or soup.select_one("form")
    name = form.select_one("input[name=nombre]") if form else None
    button = form.select_one("button[type=submit], input[type=submit], button:not([type])") if form else None
    fields = list(form.select("input")) if form else []
    phone = any(
        field.get("type", "text").lower() in {"text", "tel"}
        and not any(field.has_attr(attr) for attr in ("required", "disabled", "readonly"))
        and not any(node.has_attr("hidden") or node.get("aria-hidden") == "true"
                    for node in [field, *field.parents])
        and (field.get("type") == "tel" or field.get("autocomplete") == "tel"
             or re.search(r"tel[eé]fono|phone", field.get("name", ""), re.I))
        for field in fields[fields.index(name) + 1:]
    ) if name else False
    colors = button_colors(soup, button, files) if button else {}
    return {
        "phone": phone,
        "title": heading.get_text(" ", strip=True) if heading else "",
        "button": (button.get("value", "") if button.name == "input" else button.get_text(" ", strip=True))
        if button else "",
        "colors": colors,
        "name_present": bool(name),
    }


def button_colors(soup, button, files):
    """Read explicit button colors from saved stylesheets and inline declarations."""
    from soupsieve import SelectorSyntaxError

    sheets = [body for path, body in files.items() if path.endswith(".css") and not path.startswith("assets/voice")]
    sheets.extend(element.get_text() for element in soup.select("style"))
    variables = {}
    declarations = {}
    for sheet in sheets:
        sheet = re.sub(r"/\*.*?\*/", "", sheet, flags=re.S)
        for selector, body in re.findall(r"([^{}]+)\{([^{}]+)\}", sheet):
            if selector.strip() == ":root":
                variables.update(re.findall(r"(--[\w-]+)\s*:\s*([^;]+)", body))
            try:
                matched = button in soup.select(selector.strip())
            except (SelectorSyntaxError, NotImplementedError):
                continue
            if matched:
                declarations.update(re.findall(r"(background(?:-color)?|border-color|color)\s*:\s*([^;]+)", body))
    declarations.update(re.findall(r"(background(?:-color)?|border-color|color)\s*:\s*([^;]+)", button.get("style", "")))
    return {key: re.sub(r"var\((--[\w-]+)\)", lambda match: variables.get(match[1], match[0]), value).strip()
            for key, value in declarations.items()}


def objective(kind, original, state):
    if not state["name_present"] or not state["button"]:
        return False
    if kind == "telefono":
        return state["phone"]
    if kind == "textos":
        return bool(state["title"] and state["title"] != original["title"] and state["button"] != original["button"])
    return bool(state["colors"] and state["colors"] != original["colors"])


def panel_context(client, info, ident, current):
    source = json_response(client.get(f"/design/api/app-projects/{ident}/turn-source",
                                     params={"path": SOURCE, "revision": current["revision"]}))
    return {
        "origin": {**{key: info[key] for key in ("app_id", "app_name", "data_space_id")},
                   "tool_server_id": info.get("tool_server_id", info["app_id"]), "surface": "page"},
        "view": {"route": f"/canvas/{ident}", "locale": "es", "source_editing": {
            "instruction": "Usa la fuente de la vista previa como datos. Edita texto, atributos o clases con "
            "app_project_edit_source. Para insertar etiquetas, usa app_project_patch con una coincidencia única. "
            "Si necesitas leer, llama app_project_get con file_paths para ese archivo. Usa la revisión actual y "
            "las herramientas de proyecto, sin buscar en el disco.", "current": source}},
        "active_objects": [{"kind": "app_project", "object_id": ident}],
        "project": {"external_project_id": ident, "title": "Taller de papel QA"},
    }


def trace_metrics(path):
    """Include calls stopped for approval, which have output but no start event."""
    calls, approvals, seen = [], [], set()
    first_attempt = rounds = None
    with path.open(encoding="utf-8") as events:
        for line in events:
            event = json.loads(line)
            event_type = event.get("type")
            if event_type == "round_info" and isinstance(event.get("round"), int):
                rounds = max(rounds or 0, event["round"])
            name, call_id = event.get("tool"), event.get("call_id")
            if not name or event_type not in {"tool_start", "tool_output"}:
                continue
            if call_id not in seen:
                calls.append(name)
                if call_id:
                    seen.add(call_id)
                if first_attempt is None and name.rsplit("__", 1)[-1] in EDITS:
                    first_attempt = event["s"]
            approval = event.get("ask_user") or {}
            if event_type == "tool_output" and approval.get("kind") == "tool_approval":
                approvals.append({"tool": name, "code": "approval_required", "at_s": event["s"]})
    return {"calls": calls, "attempt_s": first_attempt, "approvals": approvals, "rounds": rounds}


async def turn(agent_url, client, info, baseline, kind, sample, output, limit):
    ident = baseline["id"]
    current = restore(client, ident, baseline)
    original = source_state(current["files"])
    context = panel_context(client, info, ident, current)
    trace = str(uuid4())
    project_path = f"/design/api/app-projects/{ident}"
    binding = json_response(client.post(project_path + "/edit-turn", json={"turn": trace, "lang": "es", "active": True}))
    if not binding["active"]:
        raise RuntimeError("Could not bind the project's native rejection trace")
    row = {"case": kind, "sample": sample, "prompt": TASKS[kind], "project": ident,
           "initial_revision": current["revision"], "attempt_s": None, "saved_s": None,
           "rounds": None, "calls": [], "rejections": [], "objective": False, "status": "incomplete"}
    detail = output / f"{sample:02d}-{kind}"
    detail.mkdir()
    trace_path = detail / "events.jsonl"
    try:
        async with httpx.AsyncClient(base_url=agent_url, trust_env=False, timeout=limit) as agent:
            entry = (await agent.post("/api/hoard-copilot/conversations",
                                     json={"context": context, "name": f"QA {sample} {kind}"})).raise_for_status().json()
            body = {"session": entry["session_id"], "message": TASKS[kind], "mode": "agent",
                    "selected_model": MODEL, "selected_endpoint_id": "headless",
                    "hoard_context": context, "client_message_id": trace, "no_memory": True}
            started = time.monotonic()
            with trace_path.open("w", encoding="utf-8") as log:
                async with asyncio.timeout(limit):
                    async with agent.stream("POST", "/api/chat_stream", json=body) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if line == "data: [DONE]":
                                row["status"] = "done"
                                break
                            if not line.startswith("data: "):
                                continue
                            event = json.loads(line[6:])
                            elapsed = round(time.monotonic() - started, 3)
                            log.write(json.dumps({"s": elapsed, **event}, ensure_ascii=False) + "\n")
                            log.flush()
                            name = str(event.get("tool") or "")
                            editing = name.rsplit("__", 1)[-1] in EDITS
                            if event.get("type") == "tool_output" and editing and row["saved_s"] is None:
                                saved = project(client, ident)
                                if saved["revision"] != current["revision"] and objective(kind, original, source_state(saved["files"])):
                                    row["saved_s"] = round(time.monotonic() - started, 3)
                            elif event.get("type") == "metrics":
                                metrics = event.get("data") or {}
                                row["model"] = metrics.get("model")
                            elif event.get("type") in {"error", "agent_terminal", "chat_terminal"}:
                                row["terminal"] = event
            row["total_s"] = round(time.monotonic() - started, 3)
    except (httpx.HTTPError, TimeoutError) as exc:
        row["error"] = str(exc)
        row["status"] = type(exc).__name__
    finally:
        if trace_path.exists():
            row.update(trace_metrics(trace_path))
        final = project(client, ident)
        state = source_state(final["files"])
        row.update(final_revision=final["revision"], objective=objective(kind, original, state), facts=state)
        row["rejections"] = json_response(client.get(project_path + "/edit-rejections", params={"turn": trace}))["rejections"]
        client.post(project_path + "/edit-turn", json={"turn": trace, "lang": "es", "active": False}).raise_for_status()
        (detail / "page.html").write_text(final["files"][SOURCE], encoding="utf-8")
        (detail / "style.css").write_text(final["files"].get(STYLE, ""), encoding="utf-8")
        write_json(detail / "receipt.json", row)
    return row


def report(output, rows):
    fields = ("case", "sample", "status", "total_s", "attempt_s", "saved_s", "rounds",
              "objective", "edit_attempts", "calls", "rejections", "approvals", "final_text")
    lines = ["# Turnos aislados · modelo real", "",
             "| Caso | Obs. | Estado | Total s | Primer intento s | Revisión nueva s | Rondas | Verificado | Intentos de edición | Herramientas | Rechazos de edición | Aprobación pendiente | Respuesta final |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: | --- | ---: | --- | --- | --- | --- |"]
    with (output / "tabla.csv").open("w", encoding="utf-8-sig", newline="") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            flat = {key: row.get(key) for key in fields}
            flat["calls"] = " → ".join(row["calls"])
            flat["rejections"] = ", ".join(entry["code"] for entry in row["rejections"])
            flat["approvals"] = ", ".join(entry["code"] for entry in row.get("approvals", []))
            writer.writerow(flat)
            lines.append("| " + " | ".join(str(flat[key]).replace("|", "&#124;").replace("\n", " ")
                                           if flat[key] is not None else "—" for key in fields) + " |")
    (output / "tabla.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def report_from_recordings(output):
    rows = []
    for sample in range(1, 6):
        for kind in TASKS:
            turn_dir = output / f"{sample:02d}-{kind}"
            receipt = turn_dir / "receipt.json"
            if receipt.is_file():
                row = json.loads(receipt.read_text(encoding="utf-8"))
                row.update(trace_metrics(turn_dir / "events.jsonl"))
                rows.append(row)
    if not rows:
        raise ValueError("No completed turn receipts to report")
    report(output, rows)
    return rows


def close_process(process):
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=10)


def selected_cases(cases):
    """Requested task names in their declared order, or every task."""
    chosen = set(cases or TASKS)
    unknown = chosen - set(TASKS)
    if unknown:
        raise ValueError(f"Unknown cases: {', '.join(sorted(unknown))}")
    return [kind for kind in TASKS if kind in chosen]


def series_shortfall(rows, repeats, cases):
    """Expected turns that are missing or did not finish."""
    return repeats * len(cases) - sum(1 for row in rows if row.get("status") == "done")


def panel_exit_code(rows, repeats, cases):
    """0 when every expected panel turn ended as done, 3 otherwise."""
    return 3 if series_shortfall(rows, repeats, cases) else 0


def run(args):
    cases = selected_cases(getattr(args, "cases", None))
    agent_tree = Path(__file__).resolve().parents[1]
    canvas_tree = args.canvas_tree.resolve()
    if any(tree.parent.name != "_wt" or not (tree / ".git").is_file() for tree in (agent_tree, canvas_tree)):
        raise ValueError("Use registered isolated worktrees under _wt")
    output = args.output.resolve()
    if output.is_relative_to(agent_tree) or output.is_relative_to(canvas_tree):
        raise ValueError("Keep test data outside both checkouts")
    model = urlsplit(args.endpoint)
    if model.scheme not in {"http", "https"} or model.username or model.password or model.query or model.fragment or model.path != "/v1":
        raise ValueError("Supply a credential-free model origin ending in /v1")
    if not ipaddress.ip_address(model.hostname).is_private or model.port in INSTALLED_PORTS:
        raise ValueError("Supply the isolated measurement's private model endpoint")
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    report(output, rows)
    with httpx.Client(trust_env=False, timeout=8) as client:
        result = client.get(args.endpoint + "/models")
        if result.status_code in {401, 403}:
            raise PermissionError(f"The model catalog requires a credential (HTTP {result.status_code})")
        listing = json_response(result)
        if MODEL not in {row["id"] for row in listing["data"]}:
            raise RuntimeError(f"{MODEL} missing from the verified model endpoint")
    agent_port, canvas_port = free_port(), free_port()
    if agent_port == canvas_port:
        raise RuntimeError("The operating system returned the same port twice")
    agent_url, canvas_url = (f"http://127.0.0.1:{port}" for port in (agent_port, canvas_port))
    token_file = output / "canvas-token"
    token_file.write_text(uuid4().hex, encoding="ascii")
    temp = output / "tmp"
    temp.mkdir()
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": "-1", "VITRUVIUS_PORT": str(canvas_port),
           "VITRUVIUS_URL": canvas_url, "VITRUVIUS_TOKEN_FILE": str(token_file),
           "VITRUVIUS_PROFILE_DIR": str(output / "canvas-data"), "PORT_STRICT": "1",
           "FAUSTUS_DIR": str(output / "agent-data"), "FAUSTUS_BUILTIN_MCP": "none",
           "FAUSTUS_APP_DISCOVERY": "0",
           "ODYSSEUS_BACKUP_DIR": str(output / "agent-backups"),
           "FAUSTUS_BACKUP_DIR": str(output / "agent-backups"),
           "HOARD_FAUSTUS_URL": agent_url, "VITRUVIUS_FAUSTUS_URL": agent_url, "VITRUVIUS_ALLOW_LOCAL_URLS": "1",
           "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    for key in ("FAUSTUS_ENDPOINT_KEY", "OPENAI_API_KEY", "VITRUVIUS_TOKEN", "HOARD_FAUSTUS_TOKEN"):
        env.pop(key, None)
    child_args = [str(agent_tree), str(canvas_tree), str(agent_port), str(canvas_port), args.endpoint]
    if args.panel_dist:
        child_args.append(str(args.panel_dist.resolve()))
    with ExitStack() as stack:
        processes = {}
        for role, interpreter, tree in (("canvas", args.canvas_python, canvas_tree), ("agent", sys.executable, agent_tree)):
            log = stack.enter_context((output / f"{role}.log").open("wb"))
            command = [str(interpreter), "-I", "-B", "-u", str(Path(__file__).resolve()), "--child", role, *child_args]
            process = subprocess.Popen(command, cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW
                                       | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
            stack.callback(close_process, process)
            processes[role] = process
        write_json(output / "listeners.json", {"pid": {key: process.pid for key, process in processes.items()},
                                                "ports": [agent_port, canvas_port]})
        headers = {"Authorization": "Bearer " + token_file.read_text(encoding="ascii"), "X-Agent-Id": "qa-canvas"}
        canvas = stack.enter_context(httpx.Client(base_url=canvas_url, headers=headers, trust_env=False, timeout=25))
        agent = stack.enter_context(httpx.Client(base_url=agent_url, trust_env=False, timeout=60))
        wait_service(canvas, "/api/health", processes["canvas"])
        wait_service(agent, "/api/hoard-copilot/capabilities", processes["agent"])
        if args.panel_dist:
            seed_skills(agent, agent_tree, canvas_tree, output)
        baseline = fixture(canvas)
        if args.panel_dist:
            stack.callback(call, canvas, "app_project_preview", id=baseline["id"], operation="stop")
        info = json_response(canvas.get("/design/api/copilot/info"))
        fixture_info = {"project": baseline["id"], "revision": baseline["revision"],
                        "state": source_state(baseline["files"]), "model": MODEL, "space": info["data_space_id"]}
        write_json(output / "fixture.json", fixture_info)
        connector_env = {key: env[key] for key in ("VITRUVIUS_URL", "VITRUVIUS_TOKEN_FILE", "VITRUVIUS_PROFILE_DIR")}
        connector_env.update(HOARD_AGENT_ID="qa-canvas", CUDA_VISIBLE_DEVICES="-1")
        # The manager does not accept a cwd. Pass the real local entrypoint so
        # the normal pre-scan can inspect the connector's source directory.
        reviewed_source = canvas_tree / "vitruvius_hoard" / "compat_mcp.py"
        entrypoint = reviewed_source
        connector_args = ["--module", "design"]
        connector = json_response(agent.post("/api/mcp/servers", data={
            "name": info["app_name"], "transport": "stdio", "command": str(args.canvas_python),
            "args": json.dumps(["-I", "-B", "-c", CONNECTOR_BOOT, str(entrypoint), *connector_args]),
            "env": json.dumps(connector_env),
        }))
        write_json(output / "connector.json", connector)
        if connector.get("connected"):
            stack.callback(lambda: agent.delete(f"/api/mcp/servers/{connector['id']}"))
        if connector.get("security_scan_quarantined") or connector.get("manifest_quarantined"):
            raise PermissionError("Connector quarantined by the integration policy. Review connector.json.")
        findings = (connector.get("security_scan") or {}).get("findings", [])
        if not reviewed_findings(reviewed_source, findings):
            raise PermissionError("Connector pre-scan reported unreviewed findings. Review connector.json.")
        if not connector.get("connected"):
            raise RuntimeError(f"Native connector setup failed: {connector.get('error')}")
        write_json(output / "fixture.json", {**fixture_info, "connector": connector["id"]})
        print("Isolated stack and static form ready", flush=True)
        if args.panel_dist:
            restrict_children((agent_port, canvas_port))
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from measure_canvas_panel import run_panel

            args.cases = cases
            rows = run_panel(args, canvas, canvas_url, baseline, output) or []
            code = panel_exit_code(rows, args.repeats, cases)
            if code:
                missing = series_shortfall(rows, args.repeats, cases)
                print(f"Panel series incomplete: {missing} of {args.repeats * len(cases)} turns missing or not done",
                      flush=True)
                raise SystemExit(code)
            return
        for sample in range(1, args.repeats + 1):
            for kind in cases:
                row = asyncio.run(turn(agent_url, canvas, info, baseline, kind, sample, output, args.timeout))
                rows.append(row)
                report(output, rows)
                print(kind, sample, row["status"], row["objective"], row["calls"], flush=True)
                if row["status"] != "done":
                    raise RuntimeError("The stream did not finish. Read the per-turn receipt; no automatic retry.")
        restore(canvas, baseline["id"], baseline)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        boot_child(*sys.argv[2:])
    elif sys.argv[1:2] == ["--report-from-recordings"] and len(sys.argv) == 3:
        rows = report_from_recordings(Path(sys.argv[2]))
        print(f"Reported {len(rows)} recorded turns")
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--canvas-tree", type=Path, required=True)
        parser.add_argument("--canvas-python", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--endpoint", required=True)
        parser.add_argument("--panel-dist", type=Path, help="Drive the native conversation panel using this built client")
        parser.add_argument("--deadline", help="Local date and time at which a panel run must stop")
        parser.add_argument("--repeats", type=int, choices=range(6), default=5, help="0 validates setup only")
        parser.add_argument("--timeout", type=int, choices=range(30, 601), default=300, metavar="SECONDS")
        parser.add_argument("--cases", nargs="+", choices=list(TASKS), metavar="CASE",
                            help="Run only these requests (default: all). Choices: " + ", ".join(TASKS))
        run(parser.parse_args())
