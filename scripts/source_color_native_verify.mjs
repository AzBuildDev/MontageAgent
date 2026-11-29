/** Fixed local DRX inspection; no Resolve calls or caller-authored grade mappings. */
import fs from 'node:fs/promises';
import crypto from 'node:crypto';
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import {sanitizeIdentity,validateNode,fields} from './source_color_template.mjs';
const require=createRequire(import.meta.url);
const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
const hash=b=>crypto.createHash('sha256').update(b).digest('hex');
const {decompress}=require('../vendor/davinci-resolve-mcp/node_modules/fzstd');
// Only these native export bookkeeping fields vary across repeated exports.
// Keep the entire remaining protobuf, including unknown corrections, in the hash.
const volatilePaths=[[[1,7,12],[1,12],[4]],[[1,12],[3,12]]];
export function neutralBodyDigests(content,recordFrame){
 assert.ok(Number.isSafeInteger(recordFrame)&&recordFrame>=0&&recordFrame<=Number.MAX_SAFE_INTEGER/2);
 const bodies=[...content.matchAll(/<Body>([\s\S]*?)<\/Body>/g)];assert.equal(bodies.length,2);
 return bodies.map((m,index)=>{
  const hex=m[1].replace(/\s/g,'');assert.match(hex,/^(?:[0-9a-fA-F]{2})+$/);
  const encoded=Buffer.from(hex,'hex');assert.ok(encoded[0]===0x80||encoded[0]===0x81);
  const raw=encoded[0]===0x80?encoded.subarray(1):Buffer.from(decompress(encoded.subarray(1)));
  assert.ok(raw.length<=16384);
  function canonical(buffer,paths,prefix=[]){
   const rows=fields(buffer);
   for(const path of paths)assert.equal(rows.filter(r=>r.field===path[0]).length,1,'ambiguous native bookkeeping field');
   return rows.map(row=>{
    const full=[...prefix,row.field];
    if(index===1&&full.join('.')==='1.4'){
     assert.equal(row.wire,0);assert.equal(row.value,recordFrame*2,'native export capture frame changed');
     return [row.field,row.wire,'bound-capture-frame'];
    }
    const sub=paths.filter(p=>p[0]===row.field).map(p=>p.slice(1));
    if(sub.some(p=>p.length===0)){assert.equal(sub.length,1);assert.equal(row.wire,0);return [row.field,row.wire,'native-export-bookkeeping'];}
    if(sub.length){assert.equal(row.wire,2);return [row.field,row.wire,canonical(row.value,sub,full)];}
    return [row.field,row.wire,Buffer.isBuffer(row.value)?row.value.toString('hex'):row.value];
   });
  }
  return hash(JSON.stringify(canonical(raw,volatilePaths[index])));
 });
}
async function read(p){const s=await fs.lstat(p);assert.ok(s.isFile()&&!s.isSymbolicLink()&&s.size<=128*1024);return fs.readFile(p,'utf8');}
// Resolve assigns fresh node/endpoint identities after native ResetAllGrades.
// Bind every definition and reference by graph role before comparing the full
// structure. Unknown fields, wires, values and ordering remain in the digest.
// Node F2 is not an identity: the two observed neutral representations below
// remain separate complete structural expectations.
function rawBodies(xml){
 const bodies=[...xml.matchAll(/<Body>([\s\S]*?)<\/Body>/g)];assert.equal(bodies.length,2);
 return bodies.map(m=>{const hex=m[1].replace(/\s/g,'');assert.match(hex,/^(?:[a-fA-F0-9]{2})+$/);
  const encoded=Buffer.from(hex,'hex');assert.ok([128,129].includes(encoded[0]));
  const raw=encoded[0]===128?encoded.subarray(1):Buffer.from(decompress(encoded.subarray(1)));
  assert.ok(raw.length<=16384);return raw;});
}
function rowAt(buffer,path){
 let row,base=0;
 for(let i=0;i<path.length;i++){
  const matches=fields(buffer).filter(r=>r.field===path[i]);assert.equal(matches.length,1,'ambiguous/missing path '+path.join('.'));
  row=matches[0];if(i<path.length-1){assert.equal(row.wire,2);base+=row.begin;buffer=row.value;}
 }
 return {...row,absoluteBegin:base+row.begin,absoluteEnd:base+row.end};
}
function integerAt(buffer,path){const row=rowAt(buffer,path);assert.equal(row.wire,0);return row.value;}
const childPaths=[new Set(['1','1.7','1.9','1.10','1.9.3','1.10.3']),new Set(['1','3','1.9','1.10'])];
const identityPaths=[{
 N:['1.1','1.7.1','1.9.3.4','1.10.3.4'],
 I:['1.9.1','1.9.3.1','1.9.3.3'],
 O:['1.10.1','1.10.3.1','1.10.3.3'],
},{}];
const volatile=[new Set(['1.7.12','1.12','4']),new Set(['1.12','3.12'])];

