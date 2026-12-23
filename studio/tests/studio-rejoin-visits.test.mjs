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
    visibleSession: ref('A'), visitRef: ref(0), runEpoch: ref(1), controllerRef: ref(), runIdRef: ref(),
    interruptedRejoinRef: ref(), activitySampleRef: ref({}), externalFollowPrevRef: ref(),
    externalFollowGateRef: ref(follow.createExternalFollowGate()),
    openedBefore: new Map(), turnsOf: ref(), setOpenedAs: noop, setCatchingUp: noop, setReopen: noop,
    freshRef: ref(), pendingSessionRoute: ref(), pinnedRef: ref(false),
    uiEventRef: ref(noop), rejoinRef: ref(noop),
    groupId: null, groupMode: false, sessionId: 'A', panel: { doc: null },
    executionForSend: async () => ({ defaults: {} }), resolveExecutionAutonomy: () => ({}),
    executionPicks: {}, knobs: { mode: 'chat' }, gen: {}, reasoningCaps: {},
    route: null, workspace: '', preset: null, teamEnabled: false, thinkMode: undefined, effortPick: undefined,
    setTurns: (update) => { state.turns = typeof update === 'function' ? update(state.turns) : update; },
    setDraft: (update) => { state.draft = typeof update === 'function' ? update(state.draft) : update; },
    clearSent: (sent) => { if (sent !== undefined && sent === state.composition) state.draft = ''; },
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



test('finishing a rejoin of another device still recovers this tab’s distinct pending send', async (t) => {
  const submitted = [];
  let offline = true;
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) return sse(event({ delta: 'Other answer', sequence: 1 }) + done);
    assert.equal(url, '/api/chat_stream');
    submitted.push(init.body.get('client_message_id'));
    if (offline) throw new Error('Rejected before reaching server');
    return sse(done);
  });
  const entry = { sessionId: 'A', mode: 'chat', message: 'Same words', clientMessageId: 'local-send' };
  await assert.rejects(chat.sendTurn(entry).next());
  offline = false;
  const saved = [{ ...row('user', 'Same words', 'other-user', 0), clientId: 'other-device' },
    row('assistant', 'Other answer', 'other-answer', 1)];
  const { g } = await screen({ saved });
  let recovery;
  const reconcile = g.reconcileOutbox;
  g.reconcileOutbox = (sid) => { recovery = reconcile(sid); return recovery; };
  await (await callback(g, 'rejoin'))('A');
  await new Promise((resolve) => setImmediate(resolve));
  await recovery;
  assert.deepEqual(submitted, ['local-send', 'local-send'],
    'the other run ended, but the unreceived local message was never retried');
  assert.equal(chat.pendingOutboxFor('A'), null);
});

test('A-B-A cannot restart a recovery that became settled while awaiting execution defaults', async (t) => {
  const submitted = [];
  let offline = true;
  mockBrowser(t, async (url, init) => {
    assert.equal(url, '/api/chat_stream');
    submitted.push(init.body.get('client_message_id'));
    if (offline) throw new Error('Rejected before reaching server');
    return sse(done);
  });
  const entry = { sessionId: 'A', mode: 'chat', message: 'Same words', clientMessageId: 'resolved-elsewhere' };
  await assert.rejects(chat.sendTurn(entry).next());
  offline = false;
  const { g } = await screen();
  const waiting = deferred();
  g.executionForSend = () => waiting.promise;
  const reconcile = await callback(g, 'reconcileOutbox');
  const pending = reconcile('A');
  g.rejoinRef.current = () => undefined;
  for (const sid of ['B', 'A']) {
    g.visibleSession.current = sid;
    const mount = await callback({ ...g, sessionId: sid }, undefined,
      'turnsFromHistory(sessionId, controller.signal, true)');
    mount();
  }
  assert.equal(chat.settleLandedOutbox('A', [{ role: 'user', clientId: 'resolved-elsewhere' }]), true);
  waiting.resolve({ defaults: {} });
  await pending;
  assert.deepEqual(submitted, ['resolved-elsewhere'],
    'the old visit resurrected an outbox entry that had already been cleared');
});


