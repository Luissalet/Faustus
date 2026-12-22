import assert from 'node:assert/strict';
import {build} from 'esbuild';
const bundle=await build({entryPoints:['studio/src/screens/studio/output-files.ts'],bundle:true,platform:'node',format:'esm',write:false});
const {outputFiles, besideAction}=await import('data:text/javascript;base64,'+Buffer.from(bundle.outputFiles[0].text).toString('base64'));
const step={tool:'write_file',state:'succeeded',command:'{"path":"report.md"}'};
for(const state of ['queued','running','waiting','paused','failed','cancelled']) {
  assert.deepEqual(outputFiles([{steps:[{...step,state,diff:{file:'proposed.md'}}]}]),[]);
}
assert.deepEqual(outputFiles([{steps:[step,{...step,command:'report.md\ncontents'},
  {tool:'transform_media',state:'succeeded',output:'{"path":"output.png"}'},
  {tool:'apply_patch',state:'succeeded',diff:{file:'patched.md'}},
  {tool:'read_file',state:'succeeded',command:'source.md'},
]}]),['report.md','output.png','patched.md']);
for(const command of ['null','{}','{"path":false}','{"path":"  "}']) {
  assert.doesNotThrow(()=>outputFiles([{steps:[{tool:'transform_media',state:'succeeded',command}]}]));
}
assert.deepEqual(outputFiles([{steps:[{tool:'apply_patch',state:'succeeded',command:'*** Begin Patch\n*** Update File: src/a.py\n*** Add File: src/b.py\n*** End Patch',diff:{file:'patch'}}]}]),['src/a.py','src/b.py'],'a patch over several files names each of them');
const chat=await build({entryPoints:['studio/src/adapters/chat.ts'],bundle:true,platform:'node',format:'esm',write:false,define:{'import.meta.env':'{}'}});
const {diffFrom}=await import('data:text/javascript;base64,'+Buffer.from(chat.outputFiles[0].text).toString('base64'));
const diff=(command,text='+x',file='bateria.py')=>diffFrom({file,text,added:1},command).file;
assert.equal(diff('{"path": "sensor/bateria.py", "old_string": "cut in the mid'),'sensor/bateria.py','the path asked for, also when the call was cut');
assert.equal(diff('{"path": "src\\\\sensor\\\\bateria.py"}'),'src\\sensor\\bateria.py','a Windows path');
assert.equal(diff('sensor/bateria.py\ncontents'),'sensor/bateria.py','the first line of an old call');
assert.equal(diff('','--- a//w/sensor/bateria.py\n+++ b//w/sensor/bateria.py\n'),'/w/sensor/bateria.py','the head of the diff');
assert.equal(diff('{"path": "other.py"}'),'bateria.py','another file never takes its name');
const none={tab:'outputs',documents:[],files:[]}, talk=(...steps)=>[{steps,images:[]}];
assert.deepEqual(besideAction(none,talk(),'/w',0),{type:'open'},'nothing made and nothing waiting: the list');
assert.deepEqual(besideAction(none,talk(),'/w',2),{type:'open',tab:'propuestas'},'nothing made: what the apps propose');
assert.equal(besideAction(none,talk({tool:'edit_document',state:'succeeded',docId:'d1'}),'/w',2).doc.id,'d1','one document: that document');
assert.deepEqual(besideAction(none,talk(step),'/w',0),{type:'file',workspace:'/w',path:'report.md'},'one file: that file');
assert.deepEqual(besideAction(none,[{steps:[step],images:[],summary:{workspace:'/old'}}],'/w',0),{type:'file',workspace:'/old',path:'report.md'},'in the folder the turn worked in');
assert.deepEqual(besideAction(none,talk(step,{tool:'edit_document',state:'succeeded',docId:'d1'}),'/w',0),{type:'open'},'two things: the list');
assert.deepEqual(besideAction(none,[{steps:[step],images:['/api/x.png']}],'/w',0),{type:'open'},'a picture too: the list');
assert.deepEqual(besideAction({...none,tab:'doc'},talk(step),'/w',2),{type:'open'},'something was open: it comes back');
console.log('ALL OK: output files exclude incomplete/failed writes and deduplicate completed results');
