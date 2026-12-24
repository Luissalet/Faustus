/* home.js: every mini app and the box to ask for one. The Hub opens it with ?job= while it makes one; on a phone it is an app of its own. */
(() => {
  'use strict';
  const Q = new URLSearchParams(location.search), root = document.documentElement, chosen = () => { try { return localStorage.getItem('faustus_studio_lang'); } catch (e) { return null; } }, es = !(Q.get('lang') || chosen() || navigator.language || 'es').startsWith('en'), LANG = es ? 'es' : 'en', tr = (a, b) => (es ? a : b);
  const el = (tag, props, ...kids) => { const e = document.createElement(tag); for (const k in props || {}) { const v = props[k]; if (v === undefined || v === null || v === false) continue; if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else e.setAttribute(k, v === true ? '' : v); } kids.flat().forEach((c) => c !== null && c !== undefined && c !== false && e.append(c.nodeType ? c : String(c))); return e; };
  const btn = (text, onclick, cls = '') => el('button', { type: 'button', class: 'h-btn ' + cls, onclick }, text);
  const icon = (name) => { const m = `url("/api/miniapps/icon/${encodeURIComponent(name || 'layout-grid')}.svg") center / contain no-repeat`; return el('span', { class: 'a-gl', 'aria-hidden': 'true', style: `mask:${m};-webkit-mask:${m}` }); };
  async function api(path, body) { const r = await fetch('/api/miniapps' + path, { method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin', headers: body === undefined ? {} : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) }); const d = await r.json().catch(() => ({})); if (!r.ok || d.ok === false) throw Object.assign(new Error(d.error || d.detail || tr('Faustus no contesta', 'Faustus does not answer') + ' (' + r.status + ')'), { status: r.status }); return d; }
  const ago = (s) => { const t = (Date.now() - new Date(s).getTime()) / 1000, f = new Intl.RelativeTimeFormat(es ? 'es' : 'en', { numeric: 'auto', style: 'short' }); if (!isFinite(t)) return ''; return t < 90 ? tr('ahora', 'now') : t < 5400 ? f.format(-Math.round(t / 60), 'minute') : t < 129600 ? f.format(-Math.round(t / 3600), 'hour') : f.format(-Math.round(t / 86400), 'day'); };
  const store = { get: (k) => { try { return localStorage.getItem(k); } catch (e) { return null; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* private */ } } };
  root.setAttribute('data-theme', Q.get('theme') || store.get('miniapp-theme') || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')); root.lang = es ? 'es' : 'en';

  let job = null, apps = [], examples = [], removed = [];
  const text = el('textarea', { class: 'h-campo', rows: 2, 'aria-label': tr('Qué app necesitas', 'What app you need'), placeholder: tr('Un contador de lavadoras, una ruleta con mis recetas, los puntos de la partida', 'A laundry counter, a wheel with my recipes, the score of a game') });
  text.onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); make(); } };
  const make_ = btn(tr('Hacerla', 'Make it'), make, 'h-btn-1'), file = el('input', { type: 'file', accept: '.html,text/html', hidden: true, onchange: bring }), now = el('div', { class: 'a-now' }), list = el('div'), body = el('main', { class: 'a-homebody' });
  body.append(el('div', { class: 'a-ask' }, text, el('div', { class: 'a-row end' }, btn(tr('Traer de un archivo', 'Bring from a file'), () => file.click(), 'h-btn-0'), file, make_)), now, list);
  document.body.append(el('div', { class: 'a-bar', 'data-hoard-titlebar': true }, el('b', {}, 'Miniapps')), body);

  const go = (id) => { location.href = '/apps/' + encodeURIComponent(id); };
  const say = (t) => { now.replaceChildren(el('p', { class: 'a-bad', role: 'alert' }, t)); };
  function draw() {
    make_.disabled = text.disabled = !!job;
    if (job) now.replaceChildren(el('div', { class: 'a-strip', role: 'status' }, el('span', {}, job.request ? el('b', {}, job.request) : null, el('span', {}, (job.text || tr('Empezando', 'Starting')) + (job.step === 'wait' ? '' : `, ${job.seconds || 0} s`))), btn(tr('Parar', 'Stop'), stop, 'h-btn-s h-btn-0')), el('ul', { class: 'a-steps' }, (job.log || []).slice(0, -1).map((l) => el('li', {}, l.text, el('small', {}, `${l.at} s`)))));
    const row = (a, right, press) => el('li', {}, el(press ? 'button' : 'a', press ? { type: 'button', onclick: press } : { href: '/apps/' + encodeURIComponent(a.id) }, icon(a.icon), el('b', { title: a.name }, a.name), el('span', { title: a.about || a.summary || a.description }, a.about || a.summary || a.description || ''), el('small', {}, right || '')));
    list.replaceChildren(...[
      apps.length ? el('ul', { class: 'a-apps' }, apps.map((a) => row(a, a.state === 'draft' ? tr('Sin guardar', 'Not saved') : ago(a.changed)))) : null,
      examples.length ? el('h2', {}, tr('Ya hechas', 'Ready-made')) : null, examples.length ? el('ul', { class: 'a-apps' }, examples.map((x) => row(x, '', async () => { try { go((await api(`/examples/${x.id}/use?lang=${LANG}`, {})).id); } catch (e) { say(e.message); } }))) : null,
      removed.length ? el('h2', {}, tr('Quitadas', 'Removed')) : null, removed.length ? el('ul', { class: 'a-apps' }, removed.map((x) => row({ ...x, about: tr('Recuperar', 'Bring back') }, ago(x.at * 1000), async () => { try { go((await api(`/${x.id}/unremove`, {})).id); } catch (e) { say(e.message); } }))) : null,
    ].filter(Boolean));
  }
  async function follow(j) {
    job = j; draw();
    while (job && job.state === 'running') {
      await new Promise((r) => setTimeout(r, 1200));
      if (!job) return;
      try { job = await api('/jobs/' + job.id); } catch (e) { if (e.status === 404) { job = null; draw(); return say(tr('Faustus se ha reiniciado a mitad. Pídela otra vez.', 'Faustus restarted halfway. Ask for it again.')); } }
      draw();
    }
    const done = job; job = null; if (!done) return; draw();
    if (done.state === 'done') { history.replaceState(null, '', '/apps/'); go(done.result.id); } else { now.replaceChildren(); if (done.error && done.state === 'failed') say(done.error); if (done.request && !text.value) text.value = done.request; }
  }
  async function make() { if (!text.value.trim() || job) return text.focus(); now.replaceChildren(); try { await follow(await api('/make', { request: text.value.trim() })); } catch (e) { say(e.message); } }
  async function stop() { const j = job; job = null; now.replaceChildren(); draw(); if (j) api(`/jobs/${j.id}/stop`, {}).catch(() => undefined); }
  async function bring() { const f = file.files[0]; file.value = ''; if (!f) return; try { go((await api('/bring', { html: await f.text() })).id); } catch (e) { say(e.message); } }
  async function look() { try { const r = await api('?drafts=1'); apps = r.apps; removed = r.removed || []; store.set('miniapps', JSON.stringify(apps.filter((a) => a.state !== 'draft').map(({ id, name, icon, summary, changed }) => ({ id, name, icon, summary, changed })))); const j = Q.get('job') ? { id: Q.get('job'), state: 'running' } : r.running.find((x) => x.kind === 'make'); if (j && !job) follow(j); } catch (e) { if (!apps.length) apps = JSON.parse(store.get('miniapps') || '[]'); if (navigator.onLine !== false) say(e.message); } draw(); }
  if (Q.get('q')) text.value = Q.get('q');
  api('/examples?lang=' + LANG).then((r) => { examples = r.examples; draw(); }).catch(() => undefined);
  look(); addEventListener('pageshow', (e) => { if (e.persisted) look(); }); addEventListener('focus', () => { if (!job) look(); });
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/apps/sw.js', { scope: '/apps/' }).catch(() => undefined);
})();
