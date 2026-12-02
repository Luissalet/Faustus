/** A server rewrite of the answer (a stopped turn's explanation) is shown in the panel. */
import assert from 'node:assert/strict';
import { Window } from 'happy-dom';
import { webcrypto } from 'node:crypto';

if (!globalThis.crypto) Object.defineProperty(globalThis, 'crypto', { value: webcrypto });
const dom = new Window({ url: 'https://response-replace.example/' });
for (const key of ['window', 'document', 'HTMLElement', 'customElements', 'CustomEvent', 'Event', 'Node', 'ShadowRoot', 'MutationObserver', 'getComputedStyle']) {
  (globalThis as Record<string, unknown>)[key] = (dom as unknown as Record<string, unknown>)[key];
}
const { FaustusChatElement, defineFaustusChat } = await import('../src/faustus-chat.js');
defineFaustusChat();

const STOPPED = 'Detuve el turno sin guardar el cambio: intenté aplicar un parche y la aplicación lo rechazó 3 veces seguidas (motivo: el texto aparece 4 veces).';

async function run(frames: Record<string, unknown>[]): Promise<Element> {
  const body = frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join('') + 'data: [DONE]\n\n';
  const transport: typeof fetch = async (input, init = {}) => {
    const url = new URL(String(input));
    if (url.pathname === '/api/hoard-copilot/conversations') {
      return Response.json(init.method === 'POST' ? { session_id: 'replace-session' } : { conversations: [] });
    }
    if (url.pathname.startsWith('/api/hoard-copilot/conversations/')) return Response.json({ messages: [] });
    if (url.pathname.includes('/draft')) return Response.json({ text: '', attachment_ids: [] });
    if (url.pathname.startsWith('/api/chat/resume/')) return Response.json({ detail: 'No active run' }, { status: 404 });
    if (url.pathname === '/api/chat_stream') {
      return new Response(new TextEncoder().encode(body), { headers: { 'content-type': 'text/event-stream', 'X-Odysseus-Run-Id': 'replace-run' } });
    }
    throw new Error(`Unexpected request ${url.pathname}`);
  };
  const panel = document.createElement('faustus-chat') as InstanceType<typeof FaustusChatElement>;
  panel.server = 'https://faustus.example';
  panel.fetch = transport;
  panel.contextProvider = () => ({ origin: { app_id: 'replace-qa', data_space_id: 'private-replace' } });
  document.body.append(panel);
  let ended = false;
  panel.addEventListener('faustus:turn-end', () => { ended = true; });
  await panel.send('Cambia el botón');
  for (let index = 0; index < 200 && !ended; index++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.ok(ended, 'the turn ended');
  return panel.shadowRoot!.querySelector('.fc-transcript')!;
}

// The turn ends with only tool lines and the server's explanation: the person reads it.
let transcript = await run([
  { type: 'panel_tools', edit_tools: false, reason: 'data_space_unanswered', candidates: 1 },
  { type: 'tool_start', tool: 'mcp__canvas__app_project_patch', command: '{"id":"p"}', call_id: 'c1' },
  { type: 'tool_output', tool: 'mcp__canvas__app_project_patch', output: '{"code":"literal_match"}', call_id: 'c1' },
  { type: 'response_replace', text: STOPPED },
]);
let agent = [...transcript.querySelectorAll('.fc-msg[data-role="agent"]')];
assert.equal(agent.length, 1, 'one answer bubble');
assert.equal(agent[0].textContent?.trim(), STOPPED);
assert.ok(!(transcript.textContent || '').includes('panel_tools'), 'the diagnosis is not shown as text');

// A replacement takes the place of what was streamed before it.
transcript = await run([{ delta: 'Voy a cambiar el botón.' }, { type: 'response_replace', text: STOPPED }]);
agent = [...transcript.querySelectorAll('.fc-msg[data-role="agent"]')];
assert.equal(agent.length, 1);
assert.equal(agent[0].textContent?.trim(), STOPPED);

// An empty replacement keeps what is already shown.
transcript = await run([{ delta: 'Listo.' }, { type: 'response_replace', text: '' }]);
agent = [...transcript.querySelectorAll('.fc-msg[data-role="agent"]')];
assert.equal(agent.length, 1);
assert.equal(agent[0].textContent?.trim(), 'Listo.');
// A provider abort invalidates its optimistic text and reasoning, even on an empty rollback.
transcript = await run([
  { delta: 'Failed reasoning 🧪', thinking: true },
  { delta: 'Stale answer.' },
  { type: 'response_replace', text: '', discarded_thinking_chars: 18 },
  { delta: 'Recovered.' },
]);
agent = [...transcript.querySelectorAll('.fc-msg[data-role="agent"]')];
assert.equal(agent.length, 1);
assert.equal(agent[0].textContent?.trim(), 'Recovered.');
assert.equal(transcript.querySelector('.fc-thinking'), null);

// A retry after a completed tool preserves all earlier reasoning and receipts.
transcript = await run([
  { delta: 'Keep 🧩', thinking: true },
  { delta: 'Prior answer.' },
  { type: 'tool_start', tool: 'mcp__canvas__app_project_patch', call_id: 'saved' },
  { type: 'tool_output', tool: 'mcp__canvas__app_project_patch', call_id: 'saved', output: 'saved' },
  { delta: 'Drop 🧪', thinking: true },
  { delta: ' stale' },
  { type: 'response_replace', text: 'Prior answer.', discarded_thinking_chars: 6 },
  { delta: ' Recovered.' },
]);
assert.equal(transcript.querySelector('.fc-msg[data-role="agent"]')?.textContent?.trim(), 'Prior answer. Recovered.');
assert.equal(transcript.querySelector('.fc-thinking-body')?.textContent, 'Keep 🧩');
assert.equal(transcript.querySelectorAll('.fc-tool').length, 1);

// After an approval the next request continues the same bubble: an empty rollback of that request keeps what the
// earlier request said, and a non-empty one is added after it.
for (const [rollback, expected] of [
  [{ type: 'response_replace', text: '', discarded_thinking_chars: 13 }, 'He comprobado el estado previo. Operación completada.'],
  [{ type: 'response_replace', text: ' Paso uno.', discarded_thinking_chars: 13 }, 'He comprobado el estado previo. Paso uno. Operación completada.'],
] as const) {
  const streams = [
    [{ delta: 'He comprobado el estado previo.' },
     { type: 'ask_user', data: { kind: 'tool_approval', question: '¿Continuar?', approval_id: 'approval-qa' } }],
    [{ delta: 'Provisional 1', thinking: true }, { delta: ' descartado' }, rollback, { delta: ' Operación completada.' }],
  ];
  let posts = 0;
  const transport: typeof fetch = async (input, init = {}) => {
    const url = new URL(String(input));
    if (url.pathname === '/api/hoard-copilot/conversations') {
      return Response.json(init.method === 'POST' ? { session_id: 'approval-session' } : { conversations: [] });
    }
    if (url.pathname.startsWith('/api/hoard-copilot/conversations/')) return Response.json({ messages: [] });
    if (url.pathname.includes('/draft')) return Response.json({ text: '', attachment_ids: [] });
    if (url.pathname.startsWith('/api/chat/resume/')) return Response.json({ detail: 'No active run' }, { status: 404 });
    if (url.pathname === '/api/chat_stream') {
      const frames = streams[posts++] ?? [];
      const body = frames.map(frame => `data: ${JSON.stringify(frame)}\n\n`).join('') + 'data: [DONE]\n\n';
      return new Response(new TextEncoder().encode(body), { headers: { 'content-type': 'text/event-stream', 'X-Odysseus-Run-Id': `approval-run-${posts}` } });
    }
    throw new Error(`Unexpected request ${url.pathname}`);
  };
  const panel = document.createElement('faustus-chat') as InstanceType<typeof FaustusChatElement>;
  panel.server = 'https://faustus.example';
  panel.fetch = transport;
  panel.contextProvider = () => ({ origin: { app_id: 'replace-qa', data_space_id: 'private-replace' } });
  document.body.append(panel);
  let ended = false;
  panel.addEventListener('faustus:turn-end', () => { ended = true; });
  const sending = panel.send('Aplica el cambio');
  let approve: HTMLButtonElement | null = null;
  for (let index = 0; index < 200 && !approve; index++) {
    approve = panel.shadowRoot!.querySelector('.fc-ask button.fc-btn-primary');
    if (!approve) await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.ok(approve, 'the approval card is shown');
  approve!.click();
  for (let index = 0; index < 300 && !ended; index++) await new Promise(resolve => setTimeout(resolve, 10));
  assert.ok(ended, 'the continued turn ended');
  await sending;
  assert.equal(posts, 2);
  const shown = [...panel.shadowRoot!.querySelectorAll('.fc-msg[data-role="agent"]')].map(node => node.textContent?.trim());
  assert.deepEqual(shown, [expected]);
  panel.remove();
}
console.log('response replace ok');
