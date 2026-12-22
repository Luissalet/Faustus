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


_ELSEWHERE = r"""
const on = {}, kept = new Map(); let up = true;
globalThis.self = { addEventListener: (k, f) => { on[k] = f; }, location: { origin: 'https://home.example' },
  registration: { scope: 'https://home.example/', showNotification: async () => {} } };
const store = () => ({ match: async (k) => kept.get(k)?.clone(), put: async (k, r) => { kept.set(k, r); }, delete: async (k) => kept.delete(k) });
const one = store();
globalThis.caches = { open: async () => one, keys: async () => [] };
globalThis.fetch = async () => { if (!up) throw new TypeError('offline'); return new Response('the shell'); };
const push = async (url) => { const jobs = []; on.push({ waitUntil: (p) => jobs.push(p), data: { json: () => ({ title: 'x', url, kind: 'house', id: 'relay' }) } }); await Promise.all(jobs); };
const open = async (path) => { let out; on.fetch({ request: { url: 'https://home.example' + path, method: 'GET', mode: 'navigate' }, respondWith: (p) => { out = p; } }); const r = await out; return r.headers.get('location') || await r.text(); };
(async () => {
  (0, eval)(require('fs').readFileSync(0, 'utf8'));
  const seen = [await open('/chat/7')];                       // nobody said anything: the shell
  up = false; await push('https://other.example/');
  seen.push(await open('/chat/7?a=1'));                       // this address is off: the other one, on the same page
  up = true; seen.push(await open('/chat/7'));                // it answers again: here, and the other one is forgotten
  up = false; seen.push(await open('/chat/7'));
  await push('https://other.example/'); await push('/');      // back at home
  seen.push(await open('/chat/7'));
  console.log(JSON.stringify(seen));
})();
"""


def test_the_icon_opens_faustus_where_it_goes_on_while_this_address_is_off():
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    out = subprocess.run(["node", "-e", _ELSEWHERE], input=client.get("/sw.js").text, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    shell = "the shell"
    assert json.loads(out.stdout) == [shell, "https://other.example/chat/7?a=1", shell, shell, shell]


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
