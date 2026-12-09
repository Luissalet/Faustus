// The markdown-vault screen's pure logic (docs/ui build contract, "Lot D"):
// wikilink parsing/rewriting and the quick switcher's fuzzy match
// (studio/src/lib/wikilinks.ts), and the adapter's shape guards — every
// reader has to survive a field being absent or the wrong type, since this
// lot was written and tested before the `/api/brain` routes existed to
// answer it (studio/src/adapters/brain.ts).
//
// Bundled with esbuild on the fly; run by tests/test_brain_studio_js.py, or
// by hand:
//   node studio/checks/brain.check.mjs
import { pathToFileURL, fileURLToPath } from 'node:url';
import { dirname, resolve, join } from 'node:path';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..', '..');
const { build } = await import(pathToFileURL(join(root, 'node_modules', 'esbuild', 'lib', 'main.js')).href);

async function load(rel) {
  const { outputFiles: [bundle] } = await build({ entryPoints: [join(root, 'studio', 'src', rel)],
    bundle: true, format: 'esm', platform: 'node', write: false, logLevel: 'silent' });
  return import(`data:text/javascript;base64,${Buffer.from(bundle.text).toString('base64')}`);
}

const wiki = await load('lib/wikilinks.ts');
const brain = await load('adapters/brain.ts');
const markdown = await load('lib/markdown.ts');
const graphSim = await load('screens/brain/graphSim.ts');

let failed = 0;
const assert = (c, msg) => {
  if (!c) {
    failed += 1;
    console.error('FAIL:', msg);
  } else console.log('ok:', msg);
};
const deepEqual = (a, b) => JSON.stringify(a) === JSON.stringify(b);

/* ── wikilinks: parsing ─────────────────────────────────────────────── */
{
  const links = wiki.parseWikilinks('See [[Ada Lovelace]] and [[Bruno|the other one]], also ![[Bluehaven#Overview]].');
  assert(links.length === 3, 'parses three wikilink occurrences');
  assert(links[0].target === 'Ada Lovelace' && links[0].label === 'Ada Lovelace' && !links[0].isEmbed, 'plain [[target]]: label falls back to target');
  assert(links[1].target === 'Bruno' && links[1].label === 'the other one', '[[target|label]] splits on the pipe');
  assert(links[2].isEmbed && links[2].target === 'Bluehaven' && links[2].heading === 'Overview', '![[target#heading]] is an embed with a heading');
}
{
  const targets = wiki.linkTargets('[[A]] and [[B]] and [[A]] again');
  assert(deepEqual(targets, ['A', 'B']), 'linkTargets is de-duplicated, first-seen order');
}
{
  assert(wiki.foldTitle('Café Bluehaven') === wiki.foldTitle('cafe bluehaven'), 'foldTitle is accent/case-insensitive');
}

/* ── wikilinks: resolving against a title index ────────────────────── */
{
  const index = wiki.buildTitleIndex([{ path: 'Entities/person/Ada.md', title: 'Ada Lovelace' }]);
  assert(wiki.resolveTitle(index, 'ada lovelace').path === 'Entities/person/Ada.md', 'resolveTitle is fold-insensitive');
  assert(wiki.resolveTitle(index, 'Somebody Else') === null, 'resolveTitle misses cleanly on an unknown title');
}

/* ── wikilinks: the href scheme the shared markdown parser leaves alone ── */
{
  const resolvedHref = wiki.wikiHref('Entities/person/Ada.md', true);
  const info = wiki.parseWikiHref(resolvedHref);
  assert(info.kind === 'note' && info.path === 'Entities/person/Ada.md', 'wikiHref/parseWikiHref round-trip (resolved)');
  const unresolvedHref = wiki.wikiHref('Some New Note', false);
  const infoNew = wiki.parseWikiHref(unresolvedHref);
  assert(infoNew.kind === 'note-new' && infoNew.path === 'Some New Note', 'wikiHref/parseWikiHref round-trip (unresolved)');
  assert(wiki.parseWikiHref('https://example.org') === null, 'parseWikiHref rejects an ordinary URL');
  // The one contract this module has to keep with lib/markdown.ts: a hash
  // fragment that is not one of ITS OWN special cases comes back unchanged
  // from safeHref. Ported inline rather than importing markdown.ts, so this
  // check still fails loudly if that contract ever changes shape.
  const looksLikeAScheme = /^[a-z][a-z0-9+.-]*:/i.test(resolvedHref);
  assert(!looksLikeAScheme, 'a wikiHref never looks like a URI scheme to safeHref');
}
{
  const index = wiki.buildTitleIndex([{ path: 'Notes/Bruno.md', title: 'Bruno' }]);
  const rewritten = wiki.rewriteWikilinks('Talk to [[Bruno]] about [[Cordera Labs]].', index);
  assert(rewritten.includes('[Bruno](#brain-note='), 'a resolved link becomes a real markdown link');
  assert(rewritten.includes('[Cordera Labs](#brain-note-new='), 'an unresolved link is still a link, tagged as new');
  const embedded = wiki.rewriteWikilinks('![[Bruno]]', index);
  assert(embedded.startsWith('![Bruno](#brain-embed='), 'an embed becomes a markdown image, not a link');
}

