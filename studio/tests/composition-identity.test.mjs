/**
 * Equal words are not the same message. Each case here writes a second draft
 * with the words of the first while the first is being confirmed, and checks
 * that the confirmation only touches the one that was sent.
 */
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
    absWorkingDir: root, entryPoints: [entry], nodePaths: [deps],
    bundle: true, write: false, platform: 'node', format: 'cjs', logLevel: 'silent',
  });
  const result = { exports: {} };
  new Function('module', 'exports', 'require', built.outputFiles[0].text)(
    result, result.exports, createRequire(path.join(deps, 'x.js')));
  return result.exports;
}

const parse = (file) => ts.createSourceFile(file, readFileSync(path.join(root, file), 'utf8'),
  ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);

/** The source text of a hook callback or a plain function, by name or by a statement in it. */
function pick(source, name, statement) {
  let found;
  (function visit(node) {
    if (name && ts.isVariableDeclaration(node) && node.name.getText(source) === name && node.initializer) {
      found = ts.isArrowFunction(node.initializer) ? node.initializer : node.initializer.arguments?.[0];
    }
    if (!name && ts.isCallExpression(node) && node.expression.getText(source) === 'useEffect' &&
        node.arguments[0]?.getText(source).includes(statement)) found = node.arguments[0];
    if (!found) ts.forEachChild(node, visit);
  }(source));
  assert.ok(found, name ?? statement);
  return found.getText(source);
}

async function callback(source, scope, name, statement) {
  const { code } = await transform('const subject = ' + pick(source, name, statement), { loader: 'tsx' });
  return new Function(...Object.keys(scope), code + '\nreturn subject;')(...Object.values(scope));
}

const [{ Composition, nextText, newCompositionId }, coordination, model, panel, history, chat] = await Promise.all([
  bundle('studio/src/lib/composition.ts'),
  bundle('studio/src/components/coordinationNavigation.ts'),
  bundle('studio/src/screens/studio/model.ts'),
  bundle('studio/src/screens/studio/panel.ts'),
  bundle('studio/src/screens/studio/promptHistory.ts'),
  bundle('studio/src/adapters/chat.ts'),
]);
const studio = parse('studio/src/screens/Studio.tsx');
const noop = () => undefined;
const ref = (current = null) => ({ current });
const words = 'Repeat the instruction';

function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

/** The box as Studio holds it: one composition, edited by typing. */
function box(text) {
  const composition = new Composition(text);
  const setDraft = (update) => composition.edit(nextText(update, composition.text));
  const clearSent = (sent) => { if (sent !== undefined && composition.id === sent) setDraft(''); };
  return { composition, setDraft, clearSent };
}
const retype = (b, text) => { b.setDraft('A separate composition'); b.setDraft(text); };

test('an edit that comes back to the same words is another composition; a rewrite of the same text is not', () => {
  const b = new Composition(words);
  const first = b.id;
  b.edit(words);
  assert.equal(b.id, first);
  b.edit('');
  b.edit(words);
  assert.notEqual(b.id, first);
});

for (const [name, after] of [['clears the box it came from', false], ['keeps an identical new draft', true]]) {
  test('steer: the confirmation ' + name, async () => {
    const http = deferred();
    const b = box(words);
    const steerLive = await callback(studio, {
      sessionId: 'A', visibleSession: ref('A'), visitRef: ref(1), runIdRef: ref('run-A'),
      controllerRef: ref(new AbortController()), pendingOutboxFor: () => undefined, newClientId: chat.newClientId,
      steerChat: () => http.promise, setTurns: noop, appendSteer: model.appendSteer, clearSent: b.clearSent,
    }, 'steerLive');
    const sending = steerLive(words, b.composition.id);
    if (after) retype(b, words);
    http.resolve(true);
    assert.equal(await sending, true);
    assert.equal(b.composition.text, after ? words : '');
  });
}

test('steer: the box empties even when the send it followed was acknowledged meanwhile', async () => {
  const http = deferred();
  const b = box(words);
  let pending = { id: 'first-send' };
  const steerLive = await callback(studio, {
    sessionId: 'A', visibleSession: ref('A'), visitRef: ref(1), runIdRef: ref(null),
    controllerRef: ref(new AbortController()), pendingOutboxFor: () => pending, newClientId: chat.newClientId,
    steerChat: () => http.promise, setTurns: noop, appendSteer: model.appendSteer, clearSent: b.clearSent,
  }, 'steerLive');
  const sending = steerLive(words, b.composition.id);
  pending = null;
  http.resolve(true);
  assert.equal(await sending, true);
  assert.equal(b.composition.text, '');
});

