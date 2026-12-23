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
    visibleSession: ref('A'), runEpoch: ref(1), visitRef: ref(0), controllerRef: ref(), runIdRef: ref(),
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

test('a pending send is settled by its saved client id, never by the same words', async (t) => {
  mockBrowser(t, async () => { throw new TypeError('POST never reached the backend'); });
  const send = chat.sendTurn({ sessionId: 'A', message: 'Hi', mode: 'chat', clientMessageId: 'mine' });
  await assert.rejects(send.next(), { name: 'TypeError' });
  const sameWords = [{ ...row('user', 'Hi', 'old', 0), clientId: 'other' }, row('user', 'Hi', 'legacy', 1)];
  assert.equal(chat.settleLandedOutbox('A', sameWords), false);
  assert.equal(chat.pendingOutboxFor('A')?.id, 'mine', 'same words under another id (or none) is another message');
  assert.equal(chat.settleLandedOutbox('A', [...sameWords, { ...row('user', 'Hi', 'saved', 2), clientId: 'mine' }]), true);
  assert.equal(chat.pendingOutboxFor('A'), null);
});

test('steers are matched by their client id: same words, different steer, both shown', () => {
  const old = row('user', 'Continue', 'old-db', 0);
  const live = { ...model.blankTurn('assistant', 'Partial'), streaming: true };
  let turns = [old, model.apply(row('assistant', 'Earlier', 'old-a', 1), { type: 'done' }), live];
  const stream = (clientId) => ({ runId: 'run-A', via: 'stream', clientId, replay: true });
  turns = model.appendSteer(turns, 'Continue', true, undefined, stream('s1'));
  turns = model.appendSteer(turns, 'Continue', false, undefined, { runId: 'run-A', via: 'accepted', clientId: 's1' });
  turns = model.appendSteer(turns, 'Continue', true, undefined, stream('s2'));
  assert.deepEqual(turns.filter((turn) => turn.text === 'Continue').map((turn) => turn.clientId ?? turn.dbId),
    ['old-db', 's1', 's2']);
  // After a reload the saved rows carry their ids and a replay adds nothing.
  const saved = [old, { ...row('user', 'Continue', 'st1', 2), clientId: 's1', steer: true }, { ...row('user', 'Continue', 'st2', 3), clientId: 's2', steer: true }];
  let replayed = model.appendSteer(saved, 'Continue', false, undefined, stream('s1'));
  replayed = model.appendSteer(replayed, 'Continue', false, undefined, stream('s2'));
  assert.equal(replayed.filter((turn) => turn.text === 'Continue').length, 3);
});

test('the steer id travels in the request and back in the stream event', async (t) => {
  let body;
  mockBrowser(t, async (_url, init) => { body = JSON.parse(init.body); return Response.json({ ok: true }); });
  assert.equal(await chat.steerChat('A', 'Go on', { runId: 'run-A', clientSteerId: 'steer-1' }), true);
  assert.deepEqual(body, { text: 'Go on', mode: 'steer', client_steer_id: 'steer-1' });
  assert.equal(await chat.steerChat('A', 'Go on', { runId: 'run-A' }), true);
  assert.deepEqual(body, { text: 'Go on', mode: 'steer' }, 'without an id the request is unchanged');
  assert.equal(chat.decode({ type: 'steer', text: 'Go on', client_steer_id: 'steer-1' }, null).clientSteerId, 'steer-1');
  assert.equal('clientSteerId' in chat.decode({ type: 'steer', text: 'Go on' }, null), false);
});

test('late accepted steer after completed A and navigation A-B-A preserves new draft', { timeout: 30000 }, async (t) => {
  const ack = deferred();
  mockBrowser(t, async (url) => {
    if (url === '/api/chat/steer/A') return ack.promise;
    if (url.startsWith('/api/chat/resume/')) return notFound();
    assert.fail(url);
  });
  const { g, state } = await screen();
  const controller = new AbortController();
  g.controllerRef.current = controller;
  g.runIdRef.current = 'run-A';
  state.draft = 'Same words';
  const accepted = (await callback(g, 'steerLive'))('Same words');
  // Normal completion clears these refs without aborting the signal.
  g.controllerRef.current = null;
  g.runIdRef.current = null;
  for (const sid of ['B', 'A']) {
    g.visibleSession.current = sid;
    g.runEpoch.current += 1;
    const mount = await callback({ ...g, sessionId: sid }, undefined,
      'turnsFromHistory(sessionId, controller.signal, true)');
    mount();
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
  }
  assert.equal(g.controllerRef.current, null);
  assert.equal(controller.signal.aborted, false);
  state.draft = 'Same words';
  ack.resolve(Response.json({ accepted: true, ok: true, queued: true }));
  assert.equal(await accepted, true);
  assert.equal(state.draft, 'Same words');
});

test('legacy live steer with same text as saved prompt is visible after rejoin', () => {
  const prompt = { ...row('user', 'Same words', 'old-prompt', 0), clientId: 'original-send' };
  const rendered = model.appendSteer([prompt, model.blankTurn('assistant')], 'Same words', true, undefined,
    { runId: 'A', via: 'stream', replay: true });
  assert.equal(rendered.filter((turn) => turn.role === 'user' && turn.text === 'Same words').length, 2);
});

