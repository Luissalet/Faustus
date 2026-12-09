// Check the documentation presets without contacting either endpoint.
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { githubRepo, MCP_PRESETS, presetUrl } from '../src/lib/mcpPresets.ts';

const scoped = MCP_PRESETS.find(preset => preset.url?.endsWith('/{repo}'));
const universal = MCP_PRESETS.find(preset => preset.url === 'https://mcp.deepwiki.com/mcp');
assert.equal(scoped?.url, 'https://gitmcp.io/{repo}');
assert.ok(universal, 'the universal documentation preset is available');
for (const preset of [scoped, universal]) {
  assert.equal(preset.transport, 'http');
  assert.equal(preset.command, '');
  assert.deepEqual(preset.args, []);
  assert.deepEqual(preset.env, {});
}

assert.equal(githubRepo('example/sample'), 'example/sample');
assert.equal(githubRepo('https://github.com/example/sample.git'), 'example/sample');
assert.equal(githubRepo('https://github.com/example/sample/tree/main/docs'), 'example/sample');
assert.equal(githubRepo('not a repo'), null);
assert.equal(githubRepo('https://invalid.example/a/b'), null);
assert.equal(githubRepo('owner/..'), null);
assert.equal(presetUrl(scoped, 'https://github.com/example/sample.git'), 'https://gitmcp.io/example/sample');
assert.equal(presetUrl(scoped, ''), null);
assert.equal(presetUrl(universal, ''), universal.url);

const read = p => readFileSync(new URL(p, import.meta.url), 'utf8');
const form = read('../src/screens/settings/IntegrationsMore.tsx');
assert.match(form, /if \(p\.url\) \{[\s\S]*?setTransport\(p\.transport \?\? 'http'\)/, 'a remote preset sets URL and transport, no command');
assert.match(form, /data-testid="mcp-repo"/, 'the repository field');
console.log('mcp-docs-presets: ALL OK');