/* ── wikilinks: a target with punctuation survives the ROUND TRIP through
   the shared markdown parser (regression: parentheses used to truncate the
   link's href at the first `)`, spilling the rest of the path as stray
   text right after the rendered link) ──────────────────────────────── */
{
  function flattenText(nodes) {
    return nodes.map((n) => (n.kind === 'text' ? n.text : n.children ? flattenText(n.children) : '')).join('');
  }
  function findLink(inlines) {
    for (const n of inlines) {
      if (n.kind === 'link') return n;
      if (n.children) {
        const found = findLink(n.children);
        if (found) return found;
      }
    }
    return null;
  }
  // Characters a typed `[[target]]` may legally contain (the grammar only
  // excludes `]`, `|` and `#` from the target position itself).
  const typedTargets = [
    'The demo app uses Rust (794da9ce)',
    'Café con leche (draft)',
    'She said "hello" (2025)',
    "Bruno's plan (v2)",
    'Simple (a) (b) (c) title',
  ];
  const index = wiki.buildTitleIndex(typedTargets.map((title) => ({ path: `Notes/${title}.md`, title })));
  for (const title of typedTargets) {
    const source = `See [[${title}]] now.`;
    const rewritten = wiki.rewriteWikilinks(source, index);
    const { blocks } = markdown.parseMarkdown(rewritten);
    const para = blocks.find((b) => b.kind === 'para');
    assert(para, `"${title}": still parses to one paragraph`);
    const link = para && findLink(para.children);
    assert(link, `"${title}": the wikilink survives as a single link node`);
    const info = link && wiki.parseWikiHref(link.href);
    assert(info && info.path === `Notes/${title}.md`, `"${title}": the href decodes back to the exact note path (got ${info && info.path})`);
    const text = para && flattenText(para.children);
    assert(text === `See ${title} now.`, `"${title}": no stray markdown syntax leaks into the rendered text (got ${JSON.stringify(text)})`);
  }
  // Characters that CANNOT appear in typed target text (`]`, `#`, `|` close
  // or split the `[[…]]` grammar) can still end up in a resolved note's
  // PATH — vault paths are built server-side from the title, independent of
  // how a link happens to reference them — so `wikiHref` itself, not the
  // wikilink grammar, is what has to survive them.
  const trickyPaths = ['Notes/Roadmap #2.md', 'Notes/Options [A|B].md', "Notes/It's a \"test\" (v1).md", 'Notes/Ångström & Café.md'];
  for (const path of trickyPaths) {
    const href = wiki.wikiHref(path, true);
    const { blocks } = markdown.parseMarkdown(`[label](${href})`);
    const para = blocks.find((b) => b.kind === 'para');
    const link = para && findLink(para.children);
    assert(link, `wikiHref(${JSON.stringify(path)}) stays a single link through the shared parser`);
    const info = link && wiki.parseWikiHref(link.href);
    assert(info && info.path === path, `wikiHref(${JSON.stringify(path)}) round-trips exactly (got ${info && info.path})`);
  }
}

/* ── wikilinks: `[[` autocomplete ──────────────────────────────────── */
{
  const active = wiki.activeWikiAutocomplete('See [[Bru', 9);
  assert(active && active.query === 'Bru' && active.start === 4, 'an open [[query is detected at the caret');
  assert(wiki.activeWikiAutocomplete('See [[Bruno]] here', 18) === null, 'a finished [[…]] does not re-trigger past its close');
  assert(wiki.activeWikiAutocomplete('no brackets here', 5) === null, 'no [[ at all: no autocomplete');
  const applied = wiki.applyWikiAutocomplete('See [[Bru', active, 'Bruno');
  assert(applied.text === 'See [[Bruno]]' && applied.caret === applied.text.length, 'applyWikiAutocomplete splices the title in and closes the brackets');
}

