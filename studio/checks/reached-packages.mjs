// Prints, for one entry module, every package it reaches through the application's own modules, each with
// the chain of files that leads to it:  node reached-packages.mjs <entry> [tsconfig]
// The graph is the bundler's own, so it is what would really be loaded: a comment, a type-only import or a
// name nothing uses is not a dependency, and an import is one however it is spelled. An import of the
// application's own code that cannot be resolved ends the walk with an error instead of going unseen: that
// includes one written with an alias of the project, which the bundler would otherwise take for a package.
import { buildSync } from 'esbuild';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const [entry, tsconfig] = process.argv.slice(2);
if (!entry) {
  console.error('usage: node reached-packages.mjs <entry> [tsconfig]');
  process.exit(2);
}
const options = {
  entryPoints: [entry], bundle: true, write: false, metafile: true, packages: 'external', format: 'esm',
  logLevel: 'silent', absWorkingDir: process.cwd(),
};
if (tsconfig) options.tsconfig = tsconfig;
// The project's own aliases ("@studio/*" gives "@studio/"): a path that starts with one is never a package.
let aliases = [];
if (tsconfig) {
  try {
    const paths = JSON.parse(readFileSync(tsconfig, 'utf8')).compilerOptions?.paths ?? {};
    aliases = Object.keys(paths).map((key) => key.replace(/\*$/, '')).filter(Boolean);
  } catch (error) {
    console.error('the walk cannot follow the project aliases: ' + tsconfig + ' could not be read (' + error.message + ')');
    process.exit(1);
  }
}

let inputs;
try {
  inputs = buildSync(options).metafile.inputs;
} catch (error) {
  console.error('the walk cannot follow an import: ' + (error.errors ?? []).map((e) => e.text).join('; '));
  process.exit(1);
}
const start = Object.keys(inputs).find((key) => resolve(key) === resolve(entry));
if (!start) {
  console.error('the entry is not in the graph: ' + entry);
  process.exit(1);
}
const packageOf = (spec) => (spec.startsWith('@') ? spec.split('/').slice(0, 2).join('/') : spec.split('/')[0]);
const reached = {};
const seen = new Set();
const queue = [[start, [start]]];
while (queue.length) {
  const [file, chain] = queue.shift();
  if (seen.has(file)) continue;
  seen.add(file);
  for (const imported of inputs[file]?.imports ?? []) {
    if (!imported.external) {
      queue.push([imported.path, [...chain, imported.path]]);
      continue;
    }
    if (aliases.some((alias) => imported.path.startsWith(alias))) {
      console.error('the walk cannot follow an import: ' + file + ' imports ' + imported.path + ', which was not found');
      process.exit(1);
    }
    reached[packageOf(imported.path)] ??= chain;
  }
}
console.log(JSON.stringify({ modules: seen.size, reached }));
