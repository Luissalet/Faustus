import assert from 'node:assert/strict';
import { build } from 'esbuild';
import { Window } from 'happy-dom';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const window = new Window({url:'http://localhost/library'});
for (const key of ['window','document','navigator','HTMLElement','Element','Node','MutationObserver','ResizeObserver','Event','CustomEvent','getComputedStyle']) Object.defineProperty(globalThis,key,{configurable:true,value:key==='getComputedStyle'?window.getComputedStyle.bind(window):key==='window'?window:window[key]});
globalThis.IS_REACT_ACT_ENVIRONMENT=true;
globalThis.requestAnimationFrame=callback=>setTimeout(callback,0);
globalThis.cancelAnimationFrame=clearTimeout;
const outfile=join(mkdtempSync(join(tmpdir(),'faustus-knowledge-')),'test.mjs');
await build({stdin:{contents:`export {LibraryScreen} from './studio/src/screens/Library'; export {KnowledgeScreen} from './studio/src/screens/library/Knowledge'; export {ContextualTools} from './studio/src/shell/contextualTools'; export {setLang} from './studio/src/i18n'; export {createElement,act} from 'react'; export {createRoot} from 'react-dom/client'; export {MemoryRouter,Routes,Route,useLocation} from 'react-router';`,resolveDir:process.cwd(),loader:'tsx'},bundle:true,format:'esm',platform:'node',outfile,define:{'process.env.NODE_ENV':'"development"'},loader:{'.css':'empty'},logLevel:'silent'});
const m=await import(pathToFileURL(outfile).href);
const requests=[];
const offline=new Set();
globalThis.fetch=async(input,init={})=>{
  const url=String(input);requests.push({url,method:init.method||'GET'});
  if(offline.has(url))return new Response(null,{status:503});
  if(url==='/api/brain/tree')return Response.json({folders:['Notes'],notes:[]});
  if(url==='/api/memory')return Response.json({memory:[{id:'kept',text:'Original stored memory',category:'fact',timestamp:1}]});
  if(url==='/api/gallery/library')return Response.json({items:[]});
  if(url==='/api/documents/library')return Response.json({documents:[]});
  if(url==='/api/pizarra?session=')return Response.json({boards:[]});
  if(url==='/api/hoja?session=')return Response.json({sheets:[]});
  return new Response(null, {status:404});
};
function proof(){const loc=m.useLocation();return m.createElement('output',{'data-testid':'location'},loc.pathname+loc.search+loc.hash);}
function harness(){return m.createElement('div',null,m.createElement(proof),m.createElement(m.ContextualTools),m.createElement(m.Routes,null,
  m.createElement(m.Route,{path:'/library',element:m.createElement(m.LibraryScreen)}),
  m.createElement(m.Route,{path:'/memory',element:m.createElement(m.KnowledgeScreen)}),
  m.createElement(m.Route,{path:'/brain',element:m.createElement(m.KnowledgeScreen)})));
}
const tick=()=>new Promise(resolve=>setTimeout(resolve,0));
async function settle(){await m.act(async()=>{for(let i=0;i<8;i++)await tick();});}
async function mount(url){const host=document.createElement('div');document.body.append(host);const root=m.createRoot(host);await m.act(async()=>root.render(m.createElement(m.MemoryRouter,{initialEntries:[url]},m.createElement(harness))));await settle();return {host,root};}
const at=host=>host.querySelector('[data-testid="location"]').textContent;
const click=async(host,id)=>{await m.act(async()=>host.querySelector(`[data-testid="${id}"]`).click());await settle();};