/* ── wikilinks: fuzzy search (the quick switcher) ──────────────────── */
{
  const items = ['Ada Lovelace', 'Bruno', 'Cordera Labs', 'Bluehaven'];
  assert(wiki.fuzzyScore('xyz', 'Ada Lovelace') < 0, 'a subsequence that does not occur scores negative (excluded)');
  assert(wiki.fuzzyScore('ada', 'Ada Lovelace') > wiki.fuzzyScore('a', 'Cordera Labs'), 'a fuller, prefix match beats a scattered one-letter match');
  const ranked = wiki.fuzzySearch('blueh', items, (x) => x);
  assert(ranked[0] === 'Bluehaven', 'fuzzySearch ranks the best match first');
  assert(deepEqual(wiki.fuzzySearch('', items, (x) => x, 2), items.slice(0, 2)), 'an empty query returns the list, capped at the limit');
}

/* ── adapters/brain: every reader survives a missing or malformed field ── */
{
  const status = brain.statusFrom({});
  assert(status.enabled === true && status.notes === 0 && status.lastSync === null, 'statusFrom defaults cleanly on an empty object');
  assert(brain.statusFrom(null).vaultDir === '', 'statusFrom survives null altogether');
}
{
  const tree = brain.noteTreeFrom({ folders: 'not-an-array', notes: [{ path: 'Notes/x.md' }, 'garbage', null] });
  assert(Array.isArray(tree.folders) && tree.folders.length === 0, 'noteTreeFrom drops a malformed folders field to []');
  assert(tree.notes.length === 1, 'noteTreeFrom coerces a bare {path} row and drops the pathless garbage beside it');
  assert(tree.notes[0].title === 'x', 'a note with no title falls back to its filename, extension stripped');
}
{
  const note = brain.readNoteFrom({ path: 'Notes/Idea.md', links: [{ target: 'Missing' }], backlinks: 'nope' });
  assert(note.title === 'Idea', 'readNoteFrom titles a note from its path when the server omits one');
  assert(note.links[0].resolved === false && note.links[0].label === 'Missing', 'a link with no resolved/label flag defaults safely');
  assert(deepEqual(note.backlinks, []), 'a non-array backlinks field becomes []');
  assert(note.editable === true, 'editable defaults true when the field is absent');
}
{
  const graph = brain.brainGraphFrom({ nodes: [{ id: 'Notes/A.md', label: 'A' }, { id: 'Notes/B.md' }], edges: [{ from: 'Notes/A.md', to: 'Notes/B.md' }, { from: 'Notes/A.md', to: 'ghost' }] });
  assert(graph.nodes.length === 2 && graph.nodes[1].label === 'Notes/B.md', 'a node with no label falls back to its id');
  assert(graph.edges.length === 1, 'an edge pointing at an unknown node is dropped, same rule as lib/graph.ts');
}
{
  const profile = brain.entityProfileFrom({ entity: { id: 'e1', name: 'Ada' }, facts: [{ text: 'uses Faustus' }] });
  assert(profile.entity.name === 'Ada' && profile.path === null, 'entityProfileFrom defaults a missing path to null');
  assert(profile.facts[0].validNow === true, 'a fact with no valid_now flag defaults to currently valid');
}
{
  const report = brain.syncReportFrom({ exported: 3, errors: 'not-an-array' });
  assert(report.exported === 3 && deepEqual(report.errors, []), 'syncReportFrom coerces a malformed errors field to []');
}

