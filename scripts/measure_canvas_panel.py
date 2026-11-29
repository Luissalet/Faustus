"""Drive the actual embedded conversation panel and observe its native turn."""

from datetime import datetime
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from measure_canvas_turn import (
    INSTALLED_PORTS, SOURCE, STYLE, TASKS, call, json_response, objective,
    project, report, restore, source_state, trace_metrics, write_json,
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


def button_style(page, milliseconds=5000):
    frame = page.frame_locator("iframe:visible").first
    button = frame.locator("form#turno button[type=submit], form#turno input[type=submit]").first
    return button.evaluate("""element => {
      const css = getComputedStyle(element);
      return [css.backgroundColor, css.color, css.borderTopColor];
    }""", timeout=milliseconds)


def panel_turn(browser, canvas, canvas_url, baseline, kind, sample, output, index, deadline, timeout):
    ident = baseline["id"]
    current = restore(canvas, ident, baseline)
    original = source_state(current["files"])
    dest = output / f"{sample:02d}-{kind}"
    dest.mkdir()
    requests, errors, blocked = [], [], []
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
            if (trace["result"] or {}).get("reason") == "error":
                row["status"] = "panel_error"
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
        row.update(trace_metrics(events))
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


def matches_reference(row):
    calls = {name.rsplit("__", 1)[-1] for name in row["calls"]}
    return (row["status"] == "done" and row["objective"] and not row["approvals"]
            and {"lookup_tools", "skill_read"} <= calls
            and bool(calls & {"app_project_patch", "app_project_edit_source"}))


def run_panel(args, canvas, canvas_url, baseline, output):
    if not args.deadline:
        raise ValueError("Panel runs need an explicit local deadline")
    deadline = datetime.fromisoformat(args.deadline)
    index = output / "canvas-data" / "design" / "app-projects" / baseline["id"] / "project-index.json"
    if not index.is_file():
        raise FileNotFoundError("The synthetic project index was not found")
    qualification = output / "telefono"
    qualification.mkdir()
    rows = []
    with sync_playwright() as play:
        browser = play.chromium.launch(channel="chrome", headless=True, args=[
            "--headless=new", "--mute-audio", "--disable-gpu", "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        try:
            for sample in range(1, 6):
                if seconds_left(deadline) <= 1:
                    break
                row = panel_turn(browser, canvas, canvas_url, baseline, "telefono", sample,
                                 qualification, index, deadline, args.timeout)
                row["matches_reference"] = matches_reference(row)
                rows.append(row)
                report(qualification, rows)
                print("Qualification", sample, row["status"], row["objective"], row["matches_reference"], flush=True)
                if row["status"] != "done":
                    break
            passing = sum(row["matches_reference"] for row in rows)
            write_json(qualification / "resultado.json", {"matching": passing, "runs": rows})
            if len(rows) != 5 or passing < 3:
                print(f"Baseline held: {passing}/5 matched the native reference", flush=True)
                return
            destination = output.parent / "base-02"
            destination.mkdir()
            rows = []
            for sample in range(1, args.repeats + 1):
                for kind in TASKS:
                    if seconds_left(deadline) <= 1:
                        return
                    row = panel_turn(browser, canvas, canvas_url, baseline, kind, sample,
                                     destination, index, deadline, args.timeout)
                    rows.append(row)
                    report(destination, rows)
                    print("Baseline", sample, kind, row["status"], row["objective"], flush=True)
                    if row["status"] != "done":
                        return
        finally:
            browser.close()
            restore(canvas, baseline["id"], baseline)