test('a late rejected steer from the previous visit cannot abort the current run', async (t) => {
  const acknowledgement = deferred();
  const posted = [];
  mockBrowser(t, async (url, init) => {
    posted.push({ url, body: JSON.parse(init.body), run: init.headers[chat.RUN_ID_HEADER] });
    return acknowledgement.promise;
  });
  const { g, state } = await screen();
  const oldSubscription = new AbortController();
  const newSubscription = new AbortController();
  g.controllerRef.current = oldSubscription;
  g.runIdRef.current = 'run-before-navigation';
  let fallback = [];
  Object.assign(g, {
    busy: true, attachments: [], sendingMessage: ref(false), newClientId: () => 'steer-old-visit',
    parseCommand: () => null, ensureSession: async () => 'A', setPreparingMessage: noop,
    setAttachments: noop, threadAgent: { usesRunner: false }, pendingModeId: null,
    pendingChatMode: null, withImageReferences: (message) => message,
    run: (...args) => fallback.push(args),
  });
  g.steerLive = await callback(g, 'steerLive');
  const composer = await callback(g, 'send');
  const sending = composer('Same words');
  assert.equal(posted[0].body.client_steer_id, 'steer-old-visit');
  assert.equal(posted[0].run, 'run-before-navigation');
  oldSubscription.abort();
  g.visibleSession.current = 'B';
  g.visitRef.current++;
  g.visibleSession.current = 'A';
  g.visitRef.current++;
  g.controllerRef.current = newSubscription;
  g.runIdRef.current = 'run-current-visit';
  state.draft = 'Same words';
  acknowledgement.resolve(notFound());
  await sending;
  assert.deepEqual({
    aborted: newSubscription.signal.aborted,
    run: g.runIdRef.current,
    draft: state.draft,
    fallback: fallback.length,
  }, { aborted: false, run: 'run-current-visit', draft: 'Same words', fallback: 0 });
});

test('a stale empty-resume history response cannot start a send on the new visit', async (t) => {
  const posted = [];
  let offline = true;
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) return notFound();
    assert.equal(url, '/api/chat_stream');
    posted.push(init.body.get('client_message_id'));
    if (offline) throw new Error('Rejected before reaching server');
    return sse(done);
  });
  await assert.rejects(chat.sendTurn({
    sessionId: 'A', mode: 'chat', message: 'Same words', clientMessageId: 'later-visit',
  }).next());
  offline = false;
  const waiting = deferred();
  const { g } = await screen({ history: () => waiting.promise });
  let recovery;
  const reconcile = g.reconcileOutbox;
  g.reconcileOutbox = (sid) => { recovery = reconcile(sid); return recovery; };
  await (await callback(g, 'rejoin'))('A');
  assert.equal(g.controllerRef.current, null);
  g.visibleSession.current = 'B';
  g.visitRef.current++;
  g.visibleSession.current = 'A';
  g.visitRef.current++;
  waiting.resolve({ turns: [] });
  await new Promise((resolve) => setImmediate(resolve));
  await recovery;
  assert.deepEqual(posted, ['later-visit'], 'history from the old visit started a POST in the new visit');
});


test('legacy live steer cannot consume a steer saved before the current run prompt', () => {
  const pattern = 'Same words';
  const saved = [
    row('user', 'Old interrupted prompt', 'prompt-old', 0),
    { ...row('user', pattern, 'old-steer', 1), steer: true },
    row('user', 'New prompt', 'prompt-new', 2),
    model.blankTurn('assistant'),
  ];
  const turns = model.appendSteer(saved, pattern, true, undefined, {
    runId: 'new-run', via: 'stream', replay: true,
  });
  assert.equal(turns.filter((turn) => turn.steer && turn.text === pattern).length, 2,
    'an old steer for a different prompt hid the live instruction');
});
