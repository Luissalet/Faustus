// A summary of earlier messages unfolds into the messages themselves
// (studio/src/screens/studio/model.ts, `shownTurns`).
import assert from 'node:assert/strict';
import { build } from 'esbuild';

const bundle = await build({ entryPoints: ['studio/src/screens/studio/model.ts'], bundle: true, platform: 'node', format: 'esm', write: false, jsx: 'automatic' });
const { shownTurns, summariesOver } = await import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));

const say = (id, foldedInto) => ({ id, role: 'user', text: id, foldedInto });
const sum = (id, count, foldedInto) => ({ id, role: 'system', text: id, folded: { id, count }, foldedInto });
const ids = (turns, ...open) => shownTurns(turns, new Set(open)).map((turn) => turn.id).join(' ');

const plain = [say('a'), say('b')];
assert.equal(shownTurns(plain, new Set()), plain, 'a chat without summaries is the same list');

const once = [say('a', 'S'), say('b', 'S'), sum('S', 2), say('c')];
assert.equal(ids(once), 'S c');
assert.equal(ids(once, 'S'), 'S a b c');

// By hand, a second summary covers the first one too.
const twice = [say('a', 'S'), say('b', 'S'), sum('S', 2, 'T'), say('c', 'T'), sum('T', 2), say('d')];
assert.equal(ids(twice), 'T d');
assert.equal(ids(twice, 'T'), 'T S c d');
assert.equal(ids(twice, 'T', 'S'), 'T S a b c d');
assert.equal(ids(twice, 'S'), 'T d', 'inside a closed summary nothing shows');
assert.deepEqual(summariesOver(twice, twice[0]), ['S', 'T']);
assert.deepEqual(summariesOver(twice, twice[5]), []);

// Cut above the summary: its messages are ordinary again.
assert.equal(ids(once.slice(0, 2)), 'a b');
assert.deepEqual(summariesOver(once.slice(0, 2), once[0]), []);

console.log('Chat summaries: closed, open, nested and cut away checks passed');