/* ── adapters/brain: composing a note's file text back from its parts ── */
{
  const note = { path: 'Notes/Idea.md', source: '', generated: '', frontmatter: { tags: ['idea'] } };
  const text = brain.composeNoteContent(note, 'Hello there.');
  assert(text.startsWith('---\ntags: [idea]\n---\n\n'), 'a free note gets a frontmatter block when it has one');
  assert(!text.includes('faustus:generated'), 'a free note with no generated zone gets no marker line');
}
{
  const note = { path: 'Memories/fact/x (a1b2c3d4).md', source: 'mem:a1b2c3d4', generated: '## Validity\nvigente', frontmatter: { kind: 'memory', pinned: true } };
  const text = brain.composeNoteContent(note, 'The user prefers dark mode.');
  assert(text.includes('pinned: true'), 'a boolean frontmatter value is written unquoted');
  assert(text.includes('%% faustus:generated'), 'a generated note keeps the marker line');
  assert(text.trim().endsWith('vigente'), 'the generated zone is carried over unchanged');
}
{
  const yaml = brain.frontmatterToYaml({ tags: ['a', 'b, c'], title: 'Plain', empty: '', missing: undefined });
  assert(yaml.includes('tags: [a, "b, c"]'), 'a list value with a comma inside an item is quoted, the rest are not');
  assert(!yaml.includes('empty') && !yaml.includes('missing'), 'an empty or undefined field is left out of the block entirely');
}

{
  const report = brain.syncReportFrom({ notes: ['a moved to b'], retired: 2 });
  assert(deepEqual(report.notes, ['a moved to b']) && report.retired === 2, 'syncReportFrom reads the phase notes as the list the server sends');
  assert(deepEqual(brain.syncReportFrom({ notes: 'legacy' }).notes, ['legacy']), 'a legacy single-string notes field still reads as one note');
}
{
  const yaml = brain.frontmatterToYaml({ meta: { a: 1 }, refs: [{ u: 'x' }], time: '10:30', ver: '1_000', note: 'yes', when: '2026-09-23T09:17:03Z', day: '2025-01-01', colon: 'a: b' });
  assert(!yaml.includes('[object Object]'), 'a nested mapping is never serialised as [object Object]');
  assert(yaml.includes('meta: {"a":1}') && yaml.includes('refs: [{"u":"x"}]'), 'nested values are written as flow-style JSON, which YAML reads back');
  for (const line of ['time: "10:30"', 'ver: "1_000"', 'note: "yes"', 'when: "2026-09-23T09:17:03Z"', 'day: "2025-01-01"', 'colon: "a: b"']) {
    assert(yaml.includes(line), `a string that could read as another type is quoted (${line})`);
  }
}
{
  const content = '---\n# my own comment\nid: abc\nsource: mem:abc\nkind: memory\ntype: fact\ntime: 10:30\nmeta:\n  nested: 1\naliases:\n- Ada L.\nvalid_until: \'2030-01-01T00:00:00Z\'\n---\n\nText\n\n%% faustus:generated — edits below this line are replaced on the next sync %%\n\n## Validity\n';
  const note = { path: 'Memories/Facts/x (abc).md', source: 'mem:abc', generated: '## Validity', content, frontmatter: { id: 'abc', source: 'mem:abc', kind: 'memory', type: 'fact', time: 630, meta: { nested: 1 }, aliases: ['Ada L.'], valid_until: '2030-01-01T00:00:00Z' } };
  const text = brain.composeNoteContent(note, 'Text', { type: 'preference', valid_until: null });
  assert(text.includes('# my own comment') && text.includes('time: 10:30') && text.includes('meta:\n  nested: 1') && text.includes('aliases:\n- Ada L.'), 'an unpatched key keeps its exact original YAML text');
  assert(text.includes('type: preference') && !text.includes('type: fact'), 'a patched key is rewritten in place');
  assert(text.includes('valid_until: null') && !text.includes('2030-01-01'), 'clearing a field writes an explicit null the server can see');
  assert(brain.composeNoteContent(note, 'Text').startsWith(content.split('\n---\n')[0] + '\n---\n'), 'with no patch the frontmatter block is sent back byte-for-byte');
}
{
  const content = '---\nPrimera seccion, sin dos puntos\n---\nSegunda seccion.\n';
  const note = { path: 'Notes/D.md', source: '', generated: '', content, frontmatter: {} };
  assert(brain.composeNoteContent(note, content.trimEnd()) === content, 'a leading --- block that is not frontmatter stays body text');
}

