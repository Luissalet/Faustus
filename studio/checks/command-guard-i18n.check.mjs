import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { build } from 'esbuild';

const { rules, degraded } = JSON.parse(readFileSync(0, 'utf8'));
const dir = mkdtempSync(join(tmpdir(), 'faustus-command-guard-i18n-'));
try {
  const outfile = join(dir, 'check.mjs');
  await build({
    stdin: {
      contents: "export { commandGuardCardText } from './studio/src/lib/command-guard-i18n'; export { setLang } from './studio/src/i18n';",
      resolveDir: process.cwd(),
    },
    bundle: true, format: 'esm', platform: 'node', outfile,
  });
  const { commandGuardCardText, setLang } = await import(pathToFileURL(outfile).href);
  const levels = {
    en: { CAUTION: 'Caution', DANGEROUS: 'Dangerous', CRITICAL: 'Critical' },
    es: { CAUTION: 'Precaución', DANGEROUS: 'Peligroso', CRITICAL: 'Crítico' },
  };
  for (const [lang, localizedLevels] of Object.entries(levels)) {
    setLang(lang, { persist: false });
    for (const { rule, tier, question, description } of rules) {
      const card = commandGuardCardText(question, description);
      const level = localizedLevels[tier];
      assert.ok(level, tier);
      const heading = lang === 'es' ? `Nivel ${level} · Regla ${rule}.` : `Tier ${level} · Rule ${rule}.`;
      const match = lang === 'es'
        ? "El patrón ha coincidido con 'fragment {tier}' en el comando de bash."
        : "The pattern matched 'fragment {tier}' in the bash command.";
      assert.equal(card.question, lang === 'es'
        ? '¿Quieres ejecutar este comando destructivo? preview {rule} — sample'
        : 'Run this destructive command? preview {rule} — sample');
      assert.ok(card.description.startsWith(heading + ' '), card.description);
      assert.ok(card.description.includes(match), card.description);
      const reason = card.description.slice(heading.length, card.description.indexOf(match)).trim();
      assert.match(reason, lang === 'es' ? /^(Puede|Este patrón) .+\.$/ : /^This .+\.$/, rule);
      if (rule === 'git.clean_force') {
        assert.equal(reason, lang === 'es'
          ? 'Puede borrar archivos sin seguimiento del árbol de trabajo.'
          : 'This can delete untracked files from the working tree.');
      }
    }

    const reasons = lang === 'es'
      ? ['Se ha agotado el tiempo de clasificación.', 'Ha fallado el clasificador.',
        'La guarda no ha podido completar la clasificación del comando.', 'Ha fallado la guarda de comandos.']
      : ['The time limit for classification was reached.', 'The classifier failed.',
        'The guard could not finish classifying the command.', 'The command guard failed.'];
    for (const [index, raw] of degraded.entries()) {
      const card = commandGuardCardText(raw.question, raw.description);
      assert.ok(card.description.startsWith(lang === 'es' ? 'Comando sin clasificar.' : 'Unclassified command.'));
      assert.ok(card.description.includes(reasons[Math.min(index, reasons.length - 1)]), card.description);
      assert.ok(card.question.endsWith('preview {rule} — sample'), card.question);
    }
  }

  const raw = rules[0];
  const unknown = raw.description.replace(raw.rule, 'future.rule');
  const preview = raw.question.slice(0, -raw.description.length);
  assert.ok(commandGuardCardText(preview + unknown, unknown).description.includes('Regla future.rule.'));
  assert.deepEqual(commandGuardCardText('Allow this task to continue?', 'Opaque diagnostic'), {
    question: '¿Dejar que esta tarea continúe?', description: 'Opaque diagnostic',
  });
  assert.deepEqual(commandGuardCardText(raw.question, 'Opaque diagnostic'), {
    question: raw.question, description: 'Opaque diagnostic',
  });
  console.log(`${rules.length} rules and ${degraded.length} degraded cases in both languages`);
} finally {
  rmSync(dir, { recursive: true, force: true });
}