test('steer: a note typed in the Stop menu never clears the box', async () => {
  const b = box(words);
  const steerLive = await callback(studio, {
    sessionId: 'A', visibleSession: ref('A'), visitRef: ref(1), runIdRef: ref('run-A'),
    controllerRef: ref(new AbortController()), pendingOutboxFor: () => undefined, newClientId: chat.newClientId,
    steerChat: async () => true, setTurns: noop, appendSteer: model.appendSteer, clearSent: b.clearSent,
  }, 'steerLive');
  await steerLive(words);
  assert.equal(b.composition.text, words);
});

for (const flow of ['shell', 'group', 'ordinary']) {
  for (const edited of [false, true]) {
    test(`${flow}: the confirmation ${edited ? 'keeps an identical new draft' : 'clears what was sent'}`, async () => {
      const text = flow === 'shell' ? '!! fixture-only' : words;
      const b = box(text);
      const reached = deferred();
      const response = deferred();
      const block = async () => { reached.resolve(); return response.promise; };
      let posts = 0;
      const send = await callback(studio, {
        ...b, attachments: [], busy: false, project: null, pendingModeId: null, pendingChatMode: null,
        effectiveAutonomy: undefined, knobs: {}, workspace: '', sessionId: 'A', visibleSession: ref('A'),
        groupMode: flow === 'group', groupId: flow === 'group' ? 'A' : null, sendingMessage: ref(false),
        literalShellInFlight: ref(false), setPreparingMessage: noop, setAttachments: noop, setNotice: noop,
        parseCommand: () => null, withImageReferences: (m) => m, ensureSession: async () => 'A',
        threadAgent: { usesRunner: false }, shellCommand: block, showShellResult: noop, sendToGroup: block,
        executionForSend: block, run: () => { posts += 1; }, say: noop, t: (m) => m, writeDraftFor: noop,
      }, 'send');
      const sending = send(text, b.composition.id);
      await Promise.race([reached.promise, sending.then(() => assert.fail('send never reached the server'))]);
      if (edited) retype(b, text);
      response.resolve({ defaults: {}, session_id: 'A' });
      await sending;
      if (flow === 'ordinary') assert.equal(posts, 1);
      assert.equal(b.composition.text, edited ? text : '');
    });
  }
}

async function draftEffect({ draft = words, fresh = null, remote }) {
  const composition = new Composition(draft);
  const shown = [];
  const response = deferred();
  const effect = await callback(studio, {
    sessionId: 'A', knobs: {}, draftSession: ref(), composition, freshRef: ref(fresh),
    readDraftFor: () => (fresh ? '' : draft), readDraftIdFor: () => undefined, writeDraftFor: noop,
    consumeExcursoDraftSeed: () => null, readDraftUpdatedAtFor: () => 10, readAttachmentsFor: () => [],
    setDraft: (value) => { composition.edit(value); shown.push(value); },
    setDraftText: (value) => shown.push(value), setDraftSync: noop, setAttachments: noop,
    loadSessionDraft: () => response.promise,
  }, undefined, 'void loadSessionDraft(mySession)');
  const cleanup = effect();
  return { composition, shown, async settle() { response.resolve(remote); await new Promise((r) => setImmediate(r)); cleanup?.(); } };
}

test('a late server draft does not overwrite a local draft retyped with the same words', async () => {
  const remote = { text: 'Older edit from another device', attachmentIds: [], updatedAt: 1 };
  const untouched = await draftEffect({ remote });
  await untouched.settle();
  assert.equal(untouched.composition.text, remote.text);
  const edited = await draftEffect({ remote });
  edited.composition.edit('A separate composition');
  edited.composition.edit(words);
  await edited.settle();
  assert.equal(edited.composition.text, words);
});

test('creating the conversation keeps what was typed meanwhile in the box', async () => {
  const view = await draftEffect({ draft: words, fresh: 'A' });
  assert.deepEqual([view.composition.text, view.shown.at(-1)], [words, words]);
  await view.settle();
});