/* ── graphSim: the live force layout's pure math ─────────────────────── */
{
  // A path graph (A-B-C-D-E-F) seeded far from equilibrium — every energy
  // check below relies on the system actually having somewhere to settle.
  const ids = ['A', 'B', 'C', 'D', 'E', 'F'];
  const edges = [];
  for (let i = 0; i < ids.length - 1; i += 1) edges.push({ from: ids[i], to: ids[i + 1], kind: 'link', confidence: null, trust: 'declared', why: '', meta: {} });
  const positions = {};
  for (const id of ids) positions[id] = { x: 400 + (id.charCodeAt(0) % 5) * 260 - 500, y: 300 + ((id.charCodeAt(0) * 7) % 5) * 220 - 400 };
  const sim = graphSim.initSim(positions, ids);

  let energyAt5 = 0;
  for (let step = 1; step <= 5; step += 1) energyAt5 = graphSim.stepSimulation(sim, edges, { width: 800, height: 600 });
  let energyAt120 = 0;
  for (let step = 6; step <= 120; step += 1) energyAt120 = graphSim.stepSimulation(sim, edges, { width: 800, height: 600 });
  assert(energyAt120 < energyAt5, `energy decays as the simulation runs (5-step ${energyAt5.toFixed(4)} → 120-step ${energyAt120.toFixed(4)})`);
  assert(graphSim.isSettled(energyAt120), 'a path graph with no more forces to resolve settles under REST_ENERGY');

  const fixedSim = graphSim.initSim(positions, ids);
  fixedSim.nodes.get('A').fixed = true;
  const beforeAX = fixedSim.nodes.get('A').x;
  const beforeAY = fixedSim.nodes.get('A').y;
  for (let step = 0; step < 30; step += 1) graphSim.stepSimulation(fixedSim, edges, { width: 800, height: 600 });
  assert(fixedSim.nodes.get('A').x === beforeAX && fixedSim.nodes.get('A').y === beforeAY, 'a fixed (dragged) node never moves, even as forces act on its neighbours');
  assert(fixedSim.nodes.get('B').x !== positions.B.x || fixedSim.nodes.get('B').y !== positions.B.y, "the fixed node's neighbour still moves");
}
{
  const positions = { A: { x: -100, y: 50 }, B: { x: 300, y: -80 }, C: { x: 60, y: 220 } };
  const ids = ['A', 'B', 'C'];
  const viewport = { width: 640, height: 400 };
  const pad = 30;
  const t = graphSim.fitTransform(positions, ids, viewport, pad);
  for (const id of ids) {
    const s = graphSim.worldToScreen(t, positions[id]);
    assert(s.x >= pad - 0.5 && s.x <= viewport.width - pad + 0.5, `fitTransform keeps node ${id} inside the viewport horizontally (x=${s.x.toFixed(1)})`);
    assert(s.y >= pad - 0.5 && s.y <= viewport.height - pad + 0.5, `fitTransform keeps node ${id} inside the viewport vertically (y=${s.y.toFixed(1)})`);
  }
  assert(graphSim.fitTransform({}, [], viewport).scale > 0, 'fitTransform on an empty graph still returns a usable (non-zero) scale');
}
{
  const positions = { A: { x: 0, y: 0 }, B: { x: 100, y: 0 }, C: { x: 100, y: 100 } };
  const ids = ['A', 'B', 'C'];
  const t = { scale: 1, tx: 50, ty: 50 };
  const radiusFor = () => 10;
  assert(graphSim.hitTest(ids, positions, radiusFor, t, { x: 50, y: 50 }) === 'A', 'hitTest finds the node under the point (A, centred by the transform)');
  assert(graphSim.hitTest(ids, positions, radiusFor, t, { x: 150, y: 50 }) === 'B', 'hitTest finds a different node under a different point (B)');
  assert(graphSim.hitTest(ids, positions, radiusFor, t, { x: 400, y: 400 }) === null, 'hitTest misses cleanly on empty space');
  const neighbors = graphSim.neighborsOf('A', [{ from: 'A', to: 'B', kind: 'link', confidence: null, trust: 'declared', why: '', meta: {} }]);
  assert(neighbors.has('B') && !neighbors.has('C'), 'neighborsOf collects only the directly linked nodes');
}
{
  const t = { scale: 1, tx: 0, ty: 0 };
  const cursor = { x: 240, y: 130 };
  const worldBefore = graphSim.screenToWorld(t, cursor);
  const zoomed = graphSim.zoomAround(t, cursor, 2.4);
  const worldAfter = graphSim.screenToWorld(zoomed, cursor);
  assert(Math.abs(worldBefore.x - worldAfter.x) < 1e-6 && Math.abs(worldBefore.y - worldAfter.y) < 1e-6, 'zoomAround keeps the world point under the cursor fixed on screen');
  assert(zoomed.scale > t.scale, 'zoomAround with factor > 1 actually zooms in');
  const clampedOut = graphSim.zoomAround(t, cursor, 0.0001);
  assert(clampedOut.scale === graphSim.ZOOM_MIN, 'zoomAround clamps at ZOOM_MIN rather than collapsing to zero');
  const worldAfterClamp = graphSim.screenToWorld(clampedOut, cursor);
  assert(Math.abs(worldBefore.x - worldAfterClamp.x) < 1e-6, 'the cursor point still stays fixed once the zoom factor is clamped');
}