test('distinct steer IDs preserve two identical instructions from separate clients', () => {
  const old = { ...row('user', 'Same words', 'old-steer', 0), clientId: 'before' };
  const input = [old, model.blankTurn('assistant')];
  let rendered = input;
  for (const clientId of ['first', 'second']) {
    rendered = model.appendSteer(rendered, 'Same words', false, undefined,
      { runId: 'A', via: 'accepted', clientId });
    rendered = model.appendSteer(rendered, 'Same words', true, undefined,
      { runId: 'A', via: 'stream', replay: true, clientId });
  }
  assert.deepEqual(rendered.filter((turn) => turn.role === 'user').map((turn) => turn.clientId),
    ['before', 'first', 'second']);
});

test('history steer cannot settle a pending chat send with the same client ID', async (t) => {
  mockBrowser(t, async () => { throw new Error('POST never reached the server'); });
  const { g } = await screen();
  g.loadTurnStatus = async () => null;
  g.attachmentsFromMetadata = () => [];
  g.agentMessageFromMetadata = () => null;
  g.loadHistory = async () => ({
    name: 'Chat A', history: [{ role: 'user', content: 'Same words', index: 0,
      metadata: { steer: true, client_steer_id: 'same-id', _db_id: 'old-steer' } }],
  });
  await assert.rejects(chat.sendTurn({ sessionId: 'A', mode: 'chat', message: 'Same words',
    clientMessageId: 'same-id' }).next());
  const history = await (await callback(g, 'turnsFromHistory'))('A');
  assert.equal(chat.settleLandedOutbox('A', history.turns), false);
  assert.equal(chat.pendingOutboxFor('A')?.id, 'same-id');
});

test('an accepted send before headers is reconciled only against its own ID after reload', async (t) => {
  mockBrowser(t, async () => { throw new Error('lost before headers'); });
  await assert.rejects(chat.sendTurn({ sessionId: 'A', mode: 'chat', message: 'Same words',
    clientMessageId: 'local-send', attachments: ['new-file'] }).next());
  const other = { role: 'user', clientId: 'other-device' };
  assert.equal(chat.settleLandedOutbox('A', [other, { role: 'user' }]), false);
  assert.equal(chat.pendingOutboxFor('A')?.attachments[0], 'new-file');
  assert.equal(chat.settleLandedOutbox('A', [other, { role: 'user', clientId: 'local-send' }]), true);
  assert.equal(chat.pendingOutboxFor('A'), null);
});

test('detached incognito send leaves no durable record of its prompt or document', async (t) => {
  mockBrowser(t, async () => { throw new Error('lost before headers'); });
  await assert.rejects(chat.sendTurn({
    sessionId: 'A', mode: 'agent', message: 'Private prompt', incognito: true,
    clientMessageId: 'private-id', docContext: [{ title: 'Private document', content: 'Private passage' }],
  }).next());
  assert.equal(globalThis.localStorage.getItem('faustus_chat_outbox_A'), null, 'nothing durable');
  assert.equal(chat.pendingOutboxFor('A')?.id, 'private-id', 'recoverable from memory in this page');
  chat.clearOutboxFor('A', 'private-id');
});

test('two accepted steers with reverse HTTP responses follow the order of the SSE stream', () => {
  let rendered = [model.blankTurn('assistant')];
  const delivery = (clientId, via) => ({ runId: 'A', clientId, via });
  for (const clientId of ['second', 'first']) {
    rendered = model.appendSteer(rendered, 'Same words', false, undefined, delivery(clientId, 'accepted'));
  }
  for (const clientId of ['first', 'second']) {
    rendered = model.appendSteer(rendered, 'Same words', true, undefined, delivery(clientId, 'stream'));
  }
  assert.deepEqual(rendered.filter((turn) => turn.role === 'user').map((turn) => turn.clientId), ['first', 'second']);
});

test('returning to idle A uses the history receipt before starting another POST', { timeout: 30000 }, async (t) => {
  let phase = 'lost';
  const posts = [];
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) return notFound();
    assert.equal(url, '/api/chat_stream');
    posts.push(init.body.get('client_message_id'));
    if (phase === 'lost') throw new Error('network closed before headers');
    return sse(done);
  });
  await assert.rejects(chat.sendTurn({ sessionId: 'A', mode: 'chat', message: 'Same words',
    clientMessageId: 'already-saved' }).next());
  phase = 'reload-after-replay-expired';
  const saved = [{ ...row('user', 'Same words', 'saved-user', 0), clientId: 'already-saved' },
    row('assistant', 'Saved answer', 'saved-answer', 1)];
  const { g } = await screen({ saved });
  let recovery;
  const reconcile = g.reconcileOutbox;
  g.reconcileOutbox = (sid) => { recovery = reconcile(sid); return recovery; };
  await (await callback(g, 'rejoin'))('A');
  await recovery;
  assert.deepEqual(posts, ['already-saved'], 'saved receipt must prevent a POST after server retention expires');
});

test('finishing another device rejoin still recovers the local pending send', { timeout: 30000 }, async (t) => {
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

test('A-B-A cannot restart a recovery that became settled while awaiting execution defaults', { timeout: 30000 }, async (t) => {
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

test('a late rejected steer from the previous visit cannot abort the current run', { timeout: 30000 }, async (t) => {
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

test('a stale empty-resume history response cannot start a send on the new visit', { timeout: 30000 }, async (t) => {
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
    row('user', 'New prompt', undefined, 2),
    model.blankTurn('assistant'),
  ];
  const turns = model.appendSteer(saved, pattern, true, undefined, {
    runId: 'new-run', via: 'stream', replay: true,
  });
  assert.equal(turns.filter((turn) => turn.steer && turn.text === pattern).length, 2,
    'an old steer for a different prompt hid the live instruction');
});