function neutralGraphCanonical(xml,captureFrame){
 assert.ok(Number.isSafeInteger(captureFrame)&&captureFrame>=0&&captureFrame<=Number.MAX_SAFE_INTEGER/2);
 const bodies=rawBodies(xml),bindings=[];
 const rootShape=fields(bodies[0]).map(r=>r.field).join(',');
 assert.ok(['1,4','1,3'].includes(rootShape),'unknown neutral root structure');
 const retainedRoot=rootShape==='1,3';
 const trees=bodies.map((raw,index)=>{
  const pathRoles=new Map(),values={};
  for(const [role,paths] of Object.entries(identityPaths[index])){
   const ids=paths.map(path=>integerAt(raw,path.split('.').map(Number)));
   assert.ok(ids.every(id=>Number.isSafeInteger(id)&&id>0&&id<0xffffffff),'invalid identity '+role);
   assert.ok(ids.every(id=>id===ids[0]),'inconsistent role references '+role);
   values[role]=ids[0];for(const path of paths)pathRoles.set(path,role);
  }
  if(index===0)assert.notEqual(values.I,values.O,'input/output alias');
  bindings.push(values);
  const nativeVolatile=index===0&&retainedRoot ? new Set(['1.7.12','1.12','3.12']) : volatile[index];
  for(const path of nativeVolatile)assert.equal(rowAt(raw,path.split('.').map(Number)).wire,0,'bookkeeping wire');
  if(index===1)assert.equal(integerAt(raw,[1,4]),captureFrame*2,'native export capture frame changed');
  function walk(buffer,prefix=''){
   const rows=fields(buffer),seen=new Set();
   return rows.map(row=>{
    const path=prefix+row.field;assert.ok(!seen.has(row.field),'duplicate field '+path);seen.add(row.field);
    if(pathRoles.has(path)){assert.equal(row.wire,0);return [row.field,row.wire,{role:pathRoles.get(path)}];}
    if(nativeVolatile.has(path))return [row.field,row.wire,{bookkeeping:true}];
    if(index===1&&path==='1.4')return [row.field,row.wire,{capture:true}];
    if(childPaths[index].has(path)||(index===0&&retainedRoot&&path==='3')){assert.equal(row.wire,2);return [row.field,row.wire,walk(row.value,path+'.')];}
    return [row.field,row.wire,Buffer.isBuffer(row.value)?{hex:row.value.toString('hex')}:row.value];
   });
  }
  return walk(raw);
 });
 const nodeIndex=integerAt(bodies[0],[1,7,2]);
 return {trees,bindings,nodeIndex,retainedRoot};
}
export function neutralGraphDigests(content,recordFrame){
 const value=neutralGraphCanonical(content,recordFrame);
 assert.ok([1,0xffffffff].includes(value.nodeIndex),'unknown neutral node index representation');
 return {bodies:value.trees.map(tree=>hash(JSON.stringify(tree))),nodeIndex:value.nodeIndex,retainedRoot:value.retainedRoot};
}
export async function verifyNeutral(content,recordFrame){
 const p=await parseDRXContent(content);assert.equal(p.nodes.length,1);const n=p.nodes[0];
 assert.equal(n.enabled,true);assert.equal(n.keyframed,false);assert.deepEqual(n.correctors,[]);
 assert.deepEqual(n.params,{lift:{r:0,g:0,b:0,master:0},gamma:{r:0,g:0,b:0,master:0},gain:{r:1,g:1,b:1,master:1},offset:{r:0,g:0,b:0},saturation:50,contrast:1,pivot:.435});
 assert.deepEqual(n.ofxTools||[],[]);assert.deepEqual(p.connections,[]);
 // Expected structures come from the existing verified native fixture. The
 // reset representation differs only at the explicitly retained node F2.
 const {bodies,nodeIndex,retainedRoot}=neutralGraphDigests(content,recordFrame);
 // The retained-root representation is the complete native control export:
 // F3 has no explicit corrector blocks, and its F9/F10 bytes stay fixed in
 // this digest. Never treat F3 as ignorable layout: sizing lives there too.
 const expected=retainedRoot
  ?(nodeIndex===1?'f61fe3a3e1f0ba6c70a692c585c4828e429ad92729448c6d63cff534b4770067'
    :'a0fc77aa0a665f3f83471046ee8d968ea951b6104256cd1595ae4de65fe48f7a')
  :(nodeIndex===1?'0c6bdb9f9def88654ab91278cec95016bb4ae51a251c393f4dc8af8373f8e15c'
    :'a73961b362b89bf65b2d552db23ad6e0cf78fc5c65145457a9cbc8f5b0692fe3');
 // Fresh pre-grade DJI exports have two further observed neutral graphs.
 // Body0.F1.F3.F4/F5 distinguish their storage geometry from 3840x2160.
 // The portrait source is reported 3384x6016 by the media probe, but Resolve
 // stores 6016x3384 in this graph. Keep the entire sizing container bound.
 const observedOriginal=!retainedRoot&&nodeIndex===1&&[
  'd0a83e8029b604dc00227b46c0d21184e6b049dfd4d308c82d6ffacc4ea21eef', // 4096x2160
  'b6d8a5f4eb6965dc462f5fcff879f8e10eda991be631a3b07a920f59ec0fb6dc', // 6016x3384
 ].includes(bodies[0]);
 // Resolve retains the 6016x3384 native sizing container when the verified
 // neutral DJI grade is restored into a new local version. Bind the complete
 // observed graph rather than treating its geometry as volatile metadata.
 const observedRestored=retainedRoot&&nodeIndex===1&&
  bodies[0]==='0bd3ef130c9fd69ce51d5d77db3d9330ea7b8113bcd20a72af96893968e18887';
 assert.ok(bodies[0]===expected||observedOriginal||observedRestored,'unknown neutral node structure');
 // Track endpoints have no independent cross-references proving arbitrary
 // identity changes. Retain their exact two previously observed bodies.
 assert.ok(['424b0b1c3eb1e8b74013e3b18bfd10e12aeea6e0c1c287ce98306c88b41f41d8',
  '55af971503d8cb43089139805acaaf368f06eb46f3bd4dc2f11b990f4b595852'].includes(bodies[1]),'unknown neutral track graph');
 assert.ok(!/<(?:LUT|Lut|DCTL)\b/.test(content));
 return {neutral_native_body_verified:true};
}
export async function verifyRoundtrip(template,actual,profile){
 const expected=await parseDRXContent(template), found=await parseDRXContent(actual);
 const node=validateNode(expected,profile);assert.equal(found.nodes.length,1);
 const n=found.nodes[0];assert.equal(n.enabled,true);assert.equal(n.keyframed,false);
 assert.deepEqual(n.ofxTools,node.ofxTools);
 const ids=[...actual.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)];assert.equal(ids.length,1);
 const normalized=sanitizeIdentity(n._rawToolList,ids[0][1]);
 assert.deepEqual(normalized.raw,node._rawToolList,'native OFX nonidentity bytes changed');
 return {native_tool_bytes_verified:true,parameter_container_sha256:normalized.parameter_container_sha256,template_sha256:hash(Buffer.from(template)),export_drx_sha256:hash(Buffer.from(actual))};
}
// A mixed-source look must preserve the exact registered CST tool bytes in
// its first node. The Python caller separately validates all three nodes and
// serial edges, and compares the complete parsed native grade to its template.
function verifyLookGraph(found,node,authored){
 assert.equal(found.nodes.length,3);
 const idsGraph=found.nodes.map(n=>n.id);
 assert.ok(idsGraph.every(Number.isSafeInteger));assert.equal(new Set(idsGraph).size,3);
 assert.deepEqual(found.connections.map(e=>[e.from,e.to,e.sourcePort,e.targetPort]).sort(),
   [[idsGraph[0],idsGraph[1],64,64],[idsGraph[1],idsGraph[2],64,64]].sort());
 for(let i=1;i<3;i++){
  const look=found.nodes[i];assert.equal(look.enabled,true);assert.equal(look.keyframed,false);
  assert.deepEqual(look.ofxTools||[],[]);
  for(const field of ['customCurves','hslCurves','powerWindow','qualifier'])assert.ok(look[field]==null);
  const control=i===1?'gain':'offset',value=Math.fround(i===1?1.025:-.008);
  for(const channel of ['r','g','b'])assert.equal(look.params[control][channel],value);
  if(authored){
   const params=structuredClone(node.params);
   for(const channel of ['r','g','b'])params[control][channel]=value;
   assert.deepEqual(look.params,params,'unexpected authored look correction');
   const first=i===1?100663325:100663421;
   assert.deepEqual(look.correctors,[
    {type:1,typeName:'Primary',enabled:true,parameters:['r','g','b'].map((c,j)=>({id:first+j,value,name:control+'.'+c}))},
    {type:2,typeName:'Qualifier',enabled:true,parameters:[{id:2284847105,value:{_fields:[{fieldNum:2,wireType:0,value:0,rawValue:0,pos:0}],F2:0},name:'qualifier.mode'}]}
   ]);
  }
 }
}
export async function verifyNaturalAuthored(template,actual){
 const expected=await parseDRXContent(template), found=await parseDRXContent(actual);
 assert.equal(expected.nodes.length,1);
 const base=expected.nodes[0];assert.deepEqual(base.ofxTools||[],[]);
 assert.deepEqual(found.nodes[0].ofxTools||[],[]);
 assert.deepEqual(found.nodes[0].params,base.params);
 assert.deepEqual(found.nodes[0].correctors,base.correctors);
 verifyLookGraph(found,base,true);
 return {natural_authored_controls_verified:true};
}
// Resolve binds a composite OFX instance to its current node ID, which may
// differ from the anonymous single-CST fixture's instance 1. Canonicalize only
// that exact version-and-node-bound string; preserve every other field byte.
export function compositeIdentity(raw,version,nodeId){
 assert.match(version,/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
 assert.ok(Number.isSafeInteger(nodeId)&&nodeId>0);
 const entries=fields(raw),seen=new Set();let container;
 function single(rows,field,wire){const matches=rows.filter(r=>r.field===field&&r.wire===wire);assert.equal(matches.length,1);return matches[0];}
 function opaque(r){return [r.field,r.wire,Buffer.isBuffer(r.value)?r.value.toString('hex'):r.value];}
 const canonical=entries.map(entry=>{
  assert.equal(entry.field,1);assert.equal(entry.wire,2);
  const nested=fields(entry.value),marker=single(nested,1,0).value;
  assert.ok([0xc0000001,0xc0000049,0xc000005e,0xc0000063,0xc0000087,0xc00000d2].includes(marker));
  assert.ok(!seen.has(marker));seen.add(marker);
  if(marker===0xc0000087){
   const wrapper=single(nested,2,2);container=single(fields(wrapper.value),21,2).value;
  }
  if(marker!==0xc000005e)return opaque(entry);
  const instance=single(nested,2,2),text=single(fields(instance.value),5,2);
  assert.equal(text.value.toString('utf8'),`OfxImageEffectContextFilter_${version}_${nodeId}`,'composite instance must bind the exact version and node');
  return [entry.field,entry.wire,nested.map(r=>r===instance
   ?[r.field,r.wire,fields(r.value).map(t=>t.field===5&&t.wire===2?[t.field,t.wire,'bound-version-and-node']:opaque(t))]
   :opaque(r))];
 });
 assert.equal(seen.size,6);assert.ok(container);
 return {canonical,parameter_container_sha256:hash(container)};
}
export async function verifyCompositeCST(template,actual,profile,authored=false){
 const expected=await parseDRXContent(template), found=await parseDRXContent(actual);
 const node=validateNode(expected,profile);assert.equal(found.nodes.length,3);
 verifyLookGraph(found,node,authored);
 const n=found.nodes[0];assert.equal(n.enabled,true);assert.equal(n.keyframed,false);
 assert.deepEqual(n.ofxTools,node.ofxTools);
 const ids=[...actual.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)];assert.equal(ids.length,1);
 let normalized;
 if(authored){
  assert.deepEqual(n._rawToolList,node._rawToolList,'authored CST bytes changed');
  normalized={};
 }else{
  const templateIds=[...template.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)];assert.equal(templateIds.length,1);
  const approved=compositeIdentity(node._rawToolList,templateIds[0][1],1);
  normalized=compositeIdentity(n._rawToolList,ids[0][1],n.id);
  assert.deepEqual(normalized.canonical,approved.canonical,'composite CST nonidentity fields changed');
 }
 return {native_tool_bytes_verified:true,parameter_container_sha256:normalized.parameter_container_sha256,
         template_sha256:hash(Buffer.from(template)),export_drx_sha256:hash(Buffer.from(actual))};
}
if(process.argv[1] && await fs.realpath(process.argv[1]).catch(()=>null)===await fs.realpath(fileURLToPath(import.meta.url))){
 try {const [mode,...a]=process.argv.slice(2);let result;
  if(mode==='describe'&&a.length===1){const parsed=await parseDRXContent(await read(a[0]));assert.ok(parsed.nodes.length>=1&&parsed.nodes.length<=64);result={nodes:parsed.nodes.length};}
  else if(mode==='neutral'&&a.length===2&&/^(0|[1-9][0-9]*)$/.test(a[1]))result=await verifyNeutral(await read(a[0]),Number(a[1]));
  else if(mode==='natural-authored'&&a.length===2)result=await verifyNaturalAuthored(await read(a[0]),await read(a[1]));
  else if(mode==='composite-authored'&&a.length===3)result=await verifyCompositeCST(await read(a[0]),await read(a[1]),a[2],true);
  else if(mode==='composite-cst'&&a.length===3)result=await verifyCompositeCST(await read(a[0]),await read(a[1]),a[2]);
  else if(mode==='roundtrip'&&a.length===3)result=await verifyRoundtrip(await read(a[0]),await read(a[1]),a[2]);
  else throw Error('unsupported fixed native verification operation');
  process.stdout.write(JSON.stringify(result)+'\n');
 }catch(e){process.stderr.write('Native source color verification failed: '+String(e.message).slice(0,400)+'\n');process.exitCode=1;}
}
