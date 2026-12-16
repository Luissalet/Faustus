import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const require = createRequire(import.meta.url);
const root = fileURLToPath(new URL('../..', import.meta.url));
const deps = process.env.STUDIO_NODE_MODULES ?? path.join(root, 'node_modules');
const ts = require(path.join(deps, 'typescript'));
const { build, transform } = require(path.join(deps, 'esbuild'));

async function bundle(entry) {
  const built = await build({
    entryPoints: [path.join(root, entry)],
    bundle: true,
    write: false,
    platform: 'node',
    format: 'cjs',
    nodePaths: [deps],
    logLevel: 'silent',
  });
  const result = { exports: {} };
  new Function('module', 'exports', 'require', built.outputFiles[0].text)(
    result, result.exports, require,
  );
  return result.exports;
}

const [chat, model, follow] = await Promise.all([
  bundle('studio/src/adapters/chat.ts'),
  bundle('studio/src/screens/studio/model.ts'),
  bundle('studio/src/screens/studio/externalFollow.ts'),
]);
const studio = ts.createSourceFile(
  'Studio.tsx', readFileSync(path.join(root, 'studio/src/screens/Studio.tsx'), 'utf8'),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX,
);

function named(name) {
  let found;
  function visit(node) {
    if (ts.isVariableDeclaration(node) && node.name.getText(studio) === name) found = node;
    if (!found) ts.forEachChild(node, visit);
  }
  visit(studio);
  return found;
}

async function callback(name, scope) {
  const declaration = named(name);
  assert.ok(declaration);
  const { code } = await transform('const subject = ' + declaration.initializer.arguments[0].getText(studio), { loader: 'tsx' });
  return new Function(...Object.keys(scope), code + '\nreturn subject;')(...Object.values(scope));
}

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

const blank = model.blankTurn;
const noop = () => undefined;

test('a late successful steer in A cannot append its text to B', async () => {
  const http = deferred();
  let turns = [blank('user', 'B only')];
  let draft = 'A redirect';
  let composition = 'in-A';
  const visibleSession = { current: 'A' };
  const steerLive = await callback('steerLive', {
    sessionId: 'A', visibleSession, runIdRef: { current: 'run-A' }, controllerRef: { current: null },
    steerChat: () => http.promise, appendSteer: model.appendSteer, newClientId: chat.newClientId,
    pendingOutboxFor: chat.pendingOutboxFor, visitRef: { current: 0 },
    setTurns: (update) => { turns = update(turns); },
    clearSent: (sent) => { if (sent === composition) draft = ''; },
  });
  const inFlight = steerLive('A redirect', 'in-A');
  visibleSession.current = 'B';
  composition = 'in-B';
  http.resolve(true);
  await inFlight;
  assert.deepEqual({ texts: turns.map((turn) => turn.text), draft },
    { texts: ['B only'], draft: 'A redirect' });
});

test('a steer accepted after leaving and coming back to A does not add a copy', async () => {
  const http = deferred();
  const saved = { ...blank('user', 'A redirect'), dbId: 'saved-steer' };
  let turns = [blank('user', 'Question')];
  let draft = 'A redirect';
  let composition = 'in-A';
  const visibleSession = { current: 'A' };
  const first = new AbortController();
  const controllerRef = { current: first };
  const runIdRef = { current: 'run-A1' };
  const steerLive = await callback('steerLive', {
    sessionId: 'A', visibleSession, runIdRef, controllerRef,
    steerChat: () => http.promise, appendSteer: model.appendSteer, newClientId: chat.newClientId,
    pendingOutboxFor: chat.pendingOutboxFor, visitRef: { current: 0 },
    setTurns: (update) => { turns = update(turns); },
    clearSent: (sent) => { if (sent === composition) draft = ''; },
  });
  const inFlight = steerLive('A redirect', 'in-A');
  // A -> B -> A: the first subscription is gone and A reloaded its saved row.
  visibleSession.current = 'B';
  first.abort();
  visibleSession.current = 'A';
  controllerRef.current = new AbortController();
  runIdRef.current = 'run-A2';
  turns = [blank('user', 'Question'), saved];
  http.resolve(true);
  await inFlight;
  assert.deepEqual(turns.map((turn) => [turn.text, turn.dbId]),
    [['Question', undefined], ['A redirect', 'saved-steer']]);
});

