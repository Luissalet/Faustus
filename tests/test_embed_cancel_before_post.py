"""Cancel pressed while the panel prepares a turn must stop it before the POST."""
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