/* ── graphSim: collision (no node overlap) ───────────────────────────── */
{
  // A dense, evenly-degreed 40-node cluster seeded on top of itself (the
  // hardest case: every pair starts at zero distance) with a moderately
  // high average degree, wide enough that repulsion and the link springs
  // never do the untangling alone — this is exactly what `resolveCollisions`
  // exists for.
  const n = 40;
  const ids = Array.from({ length: n }, (_, i) => `n${i}`);
  const positions = {};
  for (const id of ids) positions[id] = { x: 400 + (graphSim.hash01(`x:${id}`) - 0.5) * 40, y: 300 + (graphSim.hash01(`y:${id}`) - 0.5) * 40 };
  const edges = [];
  for (let i = 0; i < n; i += 1) {
    for (let k = 1; k <= 3; k += 1) edges.push({ from: ids[i], to: ids[(i + k) % n], kind: 'link', confidence: null, trust: 'declared', why: '', meta: {} });
  }
  const degree = {};
  for (const e of edges) {
    degree[e.from] = (degree[e.from] || 0) + 1;
    degree[e.to] = (degree[e.to] || 0) + 1;
  }
  const radiusFor = (id) => graphSim.nodeRadius(degree[id]);
  const sim = graphSim.initSim(positions, ids);
  const PADDING = 2;
  let settled = false;
  for (let step = 0; step < 400; step += 1) {
    const energy = graphSim.stepSimulation(sim, edges, { width: 900, height: 700, collisionPadding: PADDING }, radiusFor);
    if (graphSim.isSettled(energy)) {
      settled = true;
      break;
    }
  }
  assert(settled, 'a dense 40-node cluster with collisions on eventually reports settled');
  let worstOverlap = 0;
  for (let i = 0; i < ids.length; i += 1) {
    for (let j = i + 1; j < ids.length; j += 1) {
      const a = sim.nodes.get(ids[i]);
      const b = sim.nodes.get(ids[j]);
      const dist = Math.hypot(a.x - b.x, a.y - b.y);
      const minDist = radiusFor(ids[i]) + radiusFor(ids[j]);
      worstOverlap = Math.max(worstOverlap, minDist - dist);
    }
  }
  assert(worstOverlap <= 0.5, `no two nodes overlap once a dense cluster has settled (worst overlap ${worstOverlap.toFixed(3)}px)`);

  const withoutRadius = graphSim.initSim(positions, ids);
  graphSim.stepSimulation(withoutRadius, edges, { width: 900, height: 700 });
  assert(typeof withoutRadius.nodes.get(ids[0]).x === 'number', 'stepSimulation with no radiusFor still runs (collision pass is opt-in)');
}

