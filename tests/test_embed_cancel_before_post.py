"""Cancel while the panel is preparing a turn, including an in-flight POST."""
import os

import pytest

pytest.importorskip("playwright")


def test_cancel_during_context_capture_prevents_the_panel_post():
    from pathlib import Path
    from playwright.sync_api import sync_playwright

    root = Path(__file__).resolve().parents[1]
    bundle = Path(os.environ.get("AUD_COPILOT_BUNDLE") or root / "studio" / "embed" / "dist" / "faustus-embed.js")
    if not bundle.is_file():
        pytest.skip("build the panel first: node studio/embed/build.mjs")
    posted = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, args=["--disable-gpu", "--disable-background-networking", "--disable-extensions"]
        )
        try:
            page = browser.new_page()

            def fake_endpoint(route):
                request = route.request
                if request.url.endswith("/api/chat_stream"):
                    posted.append(request.method)
                    route.fulfill(status=503, content_type="application/json", body="{}")
                elif request.url.endswith("/api/hoard-copilot/conversations"):
                    route.fulfill(
                        status=200, json={"session_id": "fixture", "conversations": []}
                    )
                elif request.url.endswith("/"):
                    route.fulfill(status=200, content_type="text/html", body="<body></body>")
                else:
                    route.fulfill(status=200, json={"messages": [], "attachment_ids": []})

            page.route("https://copilot-audit.invalid/**", fake_endpoint)
            page.goto("https://copilot-audit.invalid/")
            page.add_script_tag(path=str(bundle), type="module")
            page.wait_for_function("Boolean(customElements.get('faustus-chat'))")
            page.evaluate(
                """
                () => {
                  const panel = document.createElement('faustus-chat');
                  panel.setAttribute('locale', 'en');
                  panel.server = location.origin;
                  panel.session = 'fixture';
                  panel.contextProvider = () => new Promise(resolve => {
                    window.releaseAuditContext = () => resolve({
                      origin: {app_id: 'canvas', data_space_id: 'space'}
                    });
                  });
                  document.body.append(panel);
                  window.auditSend = panel.send('Change the synthetic title');
                }
                """
            )
            page.wait_for_function("typeof window.releaseAuditContext === 'function'")
            page.get_by_role("button", name="Cancel", exact=True).click()
            page.evaluate("async () => { window.releaseAuditContext(); await window.auditSend; }")
        finally:
            browser.close()

    assert posted == []


def test_cancel_during_panel_post_restores_draft_and_retries_with_a_fresh_id():
    from pathlib import Path
    from playwright.sync_api import expect, sync_playwright

    root = Path(__file__).resolve().parents[1]
    bundle = Path(os.environ.get("AUD_COPILOT_BUNDLE") or root / "studio" / "embed" / "dist" / "faustus-embed.js")
    if not bundle.is_file():
        pytest.skip("build the panel first: node studio/embed/build.mjs")

    message = "Change the synthetic title"
    posts = []
    held = []
    stopped = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chrome", headless=True, args=["--disable-gpu", "--disable-background-networking", "--disable-extensions"]
        )
        try:
            page = browser.new_page()

            def finish_post(route, run_id):
                route.fulfill(
                    status=200, content_type="text/event-stream", body="data: [DONE]\n\n",
                    headers={"X-Odysseus-Run-Id": run_id},
                )

            def fake_endpoint(route):
                request = route.request
                if request.url.endswith("/api/chat_stream"):
                    posts.append(request.post_data_json)
                    if len(posts) == 1:
                        held.append(route)
                    else:
                        finish_post(route, "retry-run")
                elif request.url.endswith("/api/chat/stop/fixture"):
                    stopped.append(request.headers.get("x-odysseus-run-id"))
                    route.fulfill(status=200, json={"ok": True})
                elif request.url.endswith("/"):
                    route.fulfill(status=200, content_type="text/html", body="<body></body>")
                else:
                    route.fulfill(status=200, json={"messages": [], "attachment_ids": []})

            page.route("https://copilot-audit.invalid/**", fake_endpoint)
            page.goto("https://copilot-audit.invalid/")
            page.add_script_tag(path=str(bundle), type="module")
            page.wait_for_function("Boolean(customElements.get('faustus-chat'))")
            page.evaluate(
                """
                () => {
                  const panel = document.createElement('faustus-chat');
                  panel.setAttribute('locale', 'en');
                  panel.server = location.origin;
                  panel.session = 'fixture';
                  document.body.append(panel);
                }
                """
            )
            draft = page.get_by_role("textbox", name="Message", exact=True)
            send = page.get_by_role("button", name="Send message", exact=True)
            draft.fill(message)
            with page.expect_request("**/api/chat_stream"):
                send.click()
            page.get_by_role("button", name="Cancel", exact=True).click()
            assert len(held) == 1
            assert stopped == []
            finish_post(held.pop(), "cancelled-run")
            expect(draft).to_be_enabled()
            restored = draft.input_value()
            # If restoration regresses, retype so this run still checks idempotency.
            if restored != message:
                draft.fill(message)
            send.click()
            expect(draft).to_be_enabled()
        finally:
            browser.close()

    assert stopped == ["cancelled-run"]
    assert [post["message"] for post in posts] == [message, message]
    first_id, retry_id = (post["client_message_id"] for post in posts)
    assert (restored, bool(first_id and retry_id and first_id != retry_id)) == (message, True)
