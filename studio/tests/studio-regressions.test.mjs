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

const [chat, model] = await Promise.all([
  bundle('studio/src/adapters/chat.ts'),
  bundle('studio/src/screens/studio/model.ts'),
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

test('a late successful steer in A cannot append its text to B', async () => {
  const http = deferred();
  let turns = [blank('user', 'B only')];
  let draft = 'A redirect';
  const visibleSession = { current: 'A' };
  const steerLive = await callback('steerLive', {
    sessionId: 'A', visibleSession, runIdRef: { current: 'run-A' },
    steerChat: () => http.promise, appendSteer: model.appendSteer,
    setTurns: (update) => { turns = update(turns); },
    setDraft: (update) => { draft = update(draft); },
  });
  const inFlight = steerLive('A redirect');
  visibleSession.current = 'B';
  http.resolve(true);
  await inFlight;
  assert.deepEqual({ texts: turns.map((turn) => turn.text), draft },
    { texts: ['B only'], draft: 'A redirect' });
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
      { id: 'm1', text: 'Keep me', attachments: ['upload-1'], status: 'sending' });
  } finally {
    globalThis.fetch = originalFetch;
    delete globalThis.localStorage;
  }
});
