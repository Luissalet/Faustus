import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../..', import.meta.url));
const require = createRequire(import.meta.url);
const deps = process.env.STUDIO_NODE_MODULES ?? path.join(root, 'node_modules');
const ts = require(path.join(deps, 'typescript'));
const { build, transform } = require(path.join(deps, 'esbuild'));

async function bundle(entry) {
  const built = await build({
    absWorkingDir: root, entryPoints: [entry], nodePaths: [deps],
    bundle: true, write: false, platform: 'node', format: 'cjs',
  });
  const result = { exports: {} };
  new Function('module', 'exports', 'require', built.outputFiles[0].text)(
    result, result.exports, require,
  );
  return result.exports;
}

const [chat, model, follow, sessions] = await Promise.all([
  bundle('studio/src/adapters/chat.ts'), bundle('studio/src/screens/studio/model.ts'),
  bundle('studio/src/screens/studio/externalFollow.ts'), bundle('studio/src/adapters/sessions.ts'),
]);
const studio = ts.createSourceFile(
  'Studio.tsx', readFileSync(path.join(root, 'studio/src/screens/Studio.tsx'), 'utf8'),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX,
);

function selectCallback(name, statement) {
  let found;
  function visit(node) {
    if (name && ts.isVariableDeclaration(node) && node.name.getText(studio) === name) {
      found = node.initializer.arguments[0];
    }
    if (!name && ts.isCallExpression(node) && node.expression.getText(studio) === 'useEffect' &&
        node.arguments[0]?.getText(studio).includes(statement)) {
      found = node.arguments[0];
    }
    if (!found) ts.forEachChild(node, visit);
  }
  visit(studio);
  assert.ok(found, name ?? statement);
  return found.getText(studio);
}

async function callback(scope, name, statement) {
  const { code } = await transform('const subject = ' + selectCallback(name, statement), { loader: 'tsx' });
  return new Function(...Object.keys(scope), code + '\nreturn subject;')(...Object.values(scope));
}

const noop = () => undefined;
const ref = (current = null) => ({ current });
const row = (role, text, dbId, historyIndex) =>
  ({ ...model.blankTurn(role, text), dbId, historyIndex, streaming: false });
const event = (value) => 'data: ' + JSON.stringify(value) + '\n\n';
const done = 'data: [DONE]\n\n';
const head = { [chat.RUN_ID_HEADER]: 'run-A' };
const sse = (body) => new Response(body, { headers: head });
const notFound = () => new Response(null, { status: 404 });

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function mockBrowser(t, fetch) {
  const originalFetch = globalThis.fetch;
  const oldStorage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  const storage = new Map();
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true, value: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
  });
  globalThis.fetch = fetch;
  t.after(() => {
    globalThis.fetch = originalFetch;
    if (oldStorage) Object.defineProperty(globalThis, 'localStorage', oldStorage);
    else delete globalThis.localStorage;
  });
}

async function screen({ saved = [], history = async () => ({ turns: saved }) } = {}) {
  const state = { turns: saved, draft: '', busy: false, notices: [], sync: Promise.resolve() };
  const globals = {
    visibleSession: ref('A'), runEpoch: ref(1), controllerRef: ref(), runIdRef: ref(),
    interruptedRejoinRef: ref(), activitySampleRef: ref({}), externalFollowPrevRef: ref(),
    externalFollowGateRef: ref(follow.createExternalFollowGate()),
    freshRef: ref(), pendingSessionRoute: ref(), pinnedRef: ref(false),
    uiEventRef: ref(noop), rejoinRef: ref(noop),
    groupId: null, groupMode: false, sessionId: 'A', panel: { doc: null },
    executionForSend: async () => ({ defaults: {} }), resolveExecutionAutonomy: () => ({}),
    executionPicks: {}, knobs: { mode: 'chat' }, gen: {}, reasoningCaps: {},
    route: null, workspace: '', preset: null, teamEnabled: false, thinkMode: undefined, effortPick: undefined,
    setTurns: (update) => { state.turns = typeof update === 'function' ? update(state.turns) : update; },
    setDraft: (update) => { state.draft = typeof update === 'function' ? update(state.draft) : update; },
    setBusy: (value) => { state.busy = value; }, setNotice: (value) => { state.notices.push(value); },
    setTitle: noop, setLoadError: noop, setAttachments: noop, readAttachmentsFor: () => [],
    loadAgentProgress: async () => [], panelDispatch: noop, refreshSessions: noop,
    refreshActivity: noop, refreshStaleWires: noop, bumpExternalFollow: noop,
    t: (message) => message, say: noop, setConfirmDelete: noop,
    turnsFromHistory: history,
    ...chat, ...model, ...follow, ...sessions,
  };
  globals.patchLast = await callback(globals, 'patchLast');
  const syncIds = await callback(globals, 'syncIds');
  globals.syncIds = (sid) => { state.sync = syncIds(sid); return state.sync; };
  globals.reconcileOutbox = await callback(globals, 'reconcileOutbox');
  globals.rejoin = await callback(globals, 'rejoin');
  globals.rejoinRef.current = globals.rejoin;
  globals.run = await callback(globals, 'run');
  return { g: globals, state };
}

