/** What the server says with a name or a number inside, in the language of the interface. node studio/checks/server-said.check.mjs */
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const { build } = await import(pathToFileURL(join(root, 'node_modules/esbuild/lib/main.js')).href);
const dir = mkdtempSync(join(tmpdir(), 'fs-server-said-'));
try {
  const out = join(dir, 'check.mjs');
  await build({ stdin: { contents: "export { serverSaid } from './studio/src/lib/server-said'; export { decode } from './studio/src/adapters/chat'; export { ApiError } from './studio/src/adapters/api'; export { setLang } from './studio/src/i18n';", resolveDir: root }, bundle: true, format: 'esm', platform: 'node', outfile: out, logLevel: 'silent' });
  const { serverSaid, decode, ApiError, setLang } = await import(pathToFileURL(out).href);
  const pairs = [
    ['Modelo descargado, vuelve a las 7:00. El turno sigue cuando esté.', 'Model unloaded, back at 7:00. The turn goes on when it is back.'],
    ['El modelo se está cargando, 40 s', 'The model is loading, 40 s'],
    ['Este tipo de archivo no se puede adjuntar: application/x-msdos-program', 'File type not allowed: application/x-msdos-program'],
    ['Tercero, 40 s', 'Third, 40 s'],
    ['falló: no hay ningún encargo', 'it failed: no hay ningún encargo'],
    ['se interrumpió tres veces', 'it was interrupted three times'],
    ['Sparks no está disponible temporalmente; el mismo turno continuará cuando responda.', 'Sparks is not available for a moment; this same turn goes on when it answers.'],
    ['No hay ningún encargo «presupuesto (2)».', 'There is no errand called «presupuesto (2)».'],
    ['“Uno” no existe', '“Uno” no existe'],                       // unknown words stay as they came
    ['Tarea de Ana: 3 cosas', 'Tarea de Ana: 3 cosas'],
  ];
  setLang('en', { persist: false });
  for (const [es, en] of pairs) assert.equal(serverSaid(es), en);
  assert.equal(serverSaid('Use valid text. / Usa texto válido.'), 'Use valid text.');
  assert.equal(decode({ type: 'harness_check', status: 'model_notice', detail: 'Segundo, 5 min' }, null).check.detail, 'Second, 5 min');
  assert.equal(new ApiError('Ya hay una ronda en marcha: martes.', 409).message, 'A round is already running: martes.');
  assert.equal(serverSaid("Session 'abc' not found"), "Session 'abc' not found");
  setLang('es', { persist: false });
  for (const [es] of pairs) assert.equal(serverSaid(es), es);
  assert.equal(serverSaid('Use valid text. / Usa texto válido.'), 'Usa texto válido.');
  assert.equal(serverSaid("Session 'abc' not found"), 'Esa conversación ya no existe');
  assert.equal(new ApiError('Password must be at least 8 characters', 400).message, 'La contraseña tiene que tener al menos 8 caracteres');
  assert.equal(serverSaid('Upload failed: Admin only'), 'No se ha podido subir: Esto es solo para la cuenta que administra');
  assert.equal(serverSaid('src/a.py / src/B.py'), 'src/a.py / src/B.py');
  const begun = performance.now();
  for (let i = 0; i < 200; i += 1) serverSaid(`Traceback ${'x: '.repeat(400)}${i}`);
  assert.ok(performance.now() - begun < 2000, 'a long text of the server is read in no time');
  console.log('ALL OK');
} finally { rmSync(dir, { recursive: true, force: true }); }
