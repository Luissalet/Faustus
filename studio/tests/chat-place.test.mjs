// Where a conversation is left: what a stay tells, when it says nothing, and what of the answer is worth a line.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../..', import.meta.url));
const require = createRequire(import.meta.url);
const deps = process.env.STUDIO_NODE_MODULES ?? path.join(root, 'node_modules');
const { build } = require(path.join(deps, 'esbuild'));

globalThis.window ??= { localStorage: { getItem: () => 'es' } };
const built = await build({ absWorkingDir: root, entryPoints: ['studio/src/screens/studio/chatPlace.ts'], nodePaths: [deps], bundle: true, write: false, platform: 'node', format: 'cjs' });
const place = { exports: {} };
new Function('module', 'exports', 'require', built.outputFiles[0].text)(place, place.exports, require);
const { Stay, askedIn, parsePlace } = place.exports;

const turn = (role, text, more = {}) => ({ role, text, ...more });

test('a glance says nothing; being at it does, once', () => {
  let now = 1_000_000;
  const stay = new Stay(1, () => now);
  const turns = [turn('user', 'Hola'), turn('assistant', 'Hola')];
  assert.equal(stay.tell('Marea', turns, ''), null);
  now += 20_000; stay.touch(); now += 600_000; stay.touch();
  const told = stay.tell('Marea', turns, '');
  assert.equal(told.spent_s, 80, 'a long silence counts a minute at most');
  assert.equal(told.did, undefined, 'nothing was asked in this visit');
  assert.deepEqual([told.start, told.end], [1000, 1620]);
  assert.equal(stay.tell('Marea', turns, ''), null, 'the same is not told twice');
});

test('what was asked last, what was not sent and what waits for an answer', () => {
  const stay = new Stay(1, () => 0);
  const turns = [turn('user', 'Hola'), turn('assistant', 'Hola'), turn('user', '  Resúmeme\nel capítulo  '), turn('assistant', '', { ask: { approvalId: 'x' } })];
  const told = stay.tell('Marea', turns, 'Y luego\nmándalo');
  assert.equal(told.did.text.es, 'Le pediste: «Resúmeme el capítulo»');
  assert.equal(told.did.text.en, 'You asked: “Resúmeme el capítulo”');
  assert.equal(told.left.length, 2);
  assert.match(told.left[0], /Y luego mándalo/);
  assert.equal(askedIn(turns), 2);
  const long = new Stay(0, () => 0).tell('', [turn('user', 'palabra '.repeat(60))], '');
  assert.ok(long.did.text.es.length < 175 && long.did.text.es.endsWith('…»'));
});

test('the answer of the Hub, reduced to what the line says', () => {
  assert.equal(parsePlace(null), null);
  assert.equal(parsePlace({ ok: false }), null);
  assert.equal(parsePlace({ ok: true, days: 4, last: null }), null);
  const found = parsePlace({
    ok: true, days: 5.2, last: { text: { es: 'Le pediste: «Resúmelo»', en: 'You asked: “Resúmelo”' } },
    left: [{ text: 'Un mensaje sin enviar: «Y»' }, { text: '' }], since: [{ by: 'Faustus', text: { es: '2 cambios', en: '2 changes' } }],
    beside: [{ uri: 'hoard://writer/writing/7', title: 'Marea baja', app: 'writer', app_name: 'Writer' }, { uri: 'javascript:alert(1)', title: 'no' }, { uri: 'hoard://x/y/1', title: '' }],
  });
  assert.equal(found.beside.length, 1);
  assert.equal(found.left.length, 1);
  assert.equal(found.since[0].by, 'Faustus');
  assert.ok(found.last.text.includes('Resúmelo') && found.last.idle === false);
  assert.equal(parsePlace({ ok: true, days: 4, last: { text: { es: 'La abriste', en: 'You opened it' }, idle: true } }), null, 'only looked at, with nothing beside: there is nothing to say');
});
