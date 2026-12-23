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

test('accepted instruction clears the draft even if SSE finishes before the HTTP response', async (t) => {
  const ack = deferred();
  mockBrowser(t, async (_url, init) => {
    assert.equal(JSON.parse(init.body).text, 'Continue once');
    return ack.promise;
  });
  const { g, state } = await screen({ saved: [row('user', 'Question', 'q', 0)] });
  g.clearSent = (sent) => { if (sent === 'composition-1') state.draft = ''; };
  const steerLive = await callback(g, 'steerLive');
  const controller = new AbortController();
  g.controllerRef.current = controller;
  g.runIdRef.current = 'run-A';
  state.draft = 'Continue once';
  const accepted = steerLive(state.draft, 'composition-1');
  // The actual reducer handles the SSE echo before the POST response arrives.
  state.turns = model.appendSteer(state.turns, state.draft, true, undefined,
    { runId: 'run-A', signal: controller.signal, via: 'stream' });
  g.patchLast((turn) => model.apply(turn, { type: 'done' }));
  g.controllerRef.current = null;
  g.runIdRef.current = null;
  ack.resolve(Response.json({ accepted: true, ok: true, queued: true }));
  assert.equal(await accepted, true, 'the server accepted this instruction');
  assert.equal(state.turns.filter((turn) => turn.text === 'Continue once').length, 1);
  assert.equal(state.draft, '', 'the same view must not leave the accepted text ready to send again');
});

test('returning to a running chat does not duplicate an instruction present in history', { timeout: 120000 }, async (t) => {
  const saved = [row('user', 'Question', 'q', 0), { ...row('user', 'Continue', 'steer-db', 1), steer: true /* metadata.steer */ }];
  let pipe;
  mockBrowser(t, async () => sse(new ReadableStream({ start(controller) { pipe = controller; } })));
  const { g, state } = await screen({ saved });
  const applied = deferred();
  g.panelDispatch = (action) => { if (action.type === 'event') applied.resolve(); };
  const rejoin = callback(g, 'rejoin').then((open) => open('A'));
  while (!pipe) await new Promise((resolve) => setImmediate(resolve));
  pipe.enqueue(new TextEncoder().encode(event({
    type: 'steer', text: 'Continue', interrupt: true, source: 'user', sequence: 4,
  })));
  await applied.promise;
  const seenWhileLive = state.turns.filter((turn) => turn.text === 'Continue').map((turn) => turn.dbId);
  pipe.enqueue(new TextEncoder().encode(done));
  pipe.close();
  await rejoin;
  assert.deepEqual(seenWhileLive, ['steer-db']);
});

test('detaching and recovering an unreceived send preserves agent and incognito flags', { timeout: 120000 }, async (t) => {
  const posted = [];
  const firstPost = deferred();
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) return notFound();
    assert.equal(url, '/api/chat_stream');
    posted.push(Object.fromEntries(new URLSearchParams(init.body)));
    if (posted.length > 1) return sse(done);
    return new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
      firstPost.resolve();
    });
  });
  const otherHistory = deferred();
  const { g, state } = await screen({ history: (sid) => sid === 'B' ? otherHistory.promise : Promise.resolve({ turns: [] }) });
  g.knobs = { mode: 'agent', plan: true, bash: true, incognito: true };
  const run = await callback(g, 'run');
  const running = run('A', 'Prepare a plan');
  await Promise.race([firstPost.promise, running.then(() => assert.fail('initial POST never started'))]);
  assert.equal(posted[0].mode, 'agent');
  assert.equal(posted[0].incognito, 'true');
  const switchChat = async (target) => {
    g.visibleSession.current = target;
    await (await callback({ ...g, sessionId: target }, undefined,
      'turnsFromHistory(sessionId, controller.signal, true)'))();
  };
  // Drive the view-detachment branch of Studio's actual history effect.
  await switchChat('B');
  await running;
  g.visibleSession.current = 'A';
  state.turns = [];
  const recover = g.reconcileOutbox;
  let recovering;
  g.reconcileOutbox = (sid) => { recovering = recover(sid); return recovering; };
  await (await callback(g, 'rejoin'))('A');
  // The recovery first reads the saved history, then posts.
  for (let i = 0; i < 500 && !recovering; i++) await new Promise((resolve) => setImmediate(resolve));
  await recovering;
  t.diagnostic('POST forms observed: ' + posted.length);
  assert.equal(posted.length, 2, 'the unreceived send is recovered once');
  // The old release did not recover detached sends. Any newly automatic
  // second POST must preserve the initial mode and id.
  for (const replay of posted.slice(1)) {
    assert.deepEqual(
      [replay.client_message_id, replay.mode, replay.plan_mode, replay.incognito, replay.no_memory],
      [posted[0].client_message_id, 'agent', 'true', 'true', 'true'],
      'a newly automatic POST must preserve the initial mode and privacy flags',
    );
  }
});