const {host,root}=await mount('/library?type=documento&q=retained');
assert.ok(host.querySelector('[data-testid="library-type-knowledge"]'),'Knowledge is discoverable from Library');
await click(host,'library-type-knowledge');
assert.equal(at(host),'/memory');
assert.equal(host.querySelector('[data-testid="library-type-knowledge"]').getAttribute('aria-selected'),'true');
assert.ok(host.querySelector('[data-testid="memory"]'),'the original Memory screen is mounted');
assert.match(host.textContent,/Original stored memory/,'stored content survives the new navigation');
await click(host,'memory-tab-changes');
assert.equal(at(host),'/memory?t=changes');
assert.ok(host.querySelector('[data-testid="library-knowledge"]'),'native Memory query changes stay in Knowledge');
await click(host,'knowledge-brain');
assert.equal(at(host),'/brain');
assert.ok(host.querySelector('[data-testid="brain-screen"]'),'the original Brain screen is mounted');
const parent=host.querySelector('a[href="/library?type=knowledge"]');
assert.ok(parent,'return navigation points to Knowledge');
await m.act(async()=>parent.click());await settle();
assert.equal(at(host),'/memory');
assert.equal(host.querySelector('[data-testid="library-type-knowledge"]').getAttribute('aria-selected'),'true');
await click(host,'library-type-chats');
assert.equal(at(host),'/library?type=chats');
assert.ok(host.querySelector('[data-testid="library"]'));
const sources = ['/api/gallery/library', '/api/documents/library'];
assert.equal(requests.filter(({url}) => sources.includes(url)).length, 0,
  'Documents, knowledge and chats do not request the combined overview');
offline.add(sources[0]);
offline.add(sources[1]);
await click(host, 'library-type-todo');
const retry = host.querySelector('[data-testid="empty-state"][role="alert"] button');
assert.ok(retry, 'an outage offers a retry');
assert.ok(host.querySelector('[data-testid="library-type-imagen"]'), 'tabs remain usable');
assert.equal(host.querySelector('[data-testid="library-card"]'), null);
offline.delete(sources[1]);
await m.act(async () => retry.click());
await settle();
assert.ok(host.querySelector('[data-testid="library-partial"]'), 'one source recovered');
offline.clear();
await click(host, 'library-retry');
assert.equal(host.querySelector('[data-testid="library-retry"]'), null);
assert.equal(at(host), '/library');
assert.equal(requests.filter(({url}) => sources.includes(url)).length, 6);
await m.act(async()=>root.unmount());

const legacy=await mount('/brain?note=Notes%2Fkept.md&view=graph#section');
assert.equal(at(legacy.host),'/brain?note=Notes%2Fkept.md&view=graph#section','legacy URLs and every parameter remain unchanged');
assert.equal(legacy.host.querySelector('[data-testid="knowledge-brain"]').getAttribute('aria-current'),'page');
await m.act(async()=>legacy.root.unmount());
await m.act(async()=>m.setLang('es',{persist:false}));
const spanish=await mount('/memory?t=changes');
assert.equal(spanish.host.querySelector('[data-testid="library-type-knowledge"]').textContent,'Conocimiento');
assert.ok(requests.every(request=>request.method==='GET'),'navigation performs no writes or migrations');
await click(spanish.host, 'knowledge-passages');
assert.equal(at(spanish.host), '/memory?view=passages');
assert.equal(spanish.host.querySelector('.fs-knowledge__sections [aria-current=page]').textContent, 'Pasajes');
assert.equal(spanish.host.querySelectorAll('.fs-knowledge__sections [aria-current=page]').length, 1);
const form = spanish.host.querySelector('.fs-passages form');
assert.ok(form.querySelector('button[type=submit]').disabled);
assert.ok(!requests.some(r => r.url === '/api/rag/search'), 'opening the preview does not run a query');
const input = form.querySelector('input[type=search]');
const lookup = [];
let browsing;
let finishListing;
const neighborhoods = [];
const context = 'Relevant documents:\n\n[guide.pdf p7]\nExa\n[Truncated]';
const clipboard = [];
Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => clipboard.push(text)}});
const contextButton = label => [...spanish.host.querySelectorAll('.fs-passages button')]
  .find(el => el.textContent === label);
