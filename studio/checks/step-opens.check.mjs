// What a step of the talk opens: the whole path of the file, however its call arrived.
import assert from 'node:assert/strict';
import { build } from 'esbuild';
const out = await build({ entryPoints: ['studio/src/screens/studio/steps.ts'], bundle: true, platform: 'node', format: 'esm', write: false, define: { 'import.meta.env': '{}' } });
const { describeStep } = await import('data:text/javascript;base64,' + Buffer.from(out.outputFiles[0].text).toString('base64'));
const opens = (step) => describeStep({ state: 'succeeded', output: '', ...step }).opens?.ref;

assert.equal(opens({ tool: 'read_file', command: 'sensor/bateria.py' }), 'sensor/bateria.py');
assert.equal(opens({ tool: 'read_file', command: '{"path": "sensor/bateria.py"}' }), 'sensor/bateria.py');
assert.equal(opens({ tool: 'write_file', command: '{"path": "sensor/bateria.py", "content": "cut in the mid' }), 'sensor/bateria.py');
assert.equal(opens({ tool: 'write_file', command: '{"path": "src\\\\main.py", "content": "cut' }), 'src\\main.py');
assert.equal(opens({ tool: 'write_file', command: 'notes.md\nthe first line' }), 'notes.md');
assert.equal(opens({ tool: 'edit_file', command: '{"path": "sensor/bateria.py"}', diff: { file: 'sensor/bateria.py', text: '+x', added: 1, removed: 0, newFile: false } }), 'sensor/bateria.py');
assert.equal(opens({ tool: 'apply_patch', command: '*** Begin Patch\n*** Update File: src/a.py\n@@', diff: { file: 'patch', text: '+x', added: 1, removed: 0, newFile: false } }), 'src/a.py');
assert.equal(opens({ tool: 'apply_patch', command: '{"patch_text": "*** Begin Patch\\n*** Add File: src/b.py\\n+x"}' }), 'src/b.py');
assert.equal(opens({ tool: 'apply_patch', command: '*** Begin Patch' }), undefined);
assert.equal(opens({ tool: 'replace_across_files', command: '{"find": "a"}', diff: { file: 'src/a.py', text: '+x', added: 1, removed: 0, newFile: false } }), 'src/a.py');
assert.equal(opens({ tool: 'bash', command: 'ls' }), undefined);
assert.match(describeStep({ tool: 'write_file', state: 'succeeded', output: '', command: '{"path": "sensor/bateria.py", "content": "cut' }).object, /bateria\.py$/);
console.log('ALL OK: a step opens the file it names');
