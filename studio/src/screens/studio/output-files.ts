import type {Turn} from './model';
import {patchPaths} from './file-activity';
import type {PanelAction, PanelState} from './panel';

/** Only completed writes are results. A proposal, denial or failed write is not an artifact. */
export function outputFiles(turns:Turn[]):string[] {
  const paths = new Set<string>();
  const add = (path:unknown) => {
    if(typeof path === 'string' && path.trim() && path.length < 4096) paths.add(path.trim());
  };
  for(const turn of turns) for(const step of turn.steps) {
    if(step.state !== 'succeeded') continue;
    const patched = step.tool === 'apply_patch' ? patchPaths(step.command) : [];
    if(patched.length) patched.forEach(add); else add(step.diff?.file);
    if(!/^(write_file|edit_file|create_file|transform_media)$/.test(step.tool)) continue;
    for(const raw of [step.command, step.output]) {
      try {
        const data:unknown = JSON.parse(raw || '');
        if(data && typeof data === 'object' && !Array.isArray(data)) add((data as {path?:unknown}).path);
      } catch { /* Legacy file tools use a path on the first line. */ }
    }
    if(step.command && !step.command.trim().startsWith('{') && step.tool !== 'transform_media')
      add(step.command.split('\n')[0]);
  }
  return [...paths];
}

/** The same files, each in the folder its turn worked in: a talk can change of folder. */
export function resultFiles(turns:Turn[], workspace:string):{workspace:string; path:string}[] {
  const rows = new Map<string, {workspace:string; path:string}>();
  for(const turn of turns) for(const path of outputFiles([turn])) {
    const folder = turn.summary?.workspace || workspace;
    rows.set(`${folder}\n${path}`, {workspace:folder, path});
  }
  return [...rows.values()];
}

/** What pressing «Beside» opens: the only thing the talk has made, the proposals when it has made none, or the list. */
export function besideAction(state:PanelState, turns:Turn[], workspace:string, waiting:number):PanelAction {
  if(state.tab !== 'outputs') return {type:'open'};
  const docs = new Set([...state.documents.map((d) => d.id), ...turns.flatMap((turn) => turn.steps.map((step) => step.docId))].filter((id):id is string => Boolean(id)));
  const files = new Map([...resultFiles(turns, workspace), ...state.files].map((file) => [`${file.workspace}\n${file.path}`, file]));
  const images = turns.some((turn) => turn.images.length > 0);
  if(!docs.size && !files.size && !images) return waiting > 0 ? {type:'open', tab:'propuestas'} : {type:'open'};
  if(images || docs.size + files.size !== 1) return {type:'open'};
  const [id] = docs;
  if(id) return {type:'doc', doc:state.documents.find((d) => d.id === id) ?? {id, title:'', language:'', content:'', version:0, streaming:false, suggestions:[]}};
  const [file] = files.values();
  return file.workspace ? {type:'file', ...file} : {type:'open'};
}