/* ── graphSim: label decluttering ────────────────────────────────────── */
{
  const boxesOverlap = (a, b) => a.x < b.x + b.width && a.x + a.width > b.x && a.y < b.y + b.height && a.y + a.height > b.y;
  const noOverlaps = (ids, boxById) => {
    for (let i = 0; i < ids.length; i += 1) {
      for (let j = i + 1; j < ids.length; j += 1) {
        if (boxesOverlap(boxById.get(ids[i]), boxById.get(ids[j]))) return false;
      }
    }
    return true;
  };

  // Three labels crammed into the same few pixels: only non-overlapping
  // ones can survive together.
  const transform = { scale: 1, tx: 0, ty: 0 };
  const boxes = [
    graphSim.labelBox('a', { x: 0, y: 0 }, 6, 'Alpha', transform),
    graphSim.labelBox('b', { x: 2, y: 1 }, 6, 'Beta', transform),
    graphSim.labelBox('c', { x: 400, y: 400 }, 6, 'Gamma, far away', transform),
  ];
  const kept = graphSim.declutterLabels(boxes);
  const boxById = new Map(boxes.map((b) => [b.id, b]));
  assert(kept.has('a'), 'the first (highest-priority) label of an overlapping pair is kept');
  assert(!kept.has('b'), 'the second label of an overlapping pair is dropped rather than drawn on top of the first');
  assert(kept.has('c'), 'a label nowhere near the crowded pair is kept regardless of priority order');
  assert(noOverlaps([...kept], boxById), 'declutterLabels returns a set of genuinely non-overlapping boxes');

  // `alwaysShow` reorders so a low-priority-by-position id still wins its
  // overlap against one that was not required.
  const reordered = graphSim.declutterLabels(boxes, new Set(['b']));
  assert(reordered.has('b') && !reordered.has('a'), 'alwaysShow moves its id to the front of the priority order');

  // A denser field of labels (some genuinely non-overlapping, some stacked)
  // still comes back with no two kept boxes touching.
  const many = [];
  for (let i = 0; i < 30; i += 1) {
    const cluster = i % 5; // five spots, six labels stacked on each
    many.push(graphSim.labelBox(`m${i}`, { x: cluster * 3, y: cluster * 3 }, 5, `Node ${i}`, transform));
  }
  const keptMany = graphSim.declutterLabels(many);
  const manyById = new Map(many.map((b) => [b.id, b]));
  assert(keptMany.size > 0 && keptMany.size < many.length, 'a stacked field of labels keeps some and drops the overlapping rest');
  assert(noOverlaps([...keptMany], manyById), 'declutterLabels stays overlap-free on a larger, denser field too');
}

/* ── graphSim: the Brain-specific node radius range ──────────────────── */
{
  assert(graphSim.nodeRadius(0) >= 4 && graphSim.nodeRadius(0) <= 5, `an isolated note gets close to the floor of the range (got ${graphSim.nodeRadius(0)})`);
  assert(graphSim.nodeRadius(200) <= 14, `even a very high degree never exceeds the capped radius (got ${graphSim.nodeRadius(200)})`);
  assert(graphSim.nodeRadius(8) > graphSim.nodeRadius(1), 'a busier node still draws bigger than a quieter one');
}

