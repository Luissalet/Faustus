import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'esbuild';
import { Window } from 'happy-dom';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const temporary = mkdtempSync(join(tmpdir(), 'faustus-navigation-'));
const browser = new Window({ url: 'http://127.0.0.1/' });
for (const key of ['window', 'document', 'navigator', 'HTMLElement', 'Element', 'Node', 'MutationObserver', 'getComputedStyle']) Object.defineProperty(globalThis, key, { configurable: true, value: key === 'getComputedStyle' ? browser.getComputedStyle.bind(browser) : browser[key] });
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.fetch = async () => ({ ok: true, json: async () => ({ creator_enabled: false }) });

try {
  const outfile = join(temporary, 'test.mjs');
  await build({ stdin: { contents: `
    export * from './studio/src/shell/routes';
    export * from './studio/src/shell/toolPlacement';
    export * from './studio/src/screens/settings/SettingsNavigation';
    export { SettingsScreen } from './studio/src/screens/Settings';
    export { SourceControlScreen } from './studio/src/screens/SourceControl';
    export * from './studio/src/screens/studio/commands';
    export { createElement, act, useState } from 'react';
    export { createRoot } from 'react-dom/client';
    export { MemoryRouter } from 'react-router';
  `, resolveDir: root, loader: 'tsx' }, bundle: true, platform: 'node', format: 'esm', outfile, loader: { '.css': 'empty' }, logLevel: 'silent' });
  const m = await import(pathToFileURL(outfile));
  const toolPaths = m.TOOLS.map(tool => tool.path);
  assert.equal(new Set(toolPaths).size, toolPaths.length);
  assert.ok(Object.keys(m.TOOL_PLACEMENT).every(path => toolPaths.includes(path)), 'every contextual tool is searchable');
  assert.equal(m.toolsIn('project').filter(tool => tool.path === '/source-control').length, 1);
  assert.equal(m.toolHref('/source-control', 'project a'), '/projects/project%20a?tab=repos');
  assert.equal(m.toolHref('/alternatives', 'project a'), '/alternatives?project=project+a');
  assert.equal(m.toolContext('/projects/abc'), 'project');
  assert.equal(m.toolContext('/extraction'), 'library');
  assert.equal(m.toolContext('/completion'), 'activity');
  assert.equal(m.toolsIn('library').some(tool => tool.path === '/creator'), false);
  assert.equal(m.toolsIn('library', true).some(tool => tool.path === '/creator'), true);
  assert.equal(m.resolveCommand('research', 'a question').command.route, undefined, 'research stays in the conversation');
  for (const name of ['extract', 'extraction', 'git', 'context', 'skills', 'hoards']) assert.ok(m.resolveCommand(name, ''), name);
  assert.equal(m.DESTINATIONS.some(item => item.path === '/source-control'), false);
  assert.deepEqual(m.DESTINATIONS.map(item => item.path), [
    '/studio', '/projects', '/library', '/automations', '/activity', '/dojo', '/connectors',
  ]);
  assert.equal(m.MOBILE_DESTINATIONS.length, 3, 'the fourth mobile control opens search/navigation');

  const shellSource = readFileSync(join(root, 'studio/src/shell/AppShell.tsx'), 'utf8');
  for (const path of toolPaths) {
    assert.ok(shellSource.includes('<Route path="' + path + '"'), path + ' has a route');
  }
  const studioSource = readFileSync(join(root, 'studio/src/screens/Studio.tsx'), 'utf8');
  const paletteSource = readFileSync(join(root, 'studio/src/shell/CommandPalette.tsx'), 'utf8');
  assert.match(paletteSource, /query\.trim\(\) \? TOOLS\.filter\(/, 'search includes tools outside contextual menus');
  assert.ok(shellSource.includes('fs-nav__account\"><SphereChip />'), 'global sphere lives beside settings');
  assert.ok(!studioSource.includes('<SphereChip'), 'conversation header has no global sphere');
  assert.ok(paletteSource.includes('fs-palette__account\"><span>{t(\'Sphere\')}</span><SphereChip />'), 'mobile More retains the sphere menu');

  const settingsSource = readFileSync(join(root, 'studio/src/screens/Settings.tsx'), 'utf8');
  const sectionsAt = settingsSource.indexOf('const SECTIONS:');
  const modelsAt = settingsSource.indexOf('/* ── Models:');
  assert.ok(sectionsAt >= 0 && modelsAt > sectionsAt, 'settings section boundaries exist');
  const sectionKeys = [...settingsSource.slice(sectionsAt, modelsAt).matchAll(/key: '([^']+)'/g)].map(match => match[1]);
  const grouped = m.SETTINGS_GROUPS.flatMap(group => group.sections);
  assert.deepEqual([...grouped].sort(), [...sectionKeys].sort(), 'every settings section occurs exactly once');
  assert.equal(new Set(grouped).size, grouped.length);
  assert.ok(m.settingMatches('defaults', 'Default AI', 'temperatura'));
  assert.ok(m.settingMatches('voice', 'Voice', 'dictado'));
  assert.ok(m.settingMatches('repositories', 'Repositories', 'git'));

  const sections = sectionKeys.map(key => ({ key, label: key === 'voice' ? 'Voice' : key }));
  let selected = 'general';
  function Harness() {
    const [section, setSection] = m.useState('general');
    return m.createElement(m.MemoryRouter, null, m.createElement(m.SettingsNavigation, { sections, section, onChange: value => { selected = value; setSection(value); } }));
  }
  const host = document.createElement('div'); document.body.append(host);
  const renderer = m.createRoot(host);
  await m.act(async () => renderer.render(m.createElement(Harness)));
  assert.equal(host.querySelectorAll('[data-testid^="settings-group-"]').length, 5);
  assert.equal(host.querySelector('[data-testid="settings-section-local"]'), null, 'model infrastructure does not crowd general settings');
  await m.act(async () => host.querySelector('[data-testid="settings-group-ai"]').click());
  assert.equal(selected, 'models');
  assert.ok(host.querySelector('[data-testid="settings-section-local"]'));
  assert.equal(host.querySelector('[data-testid="settings-section-shortcuts"]'), null);
  await m.act(async () => renderer.unmount());

  // A late local-installation response must not undo navigation made while it waited.
  let finishAuth;
  const auth = new Promise(resolve => { finishAuth = resolve; });
  globalThis.fetch = async url => {
    if (String(url).endsWith('/api/auth/status')) return auth;
    if (String(url).endsWith('/api/auth/settings')) return Response.json({});
    if (String(url).endsWith('/api/model-endpoints')) return Response.json([]);
    return new Response(null, { status: 404 });
  };
  const settingsHost = document.createElement('div'); document.body.append(settingsHost);
  const settingsRoot = m.createRoot(settingsHost);
  await m.act(async () => settingsRoot.render(m.createElement(m.MemoryRouter, { initialEntries: ['/settings?s=shortcuts'] }, m.createElement(m.SettingsScreen))));
  await m.act(async () => settingsHost.querySelector('[data-testid="settings-group-ai"]').click());
  assert.equal(settingsHost.querySelector('[data-testid="settings-section-models"]').getAttribute('aria-current'), 'page');
  await m.act(async () => { finishAuth(new Response(JSON.stringify({ auth_disabled: true, is_admin: true }), { headers: { 'Content-Type': 'application/json' } })); });
  assert.equal(settingsHost.querySelector('[data-testid="settings-section-models"]')?.getAttribute('aria-current'), 'page', 'late auth does not restore the initial settings section');
  await m.act(async () => settingsRoot.unmount());

  const gitRequests = [];
  globalThis.fetch = async (input) => {
    const url = String(input); gitRequests.push(url);
    const data = url.includes('/api/git/repos') ? { repos: [], git_version: '2.0' } : url.includes('/api/projects') ? [] : {};
    return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } });
  };
  const gitHost = document.createElement('div'); document.body.append(gitHost);
  const gitRoot = m.createRoot(gitHost);
  await m.act(async () => gitRoot.render(m.createElement(m.MemoryRouter, { initialEntries: ['/source-control?project=project-one'] }, m.createElement(m.SourceControlScreen))));
  assert.ok(gitHost.querySelector('[data-testid="source-control"]'), 'project Git full-screen link opens the full screen instead of redirecting back');
  assert.ok(gitHost.querySelector('[data-testid="source-control-panel"]'));
  assert.equal(gitHost.querySelector('[data-testid="git-radar"]'), null, 'project Git does not show the installation-wide radar');
  assert.ok(gitRequests.some(url => url.includes('/api/git/repos?project_id=project-one')), 'full-screen Git retains the project scope at the API');
  await m.act(async () => gitRoot.unmount());

  const shell = readFileSync(join(root, 'studio/src/shell/AppShell.tsx'), 'utf8');
  assert.ok(!shell.includes('tools.map('), 'no permanent tool inventory in the sidebar');
  assert.ok(!shell.includes('useBadges'), 'sidebar does not poll every repository');
  assert.ok(shell.includes('nav-more') && shell.includes('nav-search'), 'mouse and mobile can reach all destinations');
  console.log('ALL OK: navigation coverage, project scope, research, settings groups, live settings navigation and delayed auth');
} finally {
  await browser.happyDOM.abort();
  assert.equal(dirname(resolve(temporary)), resolve(tmpdir()));
  assert.ok(temporary.startsWith(join(tmpdir(), 'faustus-navigation-')));
  rmSync(temporary, { recursive: true, force: true });
}
process.exit(0);