test('rooms: the retry of an untouched message is the same send; the same words again are not', () => {
  const first = coordination.coordinationAttempt('room', words, 'ana', 'composition-1');
  assert.equal(coordination.coordinationAttempt('room', words, 'ana', 'composition-1').id, first.id);
  assert.notEqual(coordination.coordinationAttempt('room', words, 'bea', 'composition-1').id, first.id);
  assert.notEqual(coordination.coordinationAttempt('room', words, 'ana', 'composition-2').id, first.id);
});

for (const screen of ['Council', 'group/RoomChat']) {
  test(screen + ': the confirmation keeps an identical new draft', async () => {
    const source = parse('studio/src/screens/' + screen + '.tsx');
    for (const edited of [false, true]) {
      const b = box(words);
      const reached = deferred();
      const response = deferred();
      const block = async () => { reached.resolve(); return response.promise; };
      const send = await callback(source, {
        ...b, draft: words, roomId: 'room-A', spaceId: 'space-A', busy: false, currentRoom: ref('space-A:room-A'),
        api: { postMessage: block }, setBusy: noop, setTurn: noop, setClose: noop, setCloseStatus: noop,
        setStopReason: noop, refresh: noop, state: { space_id: 'space-A', parentId: 'group-A' }, sending: false,
        recipient: 'ana', setSending: noop, pinned: ref(false), sendGroup: block, say: noop, t: (m) => m, ...coordination,
      }, 'send');
      const sending = send();
      await Promise.race([reached.promise, sending.then(() => assert.fail('send never reached the server'))]);
      if (edited) retype(b, words);
      response.resolve({ turnId: 'turn-A', turn_id: 'turn-A', status: 'complete' });
      await sending;
      assert.equal(b.composition.text, edited ? words : '');
    }
  });
}

test('prompt history: arrows browse only while the recalled entry is untouched', () => {
  const b = new Composition('');
  assert.equal(history.browsing('', null, b.id), true);
  b.edit(words);
  const recalled = b.id;
  assert.equal(history.browsing(words, recalled, b.id), true);
  b.edit('something else');
  b.edit(words);
  assert.equal(history.browsing(words, recalled, b.id), false);
});

test('files: saving one draft leaves a different draft with the same contents', () => {
  const key = panel.fileKey({ workspace: 'fixture', path: 'example.md' });
  const sent = { text: words, base: 'Original', revision: 'rev-1', draftId: newCompositionId() };
  const other = { ...sent, draftId: newCompositionId() };
  const saved = { type: 'draft-saved', key, submitted: sent, base: words, revision: 'rev-2' };
  const withDraft = (draft) => panel.panelReducer(panel.initialPanel, { type: 'draft', key, draft });
  assert.equal(panel.panelReducer(withDraft(sent), saved).drafts[key], undefined);
  assert.deepEqual(panel.panelReducer(withDraft(other), saved).drafts[key], { ...other, base: words, revision: 'rev-2' });
  // "Keep mine" saves over a newer revision: the draft it resolved is done too.
  assert.equal(panel.panelReducer(withDraft(sent),
    { ...saved, submitted: { ...sent, revision: 'rev-theirs' } }).drafts[key], undefined);
});

test('workers: two identical instructions stay two, live and in the summary', () => {
  const steer = (id) => ({ event: 'steer', text: words, source: 'user', steering_receipt_id: id });
  let worker = model.newWorker('worker-A', 'Task', 10);
  for (const id of ['r1', 'r2', 'r1']) worker = model.applyWorker(worker, steer(id), 12);
  assert.deepEqual(worker.steers.map((s) => s.receiptId), ['r1', 'r2']);
  worker = model.applyWorker(worker, { event: 'done', stop_reason: 'complete', steered: ['r1', 'r2', 'r3'].map(steer) }, 13);
  assert.deepEqual(worker.steers.map((s) => s.receiptId), ['r1', 'r2', 'r3']);
  const old = model.applyWorker(model.newWorker('worker-B', 'Task', 10), { event: 'done', steered: [words, words] }, 12);
  assert.equal(old.steers.length, 2);
});

test('restore: only a permission gate hides its own question from the message', () => {
  const turn = { ...model.blankTurn('assistant', words), streaming: false };
  const restored = (ask) => model.restoreFromMetadata(turn, { tool_events: [{
    tool: 'ask_user', round: 1, ask_user: { question: words, options: ['Continue'], resolved: 'approve', ...ask },
  }] }).text;
  assert.equal(restored({ kind: 'tool_approval', approval_id: 'gate-1' }), '');
  assert.equal(restored({ question_id: 'question-1' }), words);
});
