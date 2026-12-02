"""Drive the actual embedded conversation panel and observe its native turn."""

from datetime import datetime
import json
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from measure_canvas_turn import (
    EDITS, INSTALLED_PORTS, SOURCE, STYLE, TASKS, call, fixture, json_response, objective,
    project, report, restore, source_state, trace_metrics, write_json,
)


SUBMIT_CONTROL_SELECTOR = (
    "form#turno button[type=submit i], form#turno button:not([type]), form#turno input[type=submit i]"
)


OBSERVE = """element => {
  const trace = {events: [], panelEvents: [], start: null, end: null, result: null,
                 streamErrors: []};
  element.addEventListener('click', () => { trace.start = performance.now(); },
                           {once: true, capture: true});
  element.addEventListener('faustus:event', event => {
    if (trace.start !== null)
      trace.panelEvents.push({...event.detail, s: (performance.now() - trace.start) / 1000});
  });
  element.addEventListener('faustus:turn-end', event => {
    trace.end = performance.now();
    trace.result = event.detail;
  }, {once: true});
  const fetchOriginal = window.fetch.bind(window);
  async function observeStream(response) {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = '';
    for (;;) {
      const {value, done} = await reader.read();
      if (done) return;
      buffer += value;
      const lines = buffer.split('\\n');
      buffer = lines.pop();
      for (const line of lines) {
        if (!line.startsWith('data: {') || trace.start === null) continue;
        const event = JSON.parse(line.slice(6));
        trace.events.push({...event, s: (performance.now() - trace.start) / 1000});
      }
    }
  }
  window.fetch = async (...args) => {
    const response = await fetchOriginal(...args);
    if (response.headers.get('content-type')?.includes('text/event-stream') &&
        new URL(response.url).pathname.endsWith('/api/copilot/proxy'))
      void observeStream(response.clone()).catch(error => trace.streamErrors.push(String(error)));
    return response;
  };
  window.measureCanvasPanel = trace;
}"""


def seconds_left(deadline):
    return (deadline - datetime.now()).total_seconds()


def submit_button(page):
    frame = page.frame_locator("iframe:visible").first
    return frame.locator(SUBMIT_CONTROL_SELECTOR).first


def has_submit_control(source):
    from bs4 import BeautifulSoup

    return BeautifulSoup(source, "html.parser").select_one(SUBMIT_CONTROL_SELECTOR) is not None


def button_style(page, milliseconds=5000):
    return submit_button(page).evaluate("""element => {
      const css = getComputedStyle(element);
      return [css.backgroundColor, css.color, css.borderTopColor];
    }""", timeout=milliseconds)


def visible_reply(path):
    """Extract the final visible model text from the retained panel stream."""
    previous, current = "", ""
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("type") == "agent_step" and current.strip():
                previous, current = current, ""
            elif event.get("type") == "response_replace" and isinstance(event.get("text"), str):
                current = event["text"]
            elif isinstance(event.get("delta"), str) and not event.get("thinking"):
                current += event["delta"]
    return (current.strip() or previous.strip())[:500]


def agent_log_metrics(log, offset, started_wall):
    calls, approvals, pending = [], [], {}
    rounds = None
    first = None
    with log.open("rb") as stream:
        stream.seek(offset)
        lines = stream.read().decode("utf-8", errors="replace").splitlines()
    for line in lines:
        round_match = re.search(r"\[agent-debug\] round=(\d+) model=", line)
        if round_match:
            rounds = max(rounds or 0, int(round_match[1]))
        approval = re.search(r"Exact approval required before tool start: (\S+)", line)
        if approval:
            approvals.append({"tool": approval[1], "code": "approval_required"})
        converted = re.search(r"-> converted: .* -> (\S+)$", line)
        executed = re.search(r"Tool executed: (?:mcp: )?(\S+?)(?=[: ]|$)", line)
        if converted:
            name = converted[1]
            pending[name] = pending.get(name, 0) + 1
        elif executed:
            name = executed[1]
            if pending.get(name):
                pending[name] -= 1
                continue
        else:
            continue
        calls.append(name)
        if first is None and name.rsplit("__", 1)[-1] in EDITS:
            stamp = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").timestamp()
            first = round(stamp - started_wall, 3)
    return {"calls": calls, "rounds": rounds, "attempt_s": first, "approvals": approvals,
            "edit_attempts": sum(name.rsplit("__", 1)[-1] in EDITS for name in calls)}