test('a view abort before POST headers keeps the unacknowledged message', async () => {
  const originalFetch = globalThis.fetch;
  const storage = new Map();
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true, value: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
  });
  try {
    globalThis.fetch = (_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
    });
    const control = new AbortController();
    const events = chat.sendTurn({
      sessionId: 'A', message: 'Keep me', mode: 'chat', clientMessageId: 'm1',
      attachments: ['upload-1'], signal: control.signal,
    });
    const first = events.next();
    assert.equal(chat.pendingOutboxFor('A')?.id, 'm1');
    control.abort();
    await assert.rejects(first, { name: 'AbortError' });
    assert.deepEqual(chat.pendingOutboxFor('A'),
      { id: 'm1', text: 'Keep me', attachments: ['upload-1'], status: 'sending', request: { mode: 'chat' } });
  } finally {
    globalThis.fetch = originalFetch;
    delete globalThis.localStorage;
  }
});

test('syncIds matches admitted rows while rejected optimistic rows stay without IDs', async () => {
  const saved = [
    { ...blank('user', 'saved question'), dbId: 'saved-user', historyIndex: 0 },
    { ...blank('assistant', 'saved answer'), dbId: 'saved-assistant', historyIndex: 1 },
  ];
  let history = saved;
  let turns = [...saved];
  const runEpoch = { current: 1 };
  const setTurns = (update) => { turns = update(turns); };
  const syncIds = await callback('syncIds', {
    runEpoch, visibleSession: { current: 'A' },
    turnsFromHistory: async () => ({ turns: history }), setTurns,
  });
  let syncing;
  const run = await callback('run', {
    runEpoch, controllerRef: { current: null }, runIdRef: { current: null },
    executionForSend: async () => ({ defaults: {} }), resolveExecutionAutonomy: () => ({}),
    executionPicks: {}, knobs: { mode: 'chat' }, gen: {}, reasoningCaps: {},
    groupId: null, route: null, preset: null, teamEnabled: false, panel: { doc: null },
    thinkMode: undefined, effortPick: undefined,
    setTurns, setBusy: noop, pinnedRef: { current: false }, panelDispatch: noop,
    blankTurn: blank, closeApproval: model.closeApproval, sendTurn: chat.sendTurn, apply: model.apply,
    patchLast: (update) => { turns = [...turns.slice(0, -1), update(turns.at(-1))]; },
    syncIds: (sid) => { syncing = syncIds(sid); }, bumpExternalFollow: noop,
    refreshSessions: noop, refreshActivity: noop, refreshStaleWires: noop,
  });
  const ids = () => turns.map((turn) => [turn.dbId, turn.historyIndex]);
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response('Rejected', { status: 502 });
    await run('A', 'rejected question');
    await syncing;
    assert.deepEqual(ids(), [['saved-user', 0], ['saved-assistant', 1], [undefined, undefined], [undefined, undefined]]);

    history = [...saved,
      { ...blank('user', 'admitted question'), dbId: 'new-user', historyIndex: 2 },
      { ...blank('assistant', 'admitted answer'), dbId: 'new-assistant', historyIndex: 3 },
    ];
    globalThis.fetch = async () => new Response('data: [DONE]\n\n', { headers: { [chat.RUN_ID_HEADER]: 'run-A' } });
    await run('A', 'admitted question');
    await syncing;
    assert.deepEqual(ids(), [
      ['saved-user', 0], ['saved-assistant', 1], [undefined, undefined], [undefined, undefined],
      ['new-user', 2], ['new-assistant', 3],
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('a new human steer with the text of an earlier ordinary message gets its own bubble', () => {
  const old = blank('user', 'Continue');
  const past = model.apply(blank('assistant', 'Earlier answer'), { type: 'done' });
  const live = blank('assistant', 'Partial answer');
  const result = model.appendSteer([old, past, live], 'Continue', true);
  assert.equal(result.filter((turn) => turn.role === 'user' && turn.text === 'Continue').length, 2);
});

test('steering pairs each acceptance with one echo regardless of arrival order', () => {
  const { appendSteer } = model;
  const accepted = { runId: 'active', via: 'accepted' };
  const stream = { runId: 'active', via: 'stream' };
  const signal = new AbortController().signal;
  let turns = [blank('user', 'Continue'), blank('assistant', 'Partial')];
  turns = appendSteer(turns, 'Continue', false, undefined, { runId: null, signal, via: 'accepted' });
  turns = appendSteer(turns, 'Continue', true, undefined, { ...stream, signal });
  turns = appendSteer(turns, 'Continue', true, undefined, stream);
  turns = appendSteer(turns, 'Continue', false, undefined, accepted);
  turns = appendSteer(turns, 'Continue', false, undefined, { runId: 'different', via: 'accepted' });
  assert.equal(turns.filter((turn) => turn.role === 'user' && turn.text === 'Continue').length, 4);
  assert.equal(turns.filter((turn) => turn.steerDelivery).length, 1);
});

for (const cut of ['reader reset', 'incomplete EOF']) {
  test(`rejoin keeps a partial reply after ${cut} and resumes from its cursor`, async () => {
    const initial = [blank('user', 'Question')];
    let turns = initial;
    let busy = false;
    const runEpoch = { current: 1 };
    const interruptedRejoinRef = { current: null };
    const finalHistory = deferred();
    let historyReads = 0;
    const rejoin = await callback('rejoin', {
      runEpoch, visitRef: { current: 0 }, controllerRef: { current: null }, runIdRef: { current: null },
      visibleSession: { current: 'A' }, activitySampleRef: { current: {} }, interruptedRejoinRef,
      setBusy: (value) => { busy = value; }, pinnedRef: { current: false }, panelDispatch: noop,
      setNotice: noop, t: (text) => text, blankTurn: blank, resumeTurn: chat.resumeTurn,
      setTurns: (update) => { turns = typeof update === 'function' ? update(turns) : update; },
      patchLast: (update) => { turns = [...turns.slice(0, -1), update(turns.at(-1))]; },
      apply: model.apply, bumpExternalFollow: noop, refreshSessions: noop, refreshActivity: noop,
      externalFollowGateRef: { current: follow.createExternalFollowGate() },
      turnsFromHistory: () => { historyReads++; return finalHistory.promise; },
      mayApplyExternalFollow: follow.mayApplyExternalFollow, uiEventRef: { current: noop },
      settleLandedOutbox: chat.settleLandedOutbox, pendingOutboxFor: chat.pendingOutboxFor,
    });
    const mark = { live: true, runId: 'run-A', messageCount: 1, lastMessageAt: '' };
    const urls = [];
    const headers = { [chat.RUN_ID_HEADER]: mark.runId };
    const originalFetch = globalThis.fetch;
    try {
      globalThis.fetch = async (url) => {
        urls.push(url);
        if (urls.length === 2) throw new TypeError('network unavailable before resume headers');
        if (urls.length === 3) {
          return new Response('data: {"delta":" completed","sequence":2}\n\ndata: [DONE]\n\n', { headers });
        }
        let sent = false;
        return new Response(new ReadableStream({
          pull(controller) {
            if (!sent) {
              sent = true;
              controller.enqueue(new TextEncoder().encode('data: {"delta":"Partial reply","sequence":1}\n\n'));
            } else if (cut === 'reader reset') {
              controller.error(new TypeError('connection reset'));
            } else {
              controller.close();
            }
          },
        }), { headers });
      };
      await rejoin('A');
      assert.equal(turns.at(-1).text, 'Partial reply');
      assert.equal(busy, true);
      assert.equal(historyReads, 0);
      assert.equal(interruptedRejoinRef.current.cursor, 1);

      const plan = (next, hasController = false) => follow.planExternalFollowTransition({
        prev: mark, next, hasController, interruptedRun: interruptedRejoinRef.current.runId,
      });
      assert.equal(plan(mark).action, 'reconnect');
      assert.equal(plan(mark, true).kind, 'defer');
      assert.equal(plan({ ...mark, live: false }).action, 'refresh');
      assert.equal(plan({ ...mark, runId: 'new-run' }).action, 'join');

      const reconnect = async () => {
        const continuation = interruptedRejoinRef.current;
        interruptedRejoinRef.current = null;
        await rejoin('A', { adoptOnly: true, runId: continuation.runId, continuation });
      };
      await reconnect();
      assert.equal(turns.at(-1).text, 'Partial reply');
      assert.equal(historyReads, 0);
      assert.equal(plan(mark).action, 'reconnect');

      await reconnect();
      assert.deepEqual(urls, [
        '/api/chat/resume/A', '/api/chat/resume/A?cursor=1&run_id=run-A', '/api/chat/resume/A?cursor=1&run_id=run-A',
      ]);
      assert.deepEqual(turns.map((turn) => turn.text), ['Question', 'Partial reply completed']);
      assert.equal(busy, false);
      assert.equal(historyReads, 1);
      const saved = [...initial, { ...blank('assistant', 'Partial reply completed'), dbId: 'saved' }];
      finalHistory.resolve({ turns: saved });
      await finalHistory.promise;
      assert.deepEqual(turns, saved);
    } finally {
      globalThis.fetch = originalFetch;
    }
  });
}