test('normal send associates saved IDs and edit/delete send the intended IDs', async (t) => {
  let history = [row('user', 'Old', 'old', 0), row('assistant', 'Old answer', 'old-a', 1)];
  const postEvents = event({ delta: 'New answer', sequence: 1 }) + done;
  const calls = [];
  mockBrowser(t, async (url, init) => {
    if (url === '/api/chat_stream') return sse(postEvents);
    assert.equal(init.method, 'POST');
    calls.push([url, JSON.parse(init.body)]);
    return Response.json({ ok: true });
  });
  const { g, state } = await screen({ saved: history, history: async () => ({ turns: history }) });
  history = [...history, row('user', 'New', 'new', 2), row('assistant', 'New answer', 'new-a', 3)];
  await g.run('A', 'New');
  await state.sync;
  const question = state.turns.find((turn) => turn.text === 'New');
  const answer = state.turns.find((turn) => turn.text === 'New answer');
  assert.equal(question?.dbId, 'new');
  assert.equal(answer?.dbId, 'new-a');
  g.regenerateFrom = noop;
  await (await callback(g, 'onEdit'))(question, 'Edited', false);
  await (await callback(g, 'deleteNow'))(answer);
  assert.deepEqual(calls, [
    ['/api/session/A/edit-message', { msg_id: 'new', content: 'Edited' }],
    ['/api/session/A/delete-messages', { msg_ids: ['new-a'] }],
  ]);
  assert.equal(state.turns.at(-1).text, 'Edited');
});

test('a first stream cut while its run is alive is picked up again and shows the answer once', async (t) => {
  const requests = [];
  mockBrowser(t, async (url) => {
    requests.push(url);
    if (requests.length === 1) return sse(event({ delta: 'First half', sequence: 1 }));
    // The server replays the run from its start to whoever subscribes.
    return sse(event({ delta: 'First half', sequence: 1 }) + event({ delta: ' and second half', sequence: 2 }) + done);
  });
  const shown = (turns) => turns.map((turn) => [turn.role, turn.text]);
  let streamed;
  const { g, state } = await screen({ history: async () => {
    const question = row('user', 'Question', 'q', 0);
    if (requests.length < 2) return { turns: [question] };
    streamed ??= shown(state.turns);
    return { turns: [question, row('assistant', 'First half and second half', 'a', 1)] };
  } });
  // Nothing was running when the person pressed Send; the activity poll sees
  // the run while the page is still reading the first stream.
  g.externalFollowPrevRef.current = { live: false, runId: '', messageCount: 0, lastMessageAt: '' };
  const live = { live: true, runId: 'run-A', messageCount: 1, lastMessageAt: '' };
  const follow = async () => (await callback(g, undefined, 'if (groupId || !sessionId || !openFollowMark)'))();
  Object.assign(g, { openFollowMark: live, chatActivity: { runs: {} } });
  const reading = new AbortController();
  g.controllerRef.current = reading;
  await follow();
  assert.deepEqual(requests, [], 'while the first stream is read, nobody else subscribes');
  g.controllerRef.current = null;
  await g.run('A', 'Question');
  await state.sync;
  let rejoined;
  g.rejoinRef.current = (...args) => { rejoined = g.rejoin(...args); return rejoined; };
  await follow();
  for (let i = 0; i < 500 && !rejoined; i++) await new Promise((resolve) => setImmediate(resolve));
  await rejoined;
  assert.deepEqual(requests, ['/api/chat_stream', '/api/chat/resume/A?run_id=run-A']);
  const whole = [['user', 'Question'], ['assistant', 'First half and second half']];
  assert.deepEqual(streamed, whole, 'as it arrived');
  assert.deepEqual(shown(state.turns), whole, 'as it was saved');
});

