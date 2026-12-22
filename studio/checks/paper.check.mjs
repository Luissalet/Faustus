// The page beside the chat: where a proposed change is drawn (lib/paper.ts),
// what a turn changed in a file (lib/fileChanges.ts) and the rows of a CSV.
import assert from 'node:assert/strict';
import { build } from 'esbuild';

const bundle = await build({
  stdin: { contents: "export * from './studio/src/lib/paper'; export * from './studio/src/lib/fileChanges';", resolveDir: process.cwd(), loader: 'ts' },
  bundle: true, format: 'esm', platform: 'node', write: false, logLevel: 'silent',
});
const m = await import('data:text/javascript;base64,' + Buffer.from(bundle.outputFiles[0].text).toString('base64'));

const text = '# 7. La lámpara\n\nInés subió. La luz era **vieja** y hacía ruido. Arriba olía a sal.\n\n—¿Qué has visto? —preguntó ella nerviosamente.\n\n- uno\n- dos\n\n| a | b |\n|---|---|\n| 1 | 2 |\n';
const at = (find, after, id = find) => ({ id, start: text.indexOf(find), end: text.indexOf(find) + find.length, after });
const flat = (block, ...kinds) => block.marks.filter((x) => kinds.includes(x.kind)).map((x) => x.text).join('');

const blocks = m.paperBlocks(text);
assert.deepEqual(blocks.map((b) => b.kind), ['heading', 'text', 'text', 'item', 'item', 'table']);
assert.equal(flat(blocks[1], 'text'), 'Inés subió. La luz era vieja y hacía ruido. Arriba olía a sal.', 'the marks of bold are read, not shown');
assert.equal(blocks[1].marks.find((x) => x.text === 'vieja').style.bold, true);

const c1 = at('La luz era **vieja** y hacía ruido', 'La óptica giraba sobre mercurio');
const c2 = at(' ella nerviosamente', '');
const marked = m.paperBlocks(text, [c1, c2]);
assert.equal(flat(marked[1], 'del'), 'La luz era vieja y hacía ruido');
assert.equal(flat(marked[1], 'ins'), 'La óptica giraba sobre mercurio');
assert.equal(flat(marked[1], 'text', 'ins'), 'Inés subió. La óptica giraba sobre mercurio. Arriba olía a sal.', 'kept, the paragraph reads right');
assert.equal(flat(marked[1], 'text', 'del'), flat(blocks[1], 'text'), 'discarded, it reads as it was');
assert.deepEqual(marked[2].ids, [' ella nerviosamente']);
assert.equal(flat(marked[2], 'ins'), '', 'a deletion brings nothing');

// A change over two paragraphs: struck in both, and what comes, once, in the last one.
const span = { id: 'x', start: text.indexOf('Arriba'), end: text.indexOf('—preguntó'), after: 'Arriba, viento.' };
const over = m.paperBlocks(text, [span]);
assert.equal(flat(over[1], 'del'), 'Arriba olía a sal.');
assert.equal(flat(over[2], 'del'), '—¿Qué has visto? ');
assert.equal(over.flatMap((b) => b.marks).filter((x) => x.kind === 'ins').length, 1);

// An insertion at the end of a paragraph, and one in an empty document.
const tail = text.indexOf('\n\n—¿');
assert.equal(flat(m.paperBlocks(text, [{ id: 'i', start: tail, end: tail, after: ' Y nada más.' }])[1], 'ins'), ' Y nada más.');
assert.equal(flat(m.paperBlocks('', [{ id: 'i', start: 0, end: 0, after: 'Hola' }])[0], 'ins'), 'Hola');

// A paragraph rewritten to touch one word shows that word.
const before = 'El farero pasó el trapo por la lente, despacio, como quien afeita a un muerto, y luego bajó a cenar con los demás.';
const small = m.refineChange(before, { id: 'r', start: 0, end: before.length, after: before.replace('despacio', 'sin prisa') });
assert.deepEqual(small.map((c) => [before.slice(c.start, c.end), c.after]), [['despacio', 'sin prisa']]);
const apply = (source, parts) => [...parts].sort((a, b) => b.start - a.start).reduce((s, c) => s.slice(0, c.start) + c.after + s.slice(c.end), source);
const twice = before.replace('farero', 'viejo').replace('los demás', 'su hermana');
const two = m.refineChange(before, { id: 'r', start: 0, end: before.length, after: twice });
assert.equal(apply(before, two), twice, 'the pieces add up to the whole change');
assert.ok(two.length === 2 && two.every((c) => c.id === 'r'));
const other = 'Nada de aquello importaba ya: la barca se había ido con la marea y el muelle estaba vacío, y así siguió hasta la mañana.';
assert.equal(m.refineChange(before, { id: 'r', start: 0, end: before.length, after: other }).length, 1, 'two different sentences stay whole');

// Two changes on the same words: one is drawn, the other is told apart.
const both = m.layable([at('La luz era', 'x', 'a'), at('luz era **vieja**', 'y', 'b')]);
assert.deepEqual([both.laid.map((c) => c.id), both.loose], [['a'], ['b']]);

// What a turn did to a file, and each piece going back on its own.
const old = 'uno\ndos\ntres\ncuatro\ncinco\nseis\nsiete\n';
const now = 'uno\nDOS\ntres\ncuatro\ncinco\nseis\nSIETE\nocho\n';
const changes = m.fileChanges(old, now);
assert.deepEqual(changes.map((c) => [c.was, c.now]), [['dos\n', 'DOS\n'], ['siete\n', 'SIETE\nocho\n']]);
for (const c of changes) {
  assert.equal(old.slice(c.start, c.end), c.was);
  assert.equal(now.slice(c.at, c.at + c.now.length), c.now);
}
const back = now.slice(0, changes[1].at) + changes[1].was + now.slice(changes[1].at + changes[1].now.length);
assert.equal(back, 'uno\nDOS\ntres\ncuatro\ncinco\nseis\nsiete\n');
assert.deepEqual(m.fileChanges(old, back).map((c) => c.id), [changes[0].id], 'the one left is still the same one');
assert.deepEqual(m.fileChanges('', 'nuevo\n').map((c) => [c.was, c.now]), [['', 'nuevo\n']]);
assert.deepEqual(m.fileChanges('sin salto', 'sin salto\ny más').map((c) => [c.was, c.now]), [['sin salto', 'sin salto\ny más']]);
assert.deepEqual(m.fileChanges(old, old), []);

assert.deepEqual(m.parseRows('almacén;pedidos\n"Dos; Hermanas";918\nTarragona;"6""11"\n').rows, [['almacén', 'pedidos'], ['Dos; Hermanas', '918'], ['Tarragona', '6"11']]);
assert.equal(m.parseRows('a,b\n1,2\n3,4\n5,6\n', 2).more, 2);
console.log('paper: ok');
