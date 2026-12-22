"""routes/pwa_routes.py (lot P-B): `/sw.js` and `/manifest.webmanifest`,
served at the origin root, unauthenticated, with the headers a service
worker registration and an install prompt need.

Uses the real `app` (`from app import app`), the same "prove it against
app.py itself" shape `tests/test_l55_app_wiring.py` already uses, rather
than a bare FastAPI() with only this router mounted — that would prove the
routes exist but nothing about whether `AUTH_EXEMPT_EXACT` actually lets an
anonymous request through. No auth headers are sent at all: that is the
whole point of the test.
"""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from app import app

client = TestClient(app)

_WORKER = r"""
const on = {}, shown = [], opened = [], jobs = [];
globalThis.self = { addEventListener: (k, f) => { on[k] = f; }, location: { origin: 'https://faustus.example' },
  registration: { scope: 'https://faustus.example/', showNotification: async (title, options) => { shown.push({ title, ...options }); } } };
globalThis.clients = self.clients = { matchAll: async () => [], openWindow: async (url) => { opened.push(url); } };
const fire = async (kind, e) => { on[kind]({ waitUntil: (p) => jobs.push(p), ...e }); await Promise.all(jobs); };
(async () => {
  (0, eval)(require('fs').readFileSync(0, 'utf8'));
  const url = 'https://spark.example/v?aviso=1';
  await fire('push', { data: { json: () => ({ title: 'x', url, kind: 'house', id: '1', actions: [{ title: 'Reiniciar', url: url + '&hacer=restart' }, { title: 'broken' }] }) } });
  await fire('push', { data: { json: () => ({ title: 'y' }) } });
  const tap = (n, action) => fire('notificationclick', { action, notification: { ...n, close() {} } });
  await tap(shown[0], 'a0'); await tap(shown[0], ''); await tap(shown[1], '');
  console.log(JSON.stringify({ actions: shown[0].actions, opened }));
})();
"""


def test_sw_js_is_public_and_correctly_typed():
    resp = client.get("/sw.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/javascript")
    assert resp.headers["Service-Worker-Allowed"] == "/"
    assert b"addEventListener('push'" in resp.content


def test_a_button_of_a_notification_opens_its_own_address():
    """The worker's own handlers, run by node with the least of a browser around them."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    out = subprocess.run(["node", "-e", _WORKER], input=client.get("/sw.js").text, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    seen = json.loads(out.stdout)
    assert seen["actions"] == [{"action": "a0", "title": "Reiniciar"}]
    assert seen["opened"] == ["https://spark.example/v?aviso=1&hacer=restart", "https://spark.example/v?aviso=1", "https://faustus.example/"]


def test_manifest_webmanifest_is_public_and_correctly_typed():
    resp = client.get("/manifest.webmanifest")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/manifest+json")
    body = resp.json()
    assert body["display"] == "standalone"
    assert body["start_url"] == "/?source=pwa"