globalThis.fetch = async (url, init) => {
  if (url.startsWith('/api/rag/sources?')) {
    if (browsing) return new Promise(resolve => { browsing = init.signal; finishListing = resolve; });
    browsing = init.signal;
    return Response.json({sources: [{filename: 'guide.pdf', source: 'docs/guide.pdf', passages: 2}],
      offset: 0, limit: 6, total: 1});
  }
  if (url === '/api/rag/neighbors') {
    const body = JSON.parse(init.body);
    neighborhoods.push(body);
    return Response.json({...body, status: 'ok', before: {id: 'p', text: 'Previous page', locator: 'p6'}, after: null});
  }
  assert.equal(url, '/api/rag/search');
  const args = JSON.parse(init.body);
  lookup.push(args);
  const passage = {id: 'hit', rank: 1, chunk_id: 0, source: 'docs/guide.pdf', filename: 'guide.pdf', locator: 'p7',
    text: 'Example', context_status: 'partial', context_chars: 3, used: true};
  return Response.json({document_source: args.document_source,
    context: args.source === 'brain' ? '' : context, results: args.source === 'brain' ? [] : [passage]});
};
await m.act(async () => {
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, 'lamp');
  input.dispatchEvent(new window.Event('input', {bubbles: true}));
});
const submit = () => m.act(async () => { form.dispatchEvent(new window.Event('submit', {bubbles: true, cancelable: true})); });
await submit();
assert.equal(lookup[0].query, 'lamp');
assert.equal(lookup[0].source, 'documents');
assert.equal(lookup[0].include_context, true);
assert.ok(!spanish.host.querySelector('.fs-passage__context'));
await m.act(async () => contextButton('Ver contexto').click());
assert.equal(spanish.host.querySelector('.fs-passage__context').textContent, context);
await m.act(async () => contextButton('Copiar contexto').click());
assert.deepEqual(clipboard, [context]);
assert.equal(lookup.length, 1);
assert.match(spanish.host.textContent, /Copiado/);
assert.ok(spanish.host.querySelector('[data-status=partial]'));
await m.act(async () => spanish.host.querySelector('.fs-passage button').click());
assert.equal(lookup[1].document_source, 'docs/guide.pdf');
assert.ok(!spanish.host.querySelector('.fs-passage__context'));
assert.doesNotMatch(spanish.host.textContent, /Copiado/);
assert.equal(neighborhoods.length, 0);
navigator.clipboard.writeText = async () => { throw new Error('denied'); };
document.execCommand = () => false;
await m.act(async () => contextButton('Copiar contexto').click());
assert.equal(spanish.host.querySelector('.fs-passage__context').textContent, context,
  'a denied clipboard leaves a selectable preview');
assert.match(spanish.host.textContent, /cópialo a mano/);
assert.equal(lookup.length, 2);
const openNeighbors = () => [...spanish.host.querySelectorAll('.fs-passage button')]
  .find(el => /pasajes cercanos/i.test(el.textContent)).click();
await m.act(async () => openNeighbors());
assert.deepEqual(neighborhoods, [{document_source: 'docs/guide.pdf', passage_id: 'hit', expected_chunk_id: 0, expected_locator: 'p7'}]);
assert.match(spanish.host.querySelector('.fs-passage__neighbors').textContent, /Pasaje anterior · p6Previous page/);
assert.equal(lookup.length, 2, 'reading neighbors does not run another search');
await m.act(async () => openNeighbors());
assert.ok(!spanish.host.querySelector('.fs-passage__neighbors'));
assert.equal(browsing, undefined, 'the index is fetched only on demand');
const browse = async () => {
  await m.act(async () => form.querySelector('button[data-testid="choose-document"]').click());
  await m.act(async () => new Promise(resolve => setTimeout(resolve, 20)));
};
await browse();
const choice = spanish.host.querySelector('.fs-passage-picker__item');
assert.match(choice.textContent, /2 pasajes/);
await m.act(async () => choice.click());
assert.equal(lookup[2].document_source, 'docs/guide.pdf');
assert.ok(!spanish.host.querySelector('.fs-passage-picker'));
await browse();
assert.ok(finishListing && !browsing.aborted);
await m.act(async () => {
  form.querySelector('select').value = 'brain';
  form.querySelector('select').dispatchEvent(new window.Event('change', {bubbles: true}));
});
assert.ok(!spanish.host.querySelector('.fs-passage'));
await submit();
assert.ok(browsing.aborted);
await m.act(async () => finishListing(Response.json({sources: [], total: 0})));
assert.ok(!spanish.host.querySelector('.fs-passage-picker'));
assert.equal(lookup[3].source, 'brain');
assert.ok(!('document_source' in lookup[3]));
assert.match(spanish.host.textContent, /No hay fragmentos/);
assert.ok(!contextButton('Copiar contexto'));
await m.act(async()=>spanish.root.unmount());
console.log('PASS Library → Knowledge, native Memory/Brain, return, legacy queries, Spanish and read-only navigation');
await window.happyDOM.abort();
process.exit(0);