test('unreceived repeat with a different upload retains its own id and gets retried', async (t) => {
  const posts = [];
  mockBrowser(t, async (url, init) => {
    assert.equal(url, '/api/chat_stream');
    posts.push(Object.fromEntries(init.body));
    if (posts.length === 1) throw new TypeError('POST never reached the backend');
    return sse(done);
  });
  const first = chat.sendTurn({
    sessionId: 'A', message: 'Summarize this', mode: 'chat',
    clientMessageId: 'new-send', attachments: ['new-upload'],
  });
  await assert.rejects(first.next(), { name: 'TypeError' });
  assert.equal(chat.pendingOutboxFor('A')?.id, 'new-send');
  const { g } = await screen({
    saved: [row('user', 'Summarize this', 'previous-user', 0), row('assistant', 'Previous answer', 'previous-assistant', 1)],
  });
  await g.reconcileOutbox('A');
  assert.deepEqual(posts.map((form) => [form.client_message_id, form.attachments]), [
    ['new-send', '["new-upload"]'], ['new-send', '["new-upload"]'],
  ]);
});

test('retry preserves an explicit autonomy selection when composer defaults change', async (t) => {
  const posts = [];
  mockBrowser(t, async (_url, init) => {
    posts.push(Object.fromEntries(init.body));
    if (posts.length === 1) throw new TypeError('POST never reached the backend');
    return sse(done);
  });
  const first = chat.sendTurn({
    sessionId: 'A', message: 'Read project files', mode: 'agent',
    clientMessageId: 'read-only-send', autonomyPreset: 'read_only',
  });
  await assert.rejects(first.next(), { name: 'TypeError' });
  const { g } = await screen();
  assert.equal(posts[0].autonomy_preset, 'read_only');
  g.resolveExecutionAutonomy = () => ({ override: 'bounded_autonomous' });
  await (await callback(g, 'reconcileOutbox'))('A');
  assert.deepEqual(posts.map((form) => form.autonomy_preset), ['read_only', 'read_only']);
});

test('fresh steer on a rejoined run is visible even if it matches an earlier ordinary message', async (t) => {
  let pipe;
  mockBrowser(t, async () => sse(new ReadableStream({ start(controller) { pipe = controller; } })));
  const { g, state } = await screen({
    saved: [row('user', 'Add details', 'old-question', 0),
      row('assistant', 'Prior answer', 'old-answer', 1), row('user', 'New question', 'new-question', 2)],
  });
  const applied = deferred();
  g.panelDispatch = (action) => { if (action.type === 'event') applied.resolve(); };
  const joined = (await callback(g, 'rejoin'))('A');
  while (!pipe) await new Promise((resolve) => setImmediate(resolve));
  pipe.enqueue(new TextEncoder().encode(event({
    type: 'steer', text: 'Add details', source: 'user', interrupt: true, sequence: 17,
  })));
  await applied.promise;
  const messages = state.turns.filter((turn) => turn.role === 'user' && turn.text === 'Add details').map((turn) => turn.dbId ?? 'live');
  pipe.enqueue(new TextEncoder().encode(done));
  pipe.close();
  await joined;
  assert.deepEqual(messages, ['old-question', 'live']);
});

test('an accepted steer from before navigation leaves a newly typed draft with the same wording intact', async (t) => {
  const ack = deferred();
  mockBrowser(t, async () => ack.promise);
  const { g, state } = await screen();
  const steerLive = await callback(g, 'steerLive');
  const controller = new AbortController();
  g.controllerRef.current = controller;
  g.runIdRef.current = 'run-A';
  state.draft = 'Continue';
  const accepted = steerLive(state.draft);
  // A -> B -> A, then a different unsent draft with the same text.
  g.visibleSession.current = 'B';
  g.runEpoch.current += 1;
  controller.abort();
  g.visibleSession.current = 'A';
  g.runEpoch.current += 1;
  g.controllerRef.current = new AbortController();
  g.runIdRef.current = 'run-A-new';
  state.draft = 'Continue';
  ack.resolve(Response.json({ accepted: true, ok: true, queued: true }));
  assert.equal(await accepted, true);
  assert.equal(state.draft, 'Continue');
});