test('a detached send that completed during rejoin does not POST again on the next visit', { timeout: 120000 }, async (t) => {
  const sent = deferred();
  const posted = [];
  let resumes = 0;
  let recovering;
  const history = [row('user', 'Question', 'q', 0), row('assistant', 'Persisted answer', 'a', 1)];
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) {
      if (++resumes === 1) return sse(event({ delta: 'Persisted answer', sequence: 1 }) + done);
      return notFound();
    }
    assert.equal(url, '/api/chat_stream');
    posted.push(init.body.get('client_message_id'));
    // The server saves the message with the client's id in its metadata.
    history[0] = { ...history[0], clientId: posted[0] };
    if (posted.length > 1) {
      return new Response(done, { headers: { ...head, 'X-Faustus-Idempotent-Replay': '1' } });
    }
    return new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
      sent.resolve();
    });
  });
  const { g, state } = await screen({ saved: history.slice(0, 1), history: async () => ({ turns: history }) });
  const run = g.run('A', 'Question');
  await Promise.race([sent.promise, run.then(() => assert.fail('initial POST never started'))]);
  g.visibleSession.current = 'B';
  g.controllerRef.current.abort();
  g.controllerRef.current = null;
  await run;
  g.visibleSession.current = 'A';
  state.turns = history.slice(0, 1);
  const recover = g.reconcileOutbox;
  g.reconcileOutbox = (sid) => { recovering = recover(sid); return recovering; };
  const rejoin = await callback(g, 'rejoin');
  await rejoin('A'); // run is active and identified; the accepted answer is now in history
  assert.deepEqual(state.turns.map((turn) => turn.dbId), ['q', 'a']);
  await rejoin('A'); // next open, with no active run
  await recovering;
  if (posted.length > 1) assert.equal(posted[1], posted[0]);
  assert.equal(posted.length, 1, 'a persisted send must leave no browser POST to retry');
});

test('edit and delete remain available after a steer before the first answer delta', async (t) => {
  const stored = [
    row('user', 'Initial question', 'q', 0), row('user', 'Redirect', 'st', 1),
    row('assistant', 'Redirected answer', 'a', 2),
  ];
  mockBrowser(t, async () => sse(event({
    type: 'steer', text: 'Redirect', source: 'user', interrupt: true, sequence: 1,
  }) + event({ delta: 'Redirected answer', sequence: 2 }) + done));
  const { g, state } = await screen({ history: async () => ({ turns: stored }) });
  const writes = [];
  g.regenerateFrom = noop;
  g.editMessage = async (...args) => { writes.push(['edit', ...args]); };
  g.deleteMessages = async (...args) => { writes.push(['delete', ...args]); };
  await g.run('A', 'Initial question');
  await state.sync;
  const question = state.turns.find((turn) => turn.text === 'Initial question');
  await (await callback(g, 'onEdit'))(question, 'Edited', false);
  await (await callback(g, 'deleteNow'))(question);
  assert.deepEqual(writes, [['edit', 'A', 'q', 'Edited'], ['delete', 'A', ['q']]]);
});

test('a failed idle history refresh does not strand a pending send after resume HTTP 502', async (t) => {
  const postIds = [];
  let recovering;
  mockBrowser(t, async (url, init) => {
    if (url.startsWith('/api/chat/resume/')) return new Response(null, { status: 502 });
    assert.equal(url, '/api/chat_stream');
    postIds.push(init.body.get('client_message_id'));
    if (postIds.length === 1) throw new TypeError('POST never reached the server');
    return sse(done);
  });
  const uncertain = chat.sendTurn({
    sessionId: 'A', message: 'Please keep this', mode: 'chat', clientMessageId: 'uncertain',
  });
  await assert.rejects(uncertain.next(), { name: 'TypeError' });
  assert.equal(chat.pendingOutboxFor('A')?.id, 'uncertain');
  let historyReads = 0;
  const { g } = await screen({
    history: async () => {
      if (++historyReads === 1) throw new TypeError('history request failed once');
      return { turns: [] };
    },
  });
  const recover = g.reconcileOutbox;
  g.reconcileOutbox = (sid) => { recovering = recover(sid); return recovering; };
  await (await callback(g, 'rejoin'))('A');
  await recovering;

  // New successful activity polls say the server is idle. Only the first
  // history GET fails. The next unchanged sample must still reconcile the send.
  const mark = { live: false, runId: '', messageCount: 0, lastMessageAt: '' };
  g.externalFollowPrevRef.current = mark;
  g.openFollowMark = mark;
  for (let i = 0; i < 2; i++) {
    g.chatActivity = { runs: {} };
    g.activitySampleRef.current = g.chatActivity;
    await (await callback(g, undefined, 'if (groupId || !sessionId || !openFollowMark)'))();
    await recovering;
  }
  assert.deepEqual({
    postIds, pending: chat.pendingOutboxFor('A')?.id ?? null,
  }, { postIds: ['uncertain', 'uncertain'], pending: null });
});
