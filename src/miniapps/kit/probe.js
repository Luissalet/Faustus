/* probe.js: uses a mini app like somebody who presses everything, on a copy of its data, and says what went wrong.
   Runs inside the app's page (memory mode). Answers with plain JSON. */
async (opts) => {
  const o = Object.assign({ press: true, max: 30, ms: 14000 }, opts || {}), t0 = performance.now();
  const wait = (ms) => new Promise((r) => setTimeout(r, ms)), clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const out = { ready: false, problems: [], pressed: [], dead: [], layout: [], words: [], text: '', controls: [], data: null, summary: null };
  for (let i = 0; i < 80 && !document.querySelector('.k-app,.k-main'); i++) await wait(50);
  const app = document.getElementById('app');
  const seen = (e) => { const r = e.getBoundingClientRect(), s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && !e.closest('[hidden]'); };
  const nameOf = (e) => clean(e.getAttribute('aria-label') || e.innerText || e.getAttribute('placeholder') || e.title || (e.labels && e.labels[0] && e.labels[0].innerText)).slice(0, 60);
  await wait(250);
  out.ready = !!document.querySelector('.k-app') && !/Esta app ha fallado|This app failed/.test(app.innerText);
  const text = () => clean(app.innerText);
  out.text = app.innerText.trim().slice(0, 2500); out.data = kit.data(); out.summary = document.title;
  const bad = () => { if (!out.ready) return; const m = text().match(/\S*(?:\bundefined\b|\bNaN\b|\[object Object\]|\bInvalid Date\b|\bnull\b)\S*(?:\s+\S+){0,3}/g); (m || []).forEach((w) => { if (!out.words.includes(w)) out.words.push(w); }); };
  bad();

  const layout = () => {
    const W = document.documentElement.clientWidth, over = document.documentElement.scrollWidth - W;
    if (over > 1) {
      const who = [...app.querySelectorAll('*')].filter((e) => seen(e) && e.getBoundingClientRect().right > W + 1 && !scrolls(e)).sort((a, b) => a.getBoundingClientRect().width - b.getBoundingClientRect().width)[0];
      out.layout.push({ kind: 'overflow', px: Math.round(over), what: who ? who.tagName.toLowerCase() + (who.className && who.className.baseVal === undefined ? '.' + String(who.className).trim().split(/\s+/).join('.') : '') + ' «' + clean(who.innerText).slice(0, 40) + '»' : '' });
    }
    app.querySelectorAll('.h-btn').forEach((b) => { if (seen(b) && b.scrollWidth > b.clientWidth + 2) out.layout.push({ kind: 'cut', what: nameOf(b) }); });
    if (!clean(app.innerText) && !app.querySelector('svg,canvas,img')) out.layout.push({ kind: 'blank', what: '' });
  };
  const scrolls = (e) => { for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) if (/auto|scroll|hidden/.test(getComputedStyle(p).overflowX) && p.scrollWidth > p.clientWidth) return true; return false; };
  layout();

  const put = (el, v) => { const p = el.tagName === 'SELECT' ? HTMLSelectElement : el.tagName === 'TEXTAREA' ? HTMLTextAreaElement : HTMLInputElement; Object.getOwnPropertyDescriptor(p.prototype, 'value').set.call(el, v); el.dispatchEvent(new Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true })); };
  const fill = (where) => { where.querySelectorAll('input,textarea,select').forEach((el) => {
    if (!seen(el) || el.disabled || el.readOnly) return; const t = el.type;
    if (el.tagName === 'SELECT') { if (el.selectedIndex <= 0 && el.options.length > 1) put(el, el.options[1].value); return; }
    if (/checkbox|radio|file|range|color|button|submit/.test(t) || el.value) return;
    const d = new Date(), iso = d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0');
    if (t === 'search') return;
    put(el, t === 'date' ? iso : t === 'time' ? '10:30' : t === 'datetime-local' ? iso + 'T10:30' : t === 'month' ? iso.slice(0, 7) : /numeric|decimal/.test(el.inputMode) ? '3' : 'Prueba');
  }); };
  const kindOf = (e) => { const row = e.closest('li,tr,article,.k-dia,.k-mes-d'), icon = e.querySelector('svg'); return (row ? 'row|' + (e.classList.contains('k-dia') ? 'day' : icon ? icon.innerHTML.slice(0, 60) : e.className + '|' + (e.classList.contains('k-item-c') || e.classList.contains('k-celda') ? '' : clean(e.innerText).split(' ')[0])) : 'one|' + nameOf(e) + '|' + e.className); };
  const last = /elimin|borra|quita|vac[ií]a|reinici|empezar de nuevo|desmarc|remove|delete|clear|reset/i;
  const controls = () => [...document.querySelectorAll('#app button,#app [role=button],#app input[type=checkbox],#app a[href]')].filter((e) => seen(e) && !e.disabled && !e.closest('[role=dialog]') && !e.closest('.k-barra'));
  const first = controls(); out.controls = [...new Set(first.map((e) => nameOf(e)).concat([...app.querySelectorAll('input,textarea,select')].filter(seen).map((e) => 'campo: ' + nameOf(e))))].filter(Boolean).slice(0, 80);
  if (!o.press || !out.ready) { out.problems = kit.problems.slice(); return out; }

  let moved = 0; const eye = new MutationObserver((l) => { moved += l.filter((m) => !(m.target.closest ? m.target : m.target.parentElement || app).closest('.k-reloj') && m.attributeName !== 'style').length; });
  eye.observe(document.body, { subtree: true, childList: true, attributes: true, characterData: true });
  const done = new Set(), snap = () => JSON.stringify(kit.data());
  const press = async (e, label) => {
    const before = snap(), errs = kit.problems.length, on = e.checked; moved = 0; e.scrollIntoView({ block: 'center' }); e.click(); await wait(90);
    for (let n = 0; n < 3; n++) {
      const box = [...document.querySelectorAll('[role=dialog]')].pop(); if (!box) break;
      fill(box); await wait(30); const yes = [...box.querySelectorAll('button')].filter((b) => !b.disabled).filter((b) => b.classList.contains('h-btn-1') || b.classList.contains('h-lleno') || b.type === 'submit').pop();
      if (yes) { yes.click(); await wait(90); } if (document.body.contains(box)) { box.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await wait(50); }
    }
    if (e.checked !== on) moved++;
    const data = snap() !== before, fresh = kit.problems.slice(errs);
    fresh.forEach((p) => { p.after = label; });
    out.pressed.push({ label: label, does: fresh.length ? 'error' : data ? 'data' : moved ? 'page' : 'nothing' });
    if (!fresh.length && !data && !moved) out.dead.push(label);
    bad();
  };
  while (out.pressed.length < o.max && performance.now() - t0 < o.ms) {
    fill(app); await wait(20);
    const list = controls().filter((e) => !done.has(kindOf(e)) && !(e.getAttribute('aria-pressed') === 'true' && e.closest('.h-seg')) && e.getAttribute('aria-selected') !== 'true');
    if (!list.length) break;
    list.sort((a, b) => (last.test(nameOf(a)) ? 1 : 0) - (last.test(nameOf(b)) ? 1 : 0) || (b.classList.contains('h-btn-1') ? 1 : 0) - (a.classList.contains('h-btn-1') ? 1 : 0));
    const e = list[0]; done.add(kindOf(e)); if (e.tagName === 'A') continue; await press(e, nameOf(e) || kindOf(e).slice(0, 40));
  }
  await wait(150); layout(); eye.disconnect();
  out.problems = kit.problems.slice(); out.after = kit.data(); out.ms = Math.round(performance.now() - t0);
  return out;
}