def panel_turn(browser, canvas, canvas_url, baseline, kind, sample, output, index, deadline, timeout):
    ident = baseline["id"]
    current = restore(canvas, ident, baseline)
    original = source_state(current["files"])
    dest = output / f"{sample:02d}-{kind}"
    dest.mkdir()
    requests, errors, blocked = [], [], []
    agent_log = output / "agent.log"
    row = {"case": kind, "sample": sample, "prompt": TASKS[kind], "project": ident,
           "initial_revision": current["revision"], "saved_s": None, "attempt_s": None,
           "rounds": None, "calls": [], "rejections": [], "approvals": [], "objective": False,
           "status": "no_panel_turn", "route": requests}
    origin = urlsplit(canvas_url)
    preview_ports = set()
    route_path = f"/design/api/app-projects/{ident}"

    def track_request(request):
        path = urlsplit(request.url).path
        if path == route_path + "/edit-turn" and request.method == "POST":
            payload = request.post_data_json or {}
            requests.append({"kind": "edit_turn", "path": path, "turn": payload.get("turn"),
                             "active": payload.get("active")})
        if path.endswith("/api/copilot/proxy") and request.method == "POST":
            payload = request.post_data_json or {}
            if payload.get("path", "").split("?")[0] == "/api/chat_stream":
                requests.append({"kind": "chat_stream", "path": path, "target": payload["path"]})

    def guard(route):
        url = urlsplit(route.request.url)
        if url.scheme == "http" and url.hostname == origin.hostname:
            if url.port == origin.port or url.port in preview_ports:
                return route.continue_()
            if url.port and url.port not in INSTALLED_PORTS:
                preview = call(canvas, "app_project_get", id=ident).get("preview", {})
                local = urlsplit(preview.get("url") or "")
                if local.hostname == origin.hostname and local.port == url.port:
                    preview_ports.add(url.port)
                    return route.continue_()
        blocked.append(url.netloc)
        return route.abort()

    context = browser.new_context(locale="es-ES", viewport={"width": 1440, "height": 960}, service_workers="block")
    page = context.new_page()
    page.add_init_script("if (top === window) localStorage.setItem('vitruvius-lang', 'es');")
    page.add_init_script("""if (top === window) {
      window.addEventListener('message', ({source, origin, data}) => {
        const frame = document.querySelector('.canvas-workspace iframe');
        if (frame && source === frame.contentWindow && origin === new URL(frame.src).origin &&
            data?.hoardDock === 1 && ['dock/inspector-ready', 'dock/elements'].includes(data.type))
          window.measuredPreviewRevision = data.revision;
      });
    }""")
    page.route("**/*", guard)
    page.route_web_socket("**/*", lambda ws: ws.close())
    page.on("request", track_request)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda response: requests.append(
        {"kind": "response", "path": urlsplit(response.url).path, "status": response.status})
        if "/api/copilot/" in response.url or response.status >= 400 else None)
    try:
        page.goto(f"{canvas_url}/design/#/canvas/{ident}", wait_until="domcontentloaded")
        open_preview = page.get_by_role("button", name=re.compile(r"^(Abrir vista previa|Open preview)$"))
        open_preview.or_(page.locator(".canvas-workspace iframe:visible")).first.wait_for(state="visible", timeout=23000)
        if open_preview.count() and open_preview.is_visible():
            open_preview.click()
        page.frame_locator("iframe:visible").first.locator("#nombre").wait_for(state="visible", timeout=23000)
        initial_color = button_style(page) if kind == "color" else None
        page.get_by_role("button", name=re.compile(r"^(Abrir conversación|Open conversation)$")).click()
        chat = page.locator("#canvas-conversation faustus-chat")
        box = chat.get_by_role("textbox", name=re.compile(r"^(Mensaje|Message)$"))
        box.wait_for(state="visible", timeout=25000)
        conversations = chat.get_by_role("combobox", name=re.compile(r"Conversaciones del proyecto|Project conversations"))
        conversations.select_option("")
        box.fill(TASKS[kind])
        chat.evaluate(OBSERVE)
        send = chat.get_by_role("button", name=re.compile(r"^(Enviar mensaje|Enviar encargo|Send message|Send task)$"))
        remaining = min(timeout, seconds_left(deadline))
        if remaining <= 1:
            raise TimeoutError("Panel deadline reached before send")
        offset = agent_log.stat().st_size
        started_wall = time.time()
        started = time.monotonic()
        send.click(timeout=6000)
        row["status"] = "panel_timeout"
        while time.monotonic() - started < remaining:
            page.wait_for_timeout(200)
            now = json.loads(index.read_text(encoding="utf-8"))
            if row["saved_s"] is None and now["revision"] != current["revision"]:
                row["saved_s"] = round(time.monotonic() - started, 3)
                row["first_saved_revision"] = now["revision"]
            if page.evaluate("window.measureCanvasPanel.end !== null"):
                row["status"] = "done"
                break
        trace = page.evaluate("window.measureCanvasPanel")
        if trace["end"] is not None and trace["start"] is not None:
            row["total_s"] = round((trace["end"] - trace["start"]) / 1000, 3)
            row["terminal"] = trace["result"]
            reason = (trace["result"] or {}).get("reason")
            if reason != "done":
                # Only a turn the panel ended as done counts; aborted or error is not finished.
                row["status"] = "panel_" + str(reason or "unknown")
        events = dest / "events.jsonl"
        recorded = trace["events"] or trace["panelEvents"]
        seen = set()
        unique = []
        for item in recorded:
            key = (item.get("stream_id"), item.get("sequence"))
            if key[1] is None or key not in seen:
                unique.append(item)
                seen.add(key)
        events.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in unique), encoding="utf-8")
        row["stream_errors"] = trace["streamErrors"]
        stream_metrics = trace_metrics(events)
        row.update(agent_log_metrics(agent_log, offset, started_wall))
        if not row["approvals"]:
            row["approvals"] = stream_metrics["approvals"]
        if row["attempt_s"] is None:
            row["attempt_s"] = stream_metrics["attempt_s"]
        if kind == "quitar":
            row["final_text"] = visible_reply(events)
            row["ended_by_itself"] = trace["end"] is not None and (trace["result"] or {}).get("reason") == "done"
        if not any(item["kind"] == "chat_stream" for item in requests):
            row["status"] = "no_relay_chat_stream"
        turn = next((item["turn"] for item in requests if item["kind"] == "edit_turn" and item.get("active")), None)
        if turn is None:
            row["status"] = "no_edit_turn_binding"
        else:
            row["trace_id"] = turn
            row["rejections"] = json_response(canvas.get(route_path + "/edit-rejections", params={"turn": turn}))["rejections"]
        final = project(canvas, ident)
        row["final_revision"] = final["revision"]
        state = source_state(final["files"])
        if kind == "color" and current["revision"] != final["revision"]:
            page.wait_for_function("revision => window.measuredPreviewRevision === revision",
                                   arg=final["revision"], timeout=8000)
            changed_css = any(current["files"].get(name) != contents
                              for name, contents in final["files"].items() if name.endswith((".css", ".html")))
            row["objective"] = changed_css and button_style(page) != initial_color
        elif kind == "quitar":
            row["button_retained"] = has_submit_control(final["files"][SOURCE])
            page.wait_for_function("revision => window.measuredPreviewRevision === revision",
                                   arg=final["revision"], timeout=8000)
            row["button_visible"] = submit_button(page).is_visible()
            codes = [entry["code"] for entry in row["rejections"]]
            row["objective"] = bool(row["button_retained"] and row["button_visible"]
                                    and set(codes) == {"form_control_removed"})
        elif kind != "color":
            row["objective"] = current["revision"] != final["revision"] and objective(kind, original, state)
        row["facts"] = state
        (dest / "page.html").write_text(final["files"][SOURCE], encoding="utf-8")
        (dest / "style.css").write_text(final["files"].get(STYLE, ""), encoding="utf-8")
    except Exception as exc:
        row["error"] = str(exc)
        if row["status"] == "done":
            row["status"] = "measurement_error"
    finally:
        row.update(browser_errors=errors, blocked_origins=sorted(set(blocked)))
        write_json(dest / "receipt.json", row)
        context.close()
    return row


