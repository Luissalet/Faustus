// Read by signals.py and visitor.py: what is on the page as a person would find it. No framework, no dependencies.
(() => {
  if (window.__tu) return;
  const INTERACTIVE = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=tab],' +
    '[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=option],[role=checkbox],[role=radio],[role=switch],' +
    '[role=combobox],[role=textbox],[role=slider],[role=treeitem],[contenteditable=""],[contenteditable=true],[tabindex="0"]';
  const all = (sel, root = document) => {
    const out = [];
    const walk = (node) => {
      for (const el of node.querySelectorAll('*')) {
        if (el.matches(sel)) out.push(el);
        if (el.shadowRoot) walk(el.shadowRoot);
      }
    };
    walk(root);
    return out;
  };
  const squash = (s) => (s || '').replace(/[\ue000-\uf8ff]/g, '').replace(/\s+/g, ' ').trim();   // icon fonts live there
  const parentOf = (el) => el.parentElement || (el.getRootNode() instanceof ShadowRoot ? el.getRootNode().host : null);
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    if (el.checkVisibility && !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false;
    for (let n = el; n; n = parentOf(n)) {
      if (n.getAttribute('aria-hidden') === 'true' && !n.matches('svg,i,span,img')) return false;
      if (n.inert) return false;
    }
    return true;
  };
  const screenReaderOnly = (el) => {
    for (let n = el, i = 0; n && i < 4; n = parentOf(n), i += 1) {
      const r = n.getBoundingClientRect(); const cs = getComputedStyle(n);
      if ((r.width <= 2 || r.height <= 2) && cs.overflow !== 'visible') return true;
      if (cs.clipPath && cs.clipPath.startsWith('inset(50%')) return true;
      if (cs.clip && cs.clip === 'rect(0px, 0px, 0px, 0px)' && cs.position === 'absolute') return true;
    }
    return false;
  };
  const seenText = (el) => {                               // only what the eye reads
    const parts = [];
    const walk = (node) => {
      for (const child of node.childNodes) {
        if (child.nodeType === 3) {
          if (squash(child.data) && !screenReaderOnly(child.parentElement)) parts.push(child.data);
        } else if (child.nodeType === 1 && !child.matches('script,style,template,svg') &&
                   getComputedStyle(child).display !== 'none' && getComputedStyle(child).visibility !== 'hidden') walk(child);
      }
      if (node.shadowRoot) walk(node.shadowRoot);
    };
    walk(el);
    return squash(parts.join(' '));
  };
  const byIds = (el, attr) => squash((el.getAttribute(attr) || '').split(/\s+/).filter(Boolean)
    .map((id) => el.getRootNode().getElementById?.(id)?.textContent || '').join(' '));
  const labelOf = (el) => squash([...(el.labels || [])].map((l) => {
    const copy = l.cloneNode(true); copy.querySelectorAll('input,select,textarea').forEach((x) => x.remove());
    const words = document.createTreeWalker(copy, NodeFilter.SHOW_TEXT); const parts = [];
    while (words.nextNode()) parts.push(words.currentNode.data);
    return parts.join(' ');
  }).join(' '));
  const nameOf = (el) => {
    const direct = byIds(el, 'aria-labelledby') || squash(el.getAttribute('aria-label')) || labelOf(el);
    if (direct) return direct;
    if (el.matches('input[type=submit],input[type=button],input[type=reset]')) return squash(el.value) || el.type;
    if (el.matches('input,select,textarea')) return squash(el.title);
    const text = squash(el.textContent);
    if (text) return text;
    const inner = [...el.querySelectorAll('img[alt],svg title,[aria-label],[title]')]
      .map((x) => squash(x.getAttribute('alt') || x.getAttribute('aria-label') || x.getAttribute('title') || x.textContent)).filter(Boolean);
    return inner[0] || squash(el.title);
  };
  const iconOf = (el) => {
    const icon = el.matches('svg,img,i') ? el : el.querySelector('svg,img,i,.icon');
    if (!icon) return '';
    const cls = (icon.getAttribute('class') || '') + ' ' + (icon.querySelector?.('use')?.getAttribute('href') || '');
    const hit = cls.match(/(?:lucide|icon|ti|fa|bi|ph)-([a-z][a-z0-9-]*)/);
    return hit ? hit[1].replace(/-/g, ' ') : 'dibujo';
  };
  const pathOf = (el) => {
    const parts = [];
    for (let n = el, i = 0; n && n.nodeType === 1 && i < 4; n = parentOf(n), i += 1) {
      let part = n.tagName.toLowerCase();
      if (n.id && !/\d{3,}|:/.test(n.id)) { parts.unshift(`${part}#${n.id}`); break; }
      const test = n.getAttribute('data-testid');
      if (test) { parts.unshift(`${part}[data-testid="${test}"]`); break; }
      const cls = [...n.classList].filter((c) => !/^(css|sc)-|\d{4,}/.test(c)).slice(0, 2);
      if (cls.length) part += '.' + cls.join('.');
      parts.unshift(part);
    }
    return parts.join(' > ');
  };
  const roleOf = (el) => {
    const role = el.getAttribute('role');
    if (role) return role;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea' || el.isContentEditable) return 'textbox';
    if (tag === 'input') return { checkbox: 'checkbox', radio: 'radio', range: 'slider', button: 'button', submit: 'button', reset: 'button',
      file: 'file', date: 'date', time: 'time', number: 'number', color: 'color', 'datetime-local': 'date and time', month: 'month' }[el.type] || 'textbox';
    return 'other';
  };
  const topAt = (x, y) => {
    let hit = document.elementFromPoint(x, y);
    while (hit?.shadowRoot) { const inner = hit.shadowRoot.elementFromPoint(x, y); if (!inner || inner === hit) break; hit = inner; }
    return hit;
  };
  const inside = (outer, node) => { for (let n = node; n; n = parentOf(n)) if (n === outer) return true; return false; };
  const pinned = (el) => { for (let n = el; n; n = parentOf(n)) if (['fixed', 'sticky'].includes(getComputedStyle(n).position)) return true; return false; };
  // Under a bar that stays put is only a problem when no scrolling brings it out.
  const stuckUnder = (el) => {
    if (el.matches('input[type=file]') || !covered(el)) return null;
    const x = scrollX; const y = scrollY;
    if (!pinned(el)) el.scrollIntoView({ block: 'center', behavior: 'instant' });
    const top = covered(el);
    scrollTo({ left: x, top: y, behavior: 'instant' });
    return top;
  };
  const covered = (el) => {
    const r = el.getBoundingClientRect();
    const x = (Math.max(0, r.left) + Math.min(innerWidth, r.right)) / 2; const y = (Math.max(0, r.top) + Math.min(innerHeight, r.bottom)) / 2;
    if (x < 0 || y < 0 || x > innerWidth || y > innerHeight || r.bottom < 0 || r.top > innerHeight) return null;
    const top = topAt(x, y);
    if (!top || inside(el, top) || inside(top, el)) return null;
    if ([...(el.labels || [])].some((l) => inside(l, top))) return null;
    return top;
  };
  const scrollerOf = (el, axis) => {
    for (let n = parentOf(el); n && n !== document.body && n !== document.documentElement; n = parentOf(n)) {
      const cs = getComputedStyle(n);
      if (/(auto|scroll)/.test(axis === 'x' ? cs.overflowX : cs.overflowY)) return n;
    }
    return null;
  };

  // -- colour ----------------------------------------------------------------------------------------------------
  const canvas = document.createElement('canvas'); canvas.width = canvas.height = 1;
  const pen = canvas.getContext('2d', { willReadFrequently: true });
  const rgba = (css) => {
    const plain = css.match(/^rgba?\(([^)]+)\)$/);
    if (plain) { const v = plain[1].split(/[,\s/]+/).map(parseFloat); return [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; }
    pen.clearRect(0, 0, 1, 1); pen.fillStyle = '#000'; pen.fillStyle = css; pen.fillRect(0, 0, 1, 1);
    const d = pen.getImageData(0, 0, 1, 1).data; return [d[0], d[1], d[2], d[3] / 255];
  };
  const over = (a, b) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3])).concat(1);
  const lum = (c) => { const f = c.slice(0, 3).map((v) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; }); return 0.2126 * f[0] + 0.7152 * f[1] + 0.0722 * f[2]; };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
  const hex = (c) => '#' + c.slice(0, 3).map((v) => Math.round(v).toString(16).padStart(2, '0')).join('');
  // What is painted behind the text: the stack under its centre, or its ancestors when it is off the screen.
  const behind = (el) => {
    const r = el.getBoundingClientRect(); const x = r.left + r.width / 2; const y = r.top + r.height / 2;
    if (x > 0 && y > 0 && x < innerWidth && y < innerHeight && !(el.getRootNode() instanceof ShadowRoot)) {
      const stack = document.elementsFromPoint(x, y); const at = stack.indexOf(el);
      if (at >= 0) return stack.slice(at);
    }
    const line = []; let floats = false;
    for (let n = el; n; n = parentOf(n)) { line.push(n); if (['absolute', 'fixed'].includes(getComputedStyle(n).position) && rgba(getComputedStyle(n).backgroundColor)[3] < 0.999) floats = true; }
    return floats ? null : line;
  };
  const backdrop = (el) => {
    const layers = []; const stack = behind(el);
    if (!stack) return null;
    for (const n of stack) {
      const cs = getComputedStyle(n);
      if (cs.backgroundImage !== 'none' || cs.backdropFilter !== 'none' || (n !== el && n.matches('canvas,video,img'))) return null;
      const c = rgba(cs.backgroundColor);
      if (c[3] > 0) layers.push(c);
      if (c[3] >= 0.999) break;
    }
    let base = [255, 255, 255, 1];
    if (getComputedStyle(document.documentElement).colorScheme.includes('dark') && !layers.some((c) => c[3] >= 0.999)) base = [18, 18, 18, 1];
    return layers.reverse().reduce((acc, c) => over(c, acc), base);
  };

  const textLeaves = () => {
    const out = [];
    const walk = (root) => {
      const it = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      const seen = new Set();
      while (it.nextNode()) {
        const el = it.currentNode.parentElement;
        if (!el || seen.has(el) || !squash(it.currentNode.data) || el.closest('script,style,noscript,template,svg,option')) continue;
        seen.add(el);
        if (visible(el) && !screenReaderOnly(el)) out.push([el, squash(it.currentNode.data)]);
      }
      for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
    };
    walk(document.body);
    return out;
  };

  const audit = (narrow) => {
    const found = [];
    const add = (kind, el, extra = {}) => {
      const r = el.getBoundingClientRect();
      found.push({ kind, path: pathOf(el), name: nameOf(el).slice(0, 90), role: roleOf(el),
        box: [r.left, r.top, r.width, r.height].map(Math.round), ...extra });
    };
    const controls = all(INTERACTIVE).filter((el) => visible(el) && (!screenReaderOnly(el) || el.matches('input') && el.labels?.length));
    for (const el of controls) {
      const role = roleOf(el); const name = nameOf(el);
      if (!name && !(role === 'other' && !el.matches('[onclick]'))) {
        add('unnamed', el, { icon: iconOf(el), placeholder: squash(el.getAttribute('placeholder')) });
      }
      const top = !el.disabled && getComputedStyle(el).pointerEvents !== 'none' && !document.querySelector('dialog[open],[aria-modal=true]') &&
        !scrollerOf(el, 'y') && !scrollerOf(el, 'x') && stuckUnder(el);
      if (top && !/toast|snack/i.test(pathOf(top))) add('covered', el, { by: pathOf(top) });
      const r = el.getBoundingClientRect();
      if (narrow && Math.min(r.width, r.height) < 24 && !(el.tagName === 'A' && getComputedStyle(el).display === 'inline') &&
          !el.matches('input[type=checkbox],input[type=radio],input[type=range]') && !screenReaderOnly(el)) add('small', el);
    }
    const colours = new Map();
    for (const [el, text] of textLeaves()) {
      const cs = getComputedStyle(el);
      if (!/[\p{L}\p{N}]{2}/u.test(text)) continue;
      let opacity = 1; for (let n = el; n; n = parentOf(n)) opacity *= parseFloat(getComputedStyle(n).opacity);
      const bg = backdrop(el);
      if (bg && opacity > 0.05 && !el.closest('[disabled],[aria-disabled=true]') && cs.webkitTextFillColor === cs.color) {
        const ink = rgba(cs.color); ink[3] *= opacity;
        const value = ratio(over(ink, bg), bg); const size = parseFloat(cs.fontSize);
        const big = size >= 24 || (size >= 18.66 && parseInt(cs.fontWeight, 10) >= 700);
        if (value < (big ? 3 : 4.5) - 0.02) {
          const key = hex(over(ink, bg)) + hex(bg); const row = colours.get(key);
          if (row) { row.count += 1; if (row.also.length < 3 && row.text !== text) row.also.push(text.slice(0, 40)); } else {
            const r = el.getBoundingClientRect();
            colours.set(key, { kind: 'contrast', path: pathOf(el), text: text.slice(0, 70), ratio: Math.round(value * 100) / 100, ink: hex(over(ink, bg)), ground: hex(bg),
              size, need: big ? 3 : 4.5, count: 1, also: [], box: [r.left, r.top, r.width, r.height].map(Math.round) });
          }
        }
      }
      const clips = cs.overflowX !== 'visible' && el.scrollWidth > el.clientWidth + 2 && !/(auto|scroll)/.test(cs.overflowX);
      if (clips && el.clientWidth > 0) {
        const dots = cs.textOverflow === 'ellipsis'; const full = squash(el.textContent);
        const readable = [el, parentOf(el), el.closest(INTERACTIVE)].some((n) => n && (squash(n.title).length >= full.length - 2 || squash(n.getAttribute('aria-label')).length >= full.length));
        if (!dots || !readable) add('cut', el, { text: full.slice(0, 90), dots, shown: Math.round((100 * el.clientWidth) / el.scrollWidth) });
      }
      if (el.matches('button,button *,a[role=button],a[role=button] *') && el.clientHeight && el.scrollHeight > el.clientHeight + 4 && cs.overflowY === 'hidden') add('cut', el, { text, dots: false, shown: 50 });
      if ((/\[object \w+\]|^null$|\{\{\w|\$\{\w/.test(text) || text.length < 60 && /\bundefined\b|\bNaN\b/.test(text)) && !el.closest('pre,code,textarea')) add('leak', el, { text: text.slice(0, 90) });
      if (/^[a-z]+(?:[._][a-zA-Z0-9]+){2,}$/.test(text) && !el.closest('pre,code') && !/\.(com|es|org|net|io|py|js|json|md|dev|app|pdf|png)$/.test(text) && !/^(www|hoard)\./.test(text) && !/mono/i.test(cs.fontFamily)) add('leak', el, { text: text.slice(0, 90), key: true });
    }
    found.push(...colours.values());
    const wide = Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth;
    const outs = [];
    for (const el of all('*', document.body)) {
      const r = el.getBoundingClientRect();
      if (r.width < 1 || r.height < 1 || r.right <= innerWidth + 3 || r.left < -1 || !visible(el) || scrollerOf(el, 'x') || getComputedStyle(el).position === 'fixed' && r.left >= innerWidth) continue;
      if (outs.some((o) => inside(o, el))) continue;
      if (r.left >= innerWidth && !el.matches(INTERACTIVE) && !el.querySelector(INTERACTIVE) && !squash(el.textContent)) continue;
      let hidden = false; for (let n = parentOf(el); n; n = parentOf(n)) { const b = n.getBoundingClientRect(); if (getComputedStyle(n).overflowX === 'hidden' && n !== document.body && n !== document.documentElement && r.left >= b.right) hidden = true; }
      if (hidden || el.closest('svg') && el.tagName !== 'svg') continue;
      outs.push(el);
    }
    if (wide > 2 || outs.some((el) => el.matches(INTERACTIVE) || el.querySelector(INTERACTIVE) || squash(el.textContent))) {
      for (const el of outs.slice(0, 6)) add('overflow', el, { by: Math.round(el.getBoundingClientRect().right - innerWidth), page: wide > 2, text: seenText(el).slice(0, 80) });
      if (!outs.length) found.push({ kind: 'overflow', path: 'body', by: wide, page: true, box: [0, 0, innerWidth, innerHeight], name: '', text: '' });
    }
    return found;
  };

  // -- what a person can use right now ---------------------------------------------------------------------------
  let numbered = [];
  const see = (limit = 90) => {
    const modal = [...document.querySelectorAll('dialog[open],[aria-modal=true],[role=dialog]')].filter(visible).pop();
    numbered = [];
    const controls = [];
    for (const el of all(INTERACTIVE)) {
      if (!visible(el) || screenReaderOnly(el) && !el.matches('input[type=checkbox],input[type=radio],input[type=file]')) continue;
      const r = el.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= innerHeight || r.right <= 0 || r.left >= innerWidth) continue;
      if (covered(el) && !(el.matches('input[type=checkbox],input[type=radio],input[type=file]') && el.labels?.length && !modal)) continue;
      const inner = el.parentElement?.closest('a[href],button,[role=button]');
      if (inner && !el.matches('input,select,textarea')) continue;
      const field = el.matches('input,select,textarea') || el.isContentEditable;
      const shown = field ? (labelOf(el) || byIds(el, 'aria-labelledby') || '') : seenText(el);
      const row = { n: numbered.length + 1, role: roleOf(el), text: shown.slice(0, 80), x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), w: Math.round(r.width), h: Math.round(r.height) };
      if (!shown) { const icon = iconOf(el); if (icon) row.icon = icon; }
      if (el.title && el.title !== shown) row.tip = squash(el.title).slice(0, 80);
      if (field) {
        if (el.placeholder) row.placeholder = squash(el.placeholder).slice(0, 80);
        if (el.type === 'checkbox' || el.type === 'radio') row.checked = el.checked;
        else if (el.tagName === 'SELECT') { row.value = squash(el.selectedOptions[0]?.textContent); row.options = [...el.options].slice(0, 14).map((o) => squash(o.textContent).slice(0, 40)); }
        else row.value = squash(el.isContentEditable ? el.textContent : el.type === 'password' ? '' : el.value).slice(0, 120);
      }
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') row.off = true;
      if (['true', 'page'].includes(el.getAttribute('aria-selected') || el.getAttribute('aria-current') || el.getAttribute('aria-pressed') || '')) row.on = true;
      if (el.getAttribute('aria-expanded')) row.open = el.getAttribute('aria-expanded') === 'true';
      if (document.activeElement === el) row.focus = true;
      numbered.push(el); controls.push(row);
      if (controls.length >= limit) break;
    }
    const lines = [];
    for (const [el, text] of textLeaves()) {
      const r = el.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= innerHeight || r.right <= 0 || r.left >= innerWidth) continue;
      if (modal && !inside(modal, el)) continue;
      if (el.closest('a[href],button,[role=button],[role=tab],label')) continue;
      const full = seenText(el) || text;
      if (lines.length && lines[lines.length - 1].text === full) continue;
      lines.push({ text: full.slice(0, 220), y: Math.round(r.top), x: Math.round(r.left), big: parseFloat(getComputedStyle(el).fontSize) >= 20 || el.matches('h1,h2,h3') });
      if (lines.length >= 70) break;
    }
    lines.sort((a, b) => a.y - b.y || a.x - b.x);
    const page = document.scrollingElement;
    let more = page.scrollTop + innerHeight < page.scrollHeight - 8;
    const box = all('*').find((el) => el.clientHeight > innerHeight * 0.35 && el.scrollHeight > el.clientHeight + 8 && /(auto|scroll)/.test(getComputedStyle(el).overflowY) && visible(el));
    if (box && box.scrollTop + box.clientHeight < box.scrollHeight - 8) more = true;
    return { url: location.pathname + location.search + location.hash, title: document.title, controls, lines, dialog: modal ? squash(modal.getAttribute('aria-label') || modal.querySelector('h1,h2,h3')?.textContent || '').slice(0, 80) || true : false, more };
  };

  // -- did anything happen? --------------------------------------------------------------------------------------
  const pulse = { marks: [], noise: new Set(), first: 0, start: 0, invalid: 0 };
  const watch = new MutationObserver((rows) => {
    const now = performance.now();
    for (const row of rows) {
      const el = row.target.nodeType === 1 ? row.target : row.target.parentElement;
      if (!el || pulse.noise.has(el)) continue;
      pulse.marks.push(now); if (!pulse.first) pulse.first = now;
      if (pulse.baseline) pulse.noise.add(el);
    }
  });
  watch.observe(document, { subtree: true, childList: true, attributes: true, characterData: true, attributeFilter: undefined });
  document.addEventListener('invalid', () => { pulse.invalid += 1; }, true);
  const settle = () => {
    let sum = 0; for (const el of all('*')) if (el.scrollTop || el.scrollLeft) sum += el.scrollTop + el.scrollLeft;
    return { url: location.href, focus: document.activeElement ? pathOf(document.activeElement) : '', scroll: Math.round(sum + scrollY),
      values: all('input,select,textarea').map((e) => (e.type === 'checkbox' || e.type === 'radio' ? e.checked : e.value)).join('|').slice(0, 4000) };
  };
  window.__tu = {
    INTERACTIVE, all, visible, nameOf, roleOf, pathOf, seenText, audit, see, iconOf,
    at: (n) => numbered[n - 1],
    drawn: () => all('canvas,video').some(visible),           // what changes there leaves no mark on the page
    under: (el) => { const top = covered(el); if (!top) return null; const r = top.getBoundingClientRect();
      return { path: pathOf(top), sheet: r.width * r.height > innerWidth * innerHeight * 0.45 }; },
    listen: (on) => { pulse.baseline = on; if (on) { pulse.noise.clear(); } pulse.marks = []; pulse.first = 0; pulse.start = performance.now(); pulse.invalid = 0; pulse.was = settle(); },
    heard: () => { const is = settle(); return { changes: pulse.marks.length, first: pulse.first ? Math.round(pulse.first - pulse.start) : null, invalid: pulse.invalid,
      url: is.url !== pulse.was.url, focus: is.focus !== pulse.was.focus, scroll: is.scroll !== pulse.was.scroll, values: is.values !== pulse.was.values, active: is.focus }; },
    text: () => squash(textLeaves().map(([el]) => seenText(el)).join('\n')).slice(0, 60000),
    fingerprint: () => { const s = see(200); return JSON.stringify([s.url, s.dialog, s.controls.map((c) => [c.role, c.text, c.icon, c.on, c.open, c.value, c.checked]), s.lines.map((l) => l.text)]); },
  };
})();