/* ── Central memory lanes (`mopple_lanes` on the status) ────────────── */
{
  const empty = brain.statusFrom({});
  assert(deepEqual(empty.centralMemory.map((l) => l.key), ['brain', 'memory', 'rag', 'context']), 'statusFrom always yields the four lanes, in a fixed order');
  assert(empty.centralMemory.every((l) => l.backend === 'local' && l.comparisons === 0 && l.reachable === null && l.lastTs === null), 'a lane the server did not report is a quiet local lane');
  assert(empty.centralMemory.map((l) => l.setting).join() === 'brain_backend,memory_backend,rag_backend,context_backend', 'each lane names the setting the PUT writes');

  const status = brain.statusFrom({
    mopple_lanes: {
      brain: { backend: 'shadow', effective: 'shadow', comparisons: 7, mean_overlap: 0.6234, errors: 0, last_error: null, mopple_reachable: true, dropped: 2, queue_max: 64, last_ts: '2026-12-09T10:00:00Z' },
      memory: { backend: 'mopple', comparisons: 3, mean_overlap: null, errors: 3, last_error: { ts: '2026-12-09T10:01:00Z', error: 'hub unreachable' }, mopple_reachable: false, dropped: 0 },
      rag: { backend: 'weird', comparisons: 'many', mean_overlap: 7, mopple_reachable: 'yes' },
      context: { backend: 'shadow', comparisons: 4, errors: 1, last_error: { ts: '2026-12-09T10:02:00Z', error: 'tool_error' }, mopple_reachable: true },
    },
  });
  const [b, m, r, c] = status.centralMemory;
  assert(b.backend === 'shadow' && b.comparisons === 7 && b.meanOverlap === 0.6234 && b.reachable === true && b.dropped === 2 && b.queueMax === 64 && b.lastTs === '2026-12-09T10:00:00Z', 'a full brain lane is read field by field');
  assert(m.backend === 'mopple' && m.effective === 'shadow', '`mopple` is kept as the setting and reported as running in shadow');
  assert(m.lastError && m.lastError.error === 'hub unreachable' && m.reachable === false, 'the last error and reachability come through');
  assert(r.backend === 'local' && r.comparisons === 0 && r.meanOverlap === 1 && r.reachable === null, 'bad types fall back (unknown backend -> local, overlap clamped to 1, non-boolean reachability -> unknown)');

  assert(brain.laneAttention(b) === 'ok', 'a responding shadow lane with no errors is ok');
  assert(brain.laneAttention(m) === 'unreachable', 'an unreachable central memory outranks the error count');
  assert(brain.laneAttention(c) === 'errors', 'errors in the window are flagged when the central memory still answers');
  assert(brain.laneAttention({ ...c, backend: 'local' }) === 'off', 'a local lane is never an alarm, whatever its old counters say');
  assert(brain.laneAttention({ ...b, comparisons: 0, reachable: null }) === 'idle', 'a shadow lane with no comparison yet is waiting, not ok');

  assert(brain.formatOverlap(null) === '—' && brain.formatOverlap(0.6234) === '62 %' && brain.formatOverlap(1) === '100 %', 'formatOverlap rounds to a whole percentage, dash when unknown');
  const long = brain.summarizeLaneError('line one\n   line two ' + 'x'.repeat(300));
  assert(long.length === 120 && long.endsWith('…') && !long.includes('\n'), 'summarizeLaneError keeps one line, cut to the limit with an ellipsis');
  assert(brain.summarizeLaneError('  short  ') === 'short', 'a short error is only trimmed');
  assert(brain.laneBackendFrom(' Shadow ') === 'shadow' && brain.laneBackendFrom(undefined) === 'local', 'laneBackendFrom normalises case and falls back to local');
}
/* ── Central memory real read (`read_available` / `read` on a lane) ───── */
{
  const status = brain.statusFrom({
    mopple_lanes: {
      brain: { backend: 'mopple', effective: 'shadow', read_available: false, read_unavailable_code: 'brain_live_vault', read_unavailable_reason: 'a sentence' },
      memory: {
        backend: 'mopple', effective: 'mopple', read_available: true,
        read: { reads: 5, served_by_mopple: 3, fallbacks: 2, local_only: 0, last_fallback_reason: 'timeout', last_fallback_ts: '2026-12-09T10:00:00Z',
          mopple_ms_p50: 41.5, mopple_ms_p95: 120, last_ts: '2026-12-09T10:01:00Z', last_outcome: 'mopple', timeout_ms: 800, breaker: 'closed' },
      },
      rag: { backend: 'shadow', effective: 'shadow', read_available: false, read_unavailable_code: 'rag_scores', read: { reads: 9 } },
      context: { backend: 'mopple', effective: 'mopple', read_available: true, read: { reads: 2, last_outcome: 'fallback', breaker: 'weird' } },
    },
  });
  const [b, m, r, c] = status.centralMemory;
  assert(b.effective === 'shadow' && b.readAvailable === false && b.readUnavailableCode === 'brain_live_vault' && b.read === null, 'a lane without a real read keeps its code and has no read counters');
  assert(m.effective === 'mopple' && m.readAvailable === true && m.read && m.read.servedByMopple === 3 && m.read.fallbacks === 2, 'the real-read counters are read');
  assert(m.read.lastFallbackReason === 'timeout' && m.read.moppleMsP50 === 41.5 && m.read.moppleMsP95 === 120 && m.read.timeoutMs === 800, 'reason, latencies and deadline come through');
  assert(r.read === null && r.readUnavailableReason === null, 'a read block on a lane without a real read is ignored');
  assert(c.read && c.read.breaker === 'closed' && c.read.lastFallbackReason === null && c.read.moppleMsP50 === null, 'bad read fields fall back');
  assert(brain.laneAttention(m) === 'ok', 'a real read whose last read was served is ok');
  assert(brain.laneAttention(c) === 'fallback', 'a real read whose last read fell back draws attention');
  assert(brain.laneAttention({ ...m, read: { ...m.read, breaker: 'open' } }) === 'unreachable', 'an open breaker is unreachable');
  assert(brain.laneAttention({ ...m, read: { ...m.read, reads: 0 } }) === 'idle', 'no read yet is idle');
  assert(brain.laneAttention({ ...m, backend: 'local', effective: 'local' }) === 'off', 'a local lane is off');
  const older = brain.statusFrom({ mopple_lanes: { memory: { backend: 'mopple' } } }).centralMemory[1];
  assert(older.readAvailable === null && older.effective === 'shadow' && older.read === null, 'an older server that says nothing about the read is read as shadow');
}
console.log(failed === 0 ? 'ok brain' : `FAIL: ${failed} assertion(s) failed`);
process.exit(failed === 0 ? 0 : 1);