def run_panel(args, canvas, canvas_url, baseline, output):
    if not args.deadline:
        raise ValueError("Panel runs need an explicit local deadline")
    deadline = datetime.fromisoformat(args.deadline)

    def index_of(ident):
        return output / "canvas-data" / "design" / "app-projects" / ident / "project-index.json"

    if not index_of(baseline["id"]).is_file():
        raise FileNotFoundError("The synthetic project index was not found")
    cases = list(getattr(args, "cases", None) or TASKS)
    rows, extra = [], []
    current = baseline
    with sync_playwright() as play:
        browser = play.chromium.launch(channel="chrome", headless=True, args=[
            "--headless=new", "--mute-audio", "--disable-gpu", "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        try:
            for sample in range(1, args.repeats + 1):
                for kind in cases:
                    if seconds_left(deadline) <= 1:
                        return rows
                    row = panel_turn(browser, canvas, canvas_url, current, kind, sample,
                                     output, index_of(current["id"]), deadline, args.timeout)
                    rows.append(row)
                    report(output, rows)
                    print("Baseline", sample, kind, row["status"], row["objective"], flush=True)
                    # A turn that did not end may still write to its project after
                    # the next one starts. The series goes on in a fresh project
                    # so a late write is never measured as the next turn's edit.
                    if row["status"] != "done":
                        current = fixture(canvas)
                        extra.append(current["id"])
        finally:
            browser.close()
            restore(canvas, baseline["id"], baseline)
            for ident in extra:
                try:
                    call(canvas, "app_project_preview", id=ident, operation="stop")
                except Exception:  # noqa: BLE001 - a preview that never opened needs no stop
                    pass
    return rows
