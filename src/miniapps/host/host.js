/* host.js: the window around a mini app. The app runs in a frame with the kit it was tested with; everything here can change without touching it. */
(() => {
  'use strict';
  const D = JSON.parse(document.getElementById('host-data').textContent), id = D.app.id, API = '/api/miniapps/' + id, es = (D.app.lang || 'es').startsWith('es');
  const tr = (a, b) => (es ? a : b), Q = new URLSearchParams(location.search), chat = Q.get('in') === 'chat', root = document.documentElement;
  let app = D.app, problems = [], undoN = 0, offline = false, pending = 0, side = null, job = null, stamp = Date.now(), frame = null;
  const P = { undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 5.5 5.5a5.5 5.5 0 0 1-5.5 5.5H11"/>', more: '<circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/><circle cx="5" cy="12" r="1"/>', x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>', open: '<path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>', edit: '<path d="M12 20h9"/><path d="M16.4 3.6a1 1 0 0 1 3 3L7.4 18.6a2 2 0 0 1-.9.5l-2.9.8a.5.5 0 0 1-.6-.6l.8-2.9a2 2 0 0 1 .5-.9z"/>' };
  const el = (tag, props, ...kids) => { const e = document.createElement(tag); for (const k in props || {}) { const v = props[k]; if (v === undefined || v === null || v === false) continue; if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else if (k === 'html') e.innerHTML = v; else e.setAttribute(k, v === true ? '' : v); } kids.flat().forEach((c) => c !== null && c !== undefined && c !== false && e.append(c.nodeType ? c : String(c))); return e; };
  const svg = (p, c) => el('span', { style: 'display:contents', html: `<svg class="a-ic ${c || ''}" viewBox="0 0 24 24" aria-hidden="true">${p}</svg>` });
  const btn = (text, onclick, o = {}) => el('button', { type: 'button', class: 'h-btn' + (o.main ? ' h-btn-1' : '') + (o.quiet ? ' h-btn-0' : '') + (o.icon && !text ? ' h-btn-i' : '') + (o.small ? ' h-btn-s' : '') + (o.bad ? ' h-btn-x' : ''), onclick, title: o.title, 'aria-label': o.title, disabled: o.disabled }, o.icon ? svg(o.icon) : null, text || null);
  async function api(path, body, method) {
    const r = await fetch(API + path, { method: method || (body === undefined ? 'GET' : 'POST'), credentials: 'same-origin', headers: body === undefined ? {} : { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) });
    const d = await r.json().catch(() => ({})); if (!r.ok || d.ok === false) throw new Error(d.error || d.detail || tr('Faustus no contesta', 'Faustus does not answer') + ' (' + r.status + ')'); return d;
  }
  const when = (s) => { const d = new Date(s); return isNaN(d) ? '' : d.toLocaleString(es ? 'es-ES' : 'en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }).replace(',', ''); };
  const theme = () => root.getAttribute('data-theme');
  const toApp = (m) => frame.contentWindow && frame.contentWindow.postMessage({ to: 'miniapp', ...m }, location.origin);
  const up = (m) => { if (window.parent !== window) window.parent.postMessage({ miniapphost: id, ...m }, location.origin); };

  /* the page */
  const title = el('b'), undoBtn = btn('', () => toApp({ type: 'undo' }), { icon: P.undo, quiet: true, title: tr('Deshacer', 'Undo'), disabled: true });
  const keep = btn(tr('Guardar', 'Save'), save, { main: true }), change = btn(tr('Cambiar', 'Change'), () => show('change'), { quiet: true, icon: P.edit });
  const more = btn('', (e) => { e.stopPropagation(); menu(); }, { icon: P.more, quiet: true, title: tr('Más', 'More') });
  const own = chat ? btn('', openWindow, { icon: P.open, quiet: true, title: tr('Abrir en su ventana', 'Open in its window') }) : null;
  const strip = el('div', { hidden: true }), cont = el('div', { class: 'a-cont' });
  frame = el('iframe', { class: 'a-frame', title: app.name, allow: 'clipboard-write; camera; microphone' });
  cont.append(frame);
  document.body.append(el('div', { class: 'a-bar', 'data-hoard-titlebar': true }, el('span', { style: 'display:contents', html: `<svg class="a-ic" viewBox="0 0 24 24" aria-hidden="true">${D.icon}</svg>` }), title, undoBtn, change, keep, own, more), strip, cont);
  if (chat) document.body.classList.add('in-chat');
  if (D.kit === false) { change.hidden = undoBtn.hidden = true; }

  function load() { stamp = Date.now(); problems = []; frame.src = `/apps/${id}/page?theme=${theme()}&v=${app.version}.${stamp}`; paint(); }
  function paint() {
    title.textContent = app.name; document.title = app.name; keep.hidden = app.state !== 'draft'; undoBtn.disabled = !undoN;
    strip.replaceChildren(); strip.hidden = true;
    const fault = problems[0] || (app.health && app.health.ok === false && { message: (app.health.problems || [])[0] || tr('No pasó la última revisión', 'It failed its last check') });
    if (offline) { strip.className = 'a-strip calm'; strip.hidden = false; strip.append(el('span', {}, pending ? tr(`Sin conexión. ${pending === 1 ? 'Un cambio sube' : pending + ' cambios suben'} al volver.`, `Offline. ${pending} to send later.`) : tr('Sin conexión', 'Offline'))); } else if (job) { strip.className = 'a-strip'; strip.hidden = false; strip.append(el('span', {}, job.text || tr('Trabajando', 'Working')), el('small', {}, job.step === 'wait' ? '' : `${job.seconds || 0} s`), btn(tr('Parar', 'Stop'), stopJob, { small: true, quiet: true })); } else if (fault && D.kit !== false) {
      strip.className = 'a-strip bad'; strip.hidden = false;
      strip.append(el('span', {}, tr('Ha fallado: ', 'It failed: ') + fault.message + (fault.line ? tr(` (línea ${fault.line - D.first})`, ` (line ${fault.line - D.first})`) : '')), btn(tr('Arreglar', 'Mend'), () => work('/fix', { request: fault.message + (fault.after ? ` (${fault.after})` : '') + (fault.stack ? '\n' + fault.stack : '') }), { small: true }), app.version > 1 ? btn(tr('Versiones', 'Versions'), () => show('versions'), { small: true, quiet: true }) : null, btn('', () => { problems = []; app.health = null; paint(); }, { small: true, quiet: true, icon: P.x, title: tr('Quitar el aviso', 'Dismiss') }));
    }
    up({ type: 'state', app });
  }
  function toast(text, action, run) { document.querySelectorAll('.a-toast').forEach((t) => t.remove()); const t = el('div', { class: 'h-toast h-suelto a-toast', role: 'status' }, el('span', { class: 'h-crece' }, text), action ? btn(action, () => { t.remove(); run(); }, { small: true, quiet: true }) : null); document.body.append(t); setTimeout(() => t.remove(), action ? 9000 : 4500); }

  /* what is asked of it */
  async function work(path, body) {
    try { follow(await api(path, body)); } catch (e) { toast(e.message); }
  }
  async function follow(j) {
    job = j; paint(); draw();
    while (job && job.state === 'running') {
      await new Promise((r) => setTimeout(r, 1200));
      try { const r = await fetch('/api/miniapps/jobs/' + job.id, { credentials: 'same-origin' }); if (r.ok) job = await r.json(); else if (r.status === 404) { job = { state: 'failed', error: tr('Faustus se ha reiniciado a mitad. Pídelo otra vez.', 'Faustus restarted halfway. Ask again.') }; } } catch (e) { /* the network comes back */ }
      if (job) { paint(); draw(true); }
    }
    if (!job) return; const done = job; job = null;
    if (done.state === 'done') { app = done.result; const from = done.result.before; load(); if (side) hide(); toast(tr('Cambiada', 'Changed') + (app.test && app.test.ok === false ? tr(', con un aviso: ', ', with a warning: ') + app.test.problems[0] : ''), from ? tr('Volver a la anterior', 'Go back') : null, () => restore(from)); } else { paint(); draw(); if (done.state === 'failed') toast(done.error); }
  }
  async function stopJob() { if (!job) return; try { await fetch('/api/miniapps/jobs/' + job.id + '/stop', { method: 'POST', credentials: 'same-origin' }); } catch (e) { /* it ends by itself */ } job = null; paint(); draw(); }
  async function restore(version, withData) { try { app = await api('/restore', { version, with_data: !!withData }); load(); draw(); toast(tr(`Como en la versión ${version}`, `As in version ${version}`)); } catch (e) { toast(e.message); } }
  async function save() { try { app = await api('/keep', { on: true }); paint(); toast(tr('Guardada en la Mesa', 'Saved on the Desk'), chat ? tr('Abrir', 'Open') : null, openWindow); } catch (e) { toast(e.message); } }
  function openWindow() { const [w, h] = app.size || [480, 720]; window.open('/apps/' + id, 'miniapp-' + id, `popup,width=${w},height=${h}`); }

  let asked = '';
  const views = {
    change: () => {
      const t = el('textarea', { class: 'h-campo', placeholder: tr('Ponle un botón para deshacer', 'Add an undo button'), 'aria-label': tr('Qué quieres cambiar', 'What to change') }); t.value = asked; t.oninput = () => { asked = t.value; };
      const go = () => { if (!t.value.trim() || job) return; asked = ''; work('/change', { request: t.value.trim() }); };
      t.onkeydown = (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); go(); } }; setTimeout(() => t.focus(), 30);
      return [tr('Cambiar', 'Change'), job ? el('ul', { class: 'a-steps' }, (job.log || []).map((l) => el('li', {}, l.text, el('small', {}, `${l.at} s`)))) : null, t, el('div', { class: 'a-row end' }, btn(tr('Cambiar', 'Change'), go, { main: true, disabled: !!job }))];
    },
    versions: async () => { const r = await api('/versions'); return [tr('Versiones', 'Versions'), el('ul', { class: 'a-list' }, r.versions.map((v) => el('li', {}, el('b', {}, v.from ? tr(`Vuelta a la ${v.from}`, `Back to ${v.from}`) : v.note || tr('Sin nota', 'No note')), el('small', {}, `${v.version}, ${when(v.at)}`), v.current ? el('span', { class: 'h-ins' }, tr('Ahora', 'Now')) : btn(tr('Volver', 'Go back'), () => back(v), { small: true })))) ]; },
    data: async () => { const r = await api('/tables'); const box = el('div', {}); const pick = async (l) => { const d = await api('/data?since=0'), rows = (d.lists[l.name] || []).slice(-300).reverse(), cols = l.fields.filter((f) => f !== 'id' && f !== 'pos').slice(0, 8); box.replaceChildren(el('div', { class: 'a-table' }, el('table', { class: 'h-tabla' }, el('thead', {}, el('tr', {}, cols.map((c) => el('th', {}, c)))), el('tbody', {}, rows.map((x) => el('tr', {}, cols.map((c) => el('td', {}, x[c] === null || x[c] === undefined ? '' : typeof x[c] === 'object' ? JSON.stringify(x[c]) : c === 'at' ? when(x[c]) : String(x[c]))))))))); };
      const day = el('input', { type: 'datetime-local', class: 'h-campo', 'aria-label': tr('Fecha', 'Date'), style: 'flex:1' });
      return [tr('Datos', 'Data'), r.lists.length ? el('ul', { class: 'a-list' }, r.lists.map((l) => el('li', {}, el('b', {}, l.name), el('small', {}, `${l.items}, ${when(l.updated)}`), btn(tr('Ver', 'See'), () => pick(l), { small: true })))) : el('p', { class: 'a-mute' }, tr('Todavía no guarda nada', 'It keeps nothing yet')), box,
        el('div', { class: 'a-row' }, day, btn(tr('Dejarlos como estaban', 'Put them back'), async () => { if (!day.value) return day.focus(); try { await api('/data/back', { at: new Date(day.value).getTime() / 1000 }); toApp({ type: 'sync' }); toast(tr('Los datos están como entonces', 'The data is as it was')); show('data'); } catch (e) { toast(e.message); } }, { small: true })), el('div', { class: 'a-row' }, btn(tr('Descargar los datos', 'Download the data'), () => { location.href = API + '/data.json'; }, { small: true }))]; },
    code: async () => { const r = await api('/code'), t = el('textarea', { class: 'h-campo a-code', spellcheck: 'false', 'aria-label': tr('Código', 'Code') }); t.value = r.code; return [tr('Código', 'Code'), t, el('div', { class: 'a-row end' }, btn(tr('Guardar', 'Save'), async () => { try { app = await api('/code', { code: t.value }, 'PUT'); load(); toast(tr('Guardado', 'Saved')); } catch (e) { toast(e.message); } }, { main: true }))]; },
    phone: async () => { const r = await api('/phone'); return [tr('En el móvil', 'On the phone'), r.url ? el('img', { class: 'a-qr', src: API + '/phone.svg', alt: r.url }) : null, r.url ? el('a', { href: r.url }, r.url) : el('p', { class: 'a-mute' }, r.why), r.url ? el('p', { class: 'a-mute' }, tr('Ábrela y elige «Añadir a pantalla de inicio».', 'Open it and choose “Add to Home screen”.')) : null]; },
    rename: () => { const t = el('input', { class: 'h-campo', value: app.name, 'aria-label': tr('Nombre', 'Name') }); const go = async () => { if (!t.value.trim()) return; try { app = await api('/rename', { name: t.value.trim() }); hide(); paint(); } catch (e) { toast(e.message); } }; t.onkeydown = (e) => { if (e.key === 'Enter') go(); }; setTimeout(() => t.select(), 30); return [tr('Cambiar el nombre', 'Rename'), t, el('div', { class: 'a-row end' }, btn(tr('Guardar', 'Save'), go, { main: true }))]; },
  };
  function back(v) { const box = el('div', { class: 'a-row' }, btn(tr('Solo la app', 'Only the app'), () => restore(v.version), { main: true }), btn(tr('La app y sus datos de entonces', 'The app and its data of then'), () => restore(v.version, true))); side.querySelector('.a-body').prepend(el('div', {}, el('p', { class: 'a-mute' }, tr(`Volver a la versión ${v.version}`, `Back to version ${v.version}`)), box)); side.querySelector('.a-body').scrollTop = 0; }
  let now = '';
  async function show(name) { now = name; if (!side) { side = el('aside', { class: 'a-side' }); cont.append(side); } let v; try { v = await views[name](); } catch (e) { toast(e.message); return hide(); } if (now !== name || !side) return; const [head, ...rest] = v; side.replaceChildren(el('header', {}, el('span', {}, head), btn('', hide, { icon: P.x, quiet: true, title: tr('Cerrar', 'Close') })), el('div', { class: 'a-body' }, rest)); fit(); }
  function hide() { now = ''; if (side) { side.remove(); side = null; } fit(); change.focus(); }
  function draw(soft) { if (!side || now !== 'change') return; if (soft) { const l = side.querySelector('.a-steps'); if (l && job) { l.replaceChildren(...(job.log || []).map((x) => el('li', {}, x.text, el('small', {}, `${x.at} s`)))); return; } } show('change'); }
  function menu() {
    document.querySelectorAll('.a-menu').forEach((m) => m.remove()); const items = [];
    const add = (text, run, bad) => items.push(el('button', { class: 'h-fila' + (bad ? ' h-btn-x' : ''), role: 'menuitem', type: 'button', onclick: () => { m.remove(); run(); } }, el('span', { class: 'h-crece' }, text)));
    if (D.kit !== false) { add(tr('Versiones', 'Versions'), () => show('versions')); add(tr('Datos', 'Data'), () => show('data')); add(tr('Código', 'Code'), () => show('code')); add(tr('Probar ahora', 'Try it now'), async () => { toast(tr('Probándola con una copia de tus datos', 'Trying it on a copy of your data')); try { const r = await api('/check', {}); app.test = r; toast(!r.tested ? tr('No hay navegador para probarla aquí', 'There is no browser to try it here') : r.ok ? tr('Funciona, hoy y dentro de un año', 'It works, today and a year from now') : r.problems[0]); } catch (e) { toast(e.message); } }); items.push(el('hr')); }
    add(tr('En el móvil', 'On the phone'), () => show('phone')); if (!chat && window.parent === window) add(theme() === 'dark' ? tr('Claro', 'Light') : tr('Oscuro', 'Dark'), () => { setTheme(theme() === 'dark' ? 'light' : 'dark'); try { localStorage.setItem('miniapp-theme', theme()); } catch (e) { /* private */ } });
    if (!chat && window.parent === window) add(tr('Todas las miniapps', 'All the mini apps'), () => { location.href = '/apps/'; });
    add(tr('Cambiar el nombre', 'Rename'), () => show('rename'));
    if (D.kit !== false) { add(tr('Duplicar', 'Duplicate'), async () => { try { const r = await api('/duplicate', {}); toast(tr('Duplicada, sin los datos', 'Duplicated, without the data'), tr('Abrir', 'Open'), () => { location.href = '/apps/' + r.id; }); } catch (e) { toast(e.message); } }); add(tr('Descargar en un fichero', 'Download as a file'), () => { location.href = API + '/file'; }); items.push(el('hr')); if (app.state !== 'draft') add(tr('Quitar de la Mesa', 'Take off the Desk'), async () => { app = await api('/keep', { on: false }); paint(); toast(tr('Quitada de la Mesa', 'Taken off the Desk'), tr('Deshacer', 'Undo'), save); }); }
    add(tr('Eliminar', 'Delete'), async () => { try { await api('/remove', {}); up({ type: 'removed' }); document.body.replaceChildren(el('div', { class: 'h-vacio' }, el('b', {}, tr('Eliminada', 'Deleted')), btn(tr('Recuperar', 'Bring back'), async () => { await fetch(API + '/unremove', { method: 'POST', credentials: 'same-origin' }); location.reload(); }))); } catch (e) { toast(e.message); } }, true);
    const m = el('div', { class: 'h-menu h-suelto a-menu', role: 'menu' }, items); document.body.append(m); items[0].focus();
    const off = (e) => { if (e.type === 'keydown' && e.key !== 'Escape') { if (/^Arrow(Up|Down)$/.test(e.key)) { e.preventDefault(); const a = [...m.querySelectorAll('button')], i = a.indexOf(document.activeElement); a[(i + (e.key === 'ArrowDown' ? 1 : -1) + a.length) % a.length].focus(); } return; } if (e.type === 'click' && m.contains(e.target)) return; m.remove(); more.focus(); removeEventListener('click', off, true); removeEventListener('keydown', off, true); removeEventListener('blur', off); };
    addEventListener('click', off, true); addEventListener('keydown', off, true); addEventListener('blur', off);
  }
  const tint = () => { const m = document.querySelector('meta[name=theme-color]'); if (m) m.content = theme() === 'light' ? '#ffffff' : '#191c21'; };
  function setTheme(t) { root.setAttribute('data-theme', t); tint(); toApp({ type: 'theme', theme: t }); }
  let inner = 0; function fit() { if (!chat) return; const bar = document.querySelector('.a-bar').offsetHeight + 1 + (strip.hidden ? 0 : strip.offsetHeight), h = Math.max(120, Math.min(inner || 320, 900)); frame.style.flex = 'none'; frame.style.height = h + 'px'; up({ type: 'height', height: bar + h + (side ? side.offsetHeight : 0) }); }

  addEventListener('message', (e) => {
    const m = e.data || {};
    if (e.source === frame.contentWindow && m.miniapp === id) {
      if (m.type === 'problem') { problems.push(m.problem); paint(); fit(); } else if (m.type === 'undo') { undoN = m.undo; undoBtn.disabled = !undoN; } else if (m.type === 'sync') { if (offline !== m.offline || pending !== m.pending) { offline = m.offline; pending = m.pending; paint(); } } else if (m.type === 'height') { inner = m.height; fit(); } else if (m.type === 'summary') { app.summary = m.summary; up({ type: 'state', app }); }
    } else if (window.parent !== window && e.source === window.parent && m.to === 'miniapphost') { if (m.type === 'theme') setTheme(m.theme); else if (m.type === 'reload') { api('').then((a) => { app = a; load(); }, () => {}); } else if (m.type === 'sync') toApp({ type: 'sync' }); }
  });
  let kept = null; try { kept = localStorage.getItem('miniapp-theme'); } catch (e) { /* private */ }
  root.setAttribute('data-theme', Q.get('theme') || (chat ? 'dark' : kept || (matchMedia('(prefers-color-scheme:light)').matches ? 'light' : 'dark'))); tint();
  // a ready-made app speaks the language of Faustus's interface; one that was changed answers that it stays as it is
  let speaks = Q.get('lang'); try { speaks = speaks || localStorage.getItem('faustus_studio_lang'); } catch (e) { /* private */ }
  if (app.example && speaks && !D.job && speaks.startsWith('es') !== es) api('/language', { lang: speaks }).then((r) => { if (r.changed) location.reload(); }, () => {});
  load(); if (D.job) follow(D.job);
  if ('serviceWorker' in navigator && window.isSecureContext && !chat) navigator.serviceWorker.register('/apps/sw.js', { scope: '/apps/' }).catch(() => {});
})();
