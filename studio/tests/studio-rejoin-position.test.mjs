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




test('rejoining A after a saved steer does not replay the saved pre-steer assistant after it', async (t) => {
  const started = deferred();
  let end;
  const encoder = new TextEncoder();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(encoder.encode(
        event({ delta: 'Before instruction', sequence: 1 }) +
        event({ type: 'steer', source: 'user', text: 'Same words', interrupt: true,
          client_steer_id: 'saved-steer', sequence: 2 }) +
        event({ delta: 'After instruction', sequence: 3 }),
      ));
      end = () => { controller.enqueue(encoder.encode(done)); controller.close(); };
    },
  });
  const saved = [
    { ...row('user', 'Same words', 'prompt', 0), clientId: 'original-send' },
    row('assistant', 'Before instruction', 'partial', 1),
    { ...row('user', 'Same words', 'steer', 2), steer: true, clientId: 'saved-steer' },
  ];
  mockBrowser(t, async (url) => {
    assert.match(url, /^\/api\/chat\/resume\//);
    return sse(stream);
  });
  const { g, state } = await screen({ saved });
  g.panelDispatch = (action) => {
    if (action.event?.type === 'delta' && action.event.text === 'After instruction') started.resolve();
  };
  const joined = (await callback(g, 'rejoin'))('A');
  try {
    await Promise.race([
      started.promise,
      new Promise((resolve) => setTimeout(resolve, 5000)),
    ]);
    const visible = state.turns.filter((turn) => turn.text).map((turn) => [turn.role, turn.text]);
    assert.deepEqual(visible, [
      ['user', 'Same words'],
      ['assistant', 'Before instruction'],
      ['user', 'Same words'],
      ['assistant', 'After instruction'],
    ]);
  } finally {
    end();
    await joined;
  }
});
