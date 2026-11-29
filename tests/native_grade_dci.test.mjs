import test from 'node:test';import assert from 'node:assert/strict';import fs from 'node:fs';import crypto from 'node:crypto';import zlib from 'node:zlib';
import {compareDciPrimaryBodies as compare,compareDciTrackBodies as compareTrack,dciGalleryFieldsMatch as galleryFieldsMatch,inspectDciClipThumbnails as inspectThumbnails} from '../scripts/native_grade_dci.mjs';
import {fields} from '../scripts/native_grade_body.mjs';
import {createRequire} from 'node:module';
const H=new URL('./fixtures/dci-native-wire/',import.meta.url);const data=JSON.parse(fs.readFileSync(new URL('wire-components.json',H)));const samples=data.samples;
const sha=b=>crypto.createHash('sha256').update(b).digest('hex');
const component=(name,key)=>{const sample=samples[name];const hex=sample[key];assert.equal(sha(Buffer.from(hex,'hex')),sample[key+'_sha256']);return hex};
const fixture=name=>component(name,'primary_body');
const approved=fixture('approved.drx'),native=fixture('native-clean.drx'),basis={source_resolution:'4096x2160',timeline_dimensions:[1920,1080]};
function decode(hex){const b=Buffer.from(hex,'hex');return b[0]===128?b.subarray(1):zlib.zstdDecompressSync(b.subarray(1))}
function varint(value){let n=BigInt(value),a=[];do{let v=Number(n&127n);n>>=7n;a.push(v|(n?128:0))}while(n);return Buffer.from(a)}
function encode(rows){return Buffer.concat(rows.flatMap(([n,w,v])=>{const t=varint(BigInt(n)*8n+BigInt(w));if(w===0)return [t,varint(v)];const b=Buffer.from(v,'hex');return w===2?[t,varint(b.length),b]:[t,b]}))}
const one=(r,n)=>{const a=r.filter(x=>x[0]===n);assert.equal(a.length,1);return a[0]},sub=r=>fields(Buffer.from(r[2],'hex')),update=(r,v)=>{r[2]=encode(v).toString('hex')};
function change(fn){const root=fields(decode(native));fn(root);return '80'+encode(root).toString('hex')}
function nested(rows,num,index,fn){const r=rows.filter(x=>x[0]===num)[index],v=sub(r);fn(v);update(r,v)}
function rejects(hex,b=basis,a=approved){let accepted=false;try{accepted=compare(hex,a,b)}catch(error){assert.ok(error instanceof Error)}assert.equal(accepted,false)}
function at(rows,path,fn){
 if(path.length===0){fn(rows);return}
 const [num,index]=path[0];nested(rows,num,index,child=>at(child,path.slice(1),fn));
}
const Hdr=[[1,0]],Node=[...Hdr,[7,0]],Viewer=[[3,0]],Edge=[...Hdr,[8,0]],Geometry=[...Hdr,[3,0]];
const Corrector=[...Node,[9,0],[1,0]],Matrix=[...Corrector,[6,0],[2,0],[3,0],[2,0],[10,0]];
const mutate=(path,fn)=>change(root=>at(root,path,fn));
for(const name of ['native-clean.drx','native-node-ids.drx','native-endpoint-ids.drx']){
 test(name+' primary complete-wire matches with independent identity allocation',()=>assert.equal(compare(fixture(name),approved,basis),true));
}
test('no input buffer or basis mutation',()=>{
 const b=structuredClone(basis),n=native,a=approved;
 assert.equal(compare(n,a,b),true);assert.deepEqual(b,basis);assert.equal(n,native);assert.equal(a,approved);
});
test('exact source dimensions and typed basis are mandatory',()=>{
 for(const b of [null,{}, {...basis,source_resolution:'3840x2160'},{...basis,timeline_dimensions:[1920,true]},
  {...basis,extra:true},{...basis,timeline_dimensions:[1080,1920]}])rejects(native,b);
});
test('approved template cannot be replaced by a lookalike',()=>{
 const a='80'+encode([...fields(decode(approved)),[88,0,'1']]).toString('hex');rejects(native,basis,a);
});
function changeApproved(fn){const root=fields(decode(approved));fn(root);return '80'+encode(root).toString('hex')}
function renamedApproved(){return changeApproved(root=>{
 const hr=one(root,1),h=sub(hr),ids=['201','233','287'];one(h,1)[2]=ids[2];one(h,12)[2]='18446744073709551615';
 h.filter(r=>r[0]===7).forEach((r,i)=>{const n=sub(r);one(n,1)[2]=ids[i];one(n,12)[2]=String(811+i);update(r,n)});
 h.filter(r=>r[0]===8).forEach((r,i)=>{const e=sub(r);one(e,1)[2]=ids[i];one(e,3)[2]=ids[i+1];one(e,7)[2]=String(73+i);update(r,e)});
 [9,10].forEach((f,i)=>{const r=one(h,f),p=sub(r),br=one(p,3),b=sub(br),endpoint=String(901+i);
  one(p,1)[2]=endpoint;one(b,1)[2]=String(75+i);one(b,3)[2]=endpoint;one(b,4)[2]=ids[i===0?0:2];update(br,b);update(r,p)});
 update(hr,h);at(root,Viewer,v=>one(v,12)[2]='900');
})}
test('approved recipe retains all content while role IDs and unique save times vary',()=>{
 const a=renamedApproved();assert.notEqual(a,approved);
 assert.equal(compare(native,a,basis),true);
 assert.equal(compare(native,'81'+zlib.zstdCompressSync(decode(a)).toString('hex'),basis),true);
});
test('approved recipe content changes remain rejected after identity normalization',()=>{
 for(const path of [[],Hdr,Node,Viewer,Geometry])rejects(native,basis,changeApproved(r=>at(r,path,v=>v.push([99,0,'1']))));
 for(const f of [2,4,5])rejects(native,basis,changeApproved(r=>at(r,Node,v=>one(v,f)[2]='55')));
 rejects(native,basis,changeApproved(r=>at(r,Edge,v=>one(v,5)[2]='65')));
 rejects(native,basis,changeApproved(r=>at(r,Node,v=>one(v,10)[2]+='0000')));
 for(const path of [Hdr,Node,Viewer])rejects(native,basis,changeApproved(r=>at(r,path,v=>v.push([12,0,'1']))));
});
test('approved graph roles must stay unique and correctly referenced',()=>{
 rejects(native,basis,changeApproved(r=>at(r,Hdr,h=>{const nodes=h.filter(v=>v[0]===7);const first=one(sub(nodes[0]),1)[2];const second=sub(nodes[1]);one(second,1)[2]=first;update(nodes[1],second)})));
 rejects(native,basis,changeApproved(r=>at(r,Edge,v=>one(v,3)[2]='999')));
 rejects(native,basis,changeApproved(r=>at(r,Hdr,h=>{const first=one(sub(one(h,9)),1)[2];nested(h,10,0,v=>one(v,1)[2]=first)})));
});
test('DCI matrix float bits must all be exact',()=>{
 for(let i=0;i<9;i++)rejects(mutate(Matrix,m=>m[i][2]=m[i][2]==='00000000'?'01000000':'00000000'));
});
test('matrix additional field or reordered cell is content',()=>{
 rejects(mutate(Matrix,m=>m.push([50,0,'1'])));
 rejects(mutate(Matrix,m=>{[m[0],m[1]]=[m[1],m[0]]}));
});
test('matrix parameter and corrector wrappers remain byte-exact',()=>{
 rejects(mutate(Corrector,q=>q.push([55,0,'1'])));
 rejects(mutate(Corrector,q=>one(q,3)[2]='0'));
});
test('node index, labels, positions and tool bytes are content',()=>{
 for(const f of [2,4,5])rejects(mutate(Node,n=>one(n,f)[2]='55'));
 rejects(mutate(Node,n=>one(n,10)[2]+='0000'));
});
test('graph duplicate IDs and dangling reference rejected',()=>{
 rejects(mutate([...Hdr,[7,1]],n=>one(n,1)[2]='4'));
 rejects(mutate(Edge,e=>one(e,1)[2]='999'));
});
test('edge order and all ports are mandatory',()=>{
 rejects(mutate(Edge,e=>one(e,5)[2]='65'));
 rejects(mutate(Hdr,h=>{const i=h.findIndex(x=>x[0]===8);[h[i],h[i+1]]=[h[i+1],h[i]]}));
 rejects(mutate([...Hdr,[9,0]],e=>one(e,2)[2]='64'));
});
test('unknown root, header, node and viewer bytes remain different',()=>{
 for(const [p,v] of [[[],[99,2,'abcd']],[Hdr,[99,0,'1']],[Node,[99,2,'abcd']],[Viewer,[99,0,'1']]]){
  rejects(mutate(p,r=>r.push(v)));
 }
});
test('unproven extra viewer corrector stays rejected',()=>{
 rejects(mutate(Viewer,v=>{const r=one(v,9);r[2]='0a0100'+r[2]}));
});
test('non-DCI geometry and additional geometry fields rejected',()=>{
 rejects(mutate(Geometry,g=>one(g,4)[2]='3840'));
 rejects(mutate(Geometry,g=>g.push([77,0,'1'])));
});
test('duplicated save-time fields cannot be erased by normalization',()=>{
 for(const p of [Hdr,Node,Viewer])rejects(mutate(p,r=>r.push([12,0,'1'])));
});
test('only unique scalar save times may vary, including uint64 maximum',()=>{
 const n=change(r=>{at(r,Hdr,h=>one(h,12)[2]='18446744073709551615');
  at(r,Node,n=>one(n,12)[2]='2');at(r,Viewer,v=>one(v,12)[2]='3')});
 assert.equal(compare(n,approved,basis),true);
});
test('compressed, raw, malformed and oversized wire stay bounded',()=>{
 assert.equal(compare('80'+decode(native).toString('hex'),approved,basis),true);
 assert.equal(compare('81'+zlib.zstdCompressSync(decode(native)).toString('hex'),approved,basis),true);
 for(const h of ['','81ffff','8008','80'+Buffer.alloc(1024*1024+1).toString('hex'),
  '81'+zlib.zstdCompressSync(Buffer.alloc(1024*1024+1)).toString('hex')])rejects(h);
});


const track=name=>component(name,'track_body');
const approvedTrack=track('approved.drx'),nativeTrack=track('native-clean.drx');
function changeApprovedTrack(fn){const root=fields(decode(approvedTrack));fn(root);return '80'+encode(root).toString('hex')}
test('approved neutral track may have its own capture position and endpoint/save identities',()=>{
 const a=changeApprovedTrack(root=>{
  at(root,Hdr,h=>{one(h,4)[2]='123456';one(h,12)[2]='18446744073709551615';nested(h,9,0,p=>one(p,1)[2]='701');nested(h,10,0,p=>one(p,1)[2]='702')});
  at(root,Viewer,v=>one(v,12)[2]='900');
 });
 assert.equal(compareTrack(nativeTrack,a,432000,basis),true);
 assert.equal(compareTrack(nativeTrack,a,432002,basis),false);
});
test('approved track rejects content, duplicate metadata and invalid capture types',()=>{
 const changes=[r=>at(r,Geometry,g=>one(g,1)[2]='3840'),r=>at(r,Hdr,h=>h.push([99,0,'1'])),
  r=>at(r,Hdr,h=>nested(h,9,0,p=>one(p,2)[2]='80')),
  r=>at(r,Hdr,h=>one(h,4)[2]='4294967296'),r=>at(r,Hdr,h=>h.push([4,0,'0']))];
 for(const p of [Hdr,Viewer])changes.push(r=>at(r,p,v=>v.push([12,0,'1'])));
 for(const fn of changes)assert.throws(()=>compareTrack(nativeTrack,changeApprovedTrack(fn),432000,basis));
});
function mutateTrack(path,fn){const rows=fields(decode(nativeTrack));at(rows,path,fn);return '80'+encode(rows).toString('hex')}
function rejectTrack(hex,ticks=432000){let result=false;try{result=compareTrack(hex,approvedTrack,ticks,basis)}catch(e){assert.ok(e instanceof Error)}assert.equal(result,false)}
test('complete track wire matches only the independently bound capture position',()=>{
 assert.equal(compareTrack(nativeTrack,approvedTrack,432000,basis),true);
 const second=track('native-second-capture.drx');assert.equal(compareTrack(second,approvedTrack,432012,basis),true);
 rejectTrack(second,432000);rejectTrack(nativeTrack,432012);
});
test('native late-profile stale 4K track remains rejected',()=>rejectTrack(track('native-stale-4k-track.drx')));
test('track capture position requires a bounded integer',()=>{
 for(const t of [-1,true,'432000',432000.5,NaN,Infinity,2**32])rejectTrack(nativeTrack,t);
});
test('track dimensions, identity matrix, flags and unknowns are content',()=>{
 rejectTrack(mutateTrack(Geometry,g=>one(g,1)[2]='3840'));
 rejectTrack(mutateTrack(Geometry,g=>g.push([77,0,'1'])));
 rejectTrack(mutateTrack(Hdr,h=>h.push([99,0,'1'])));
 rejectTrack(mutateTrack(Viewer,v=>v.push([99,2,'abcd'])));
});
test('track duplicate capture and save-time fields remain rejected',()=>{
 rejectTrack(mutateTrack(Hdr,h=>h.push([4,0,'432000'])));
 for(const p of [Hdr,Viewer])rejectTrack(mutateTrack(p,r=>r.push([12,0,'1'])));
});
test('track only unique scalar save times may change',()=>{
 let raw=fields(decode(nativeTrack));at(raw,Hdr,h=>one(h,12)[2]='18446744073709551615');at(raw,Viewer,v=>one(v,12)[2]='2');
 assert.equal(compareTrack('80'+encode(raw).toString('hex'),approvedTrack,432000,basis),true);
});

test('empty track endpoint role IDs can vary but must stay unique and typed',()=>{
 const renamed=mutateTrack(Hdr,h=>{nested(h,9,0,p=>one(p,1)[2]='701');nested(h,10,0,p=>one(p,1)[2]='702')});
 assert.equal(compareTrack(renamed,approvedTrack,432000,basis),true);
 rejectTrack(mutateTrack(Hdr,h=>nested(h,10,0,p=>one(p,1)[2]='1')));
 rejectTrack(mutateTrack(Hdr,h=>nested(h,9,0,p=>one(p,2)[2]='80')));
 rejectTrack(mutateTrack(Hdr,h=>nested(h,9,0,p=>p.push([3,2,'0801']))));
 rejectTrack(mutateTrack(Hdr,h=>h.push([7,2,'0801'])));
});


const fieldsContext={media_fps:[60000,1001],conform_start_timecode:'00:00:00:00',conform_end_timecode:'00:00:00:11'};
const galleryFields=name=>component(name,'gallery_fields');
const require=createRequire(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/package.json',import.meta.url));
const keyed=require('./vendor/drp-format/keyed-dict.js');
const nativeFields=galleryFields('native-clean.drx');
function rejectFields(hex,context=fieldsContext){let accepted=false;try{accepted=galleryFieldsMatch(hex,context)}catch(e){assert.ok(e instanceof Error)}assert.equal(accepted,false)}
function mutateFields(fn){const parsed=keyed.decodeKeyedDict(nativeFields);fn(parsed);const hex=keyed.encodeKeyedDict(parsed).toString('hex');assert.equal(typeof hex,'string');assert.match(hex,/^(?:[a-f0-9]{2})+$/);return hex}
test('full Gallery fields match the exact source rate and conform endpoints',()=>{
 for(const name of ['native-clean.drx','native-node-ids.drx','native-endpoint-ids.drx','native-second-capture.drx']){
  assert.equal(galleryFieldsMatch(galleryFields(name),fieldsContext),true);
 }
});
test('rounded UI frame rate cannot substitute for the exact rational source rate',()=>{
 rejectFields(nativeFields,{...fieldsContext,media_fps:[5994,100]});
 for(const fps of [[true,1001],[60000,0],[60000],['60000',1001],[-60000,1001]]){
  rejectFields(nativeFields,{...fieldsContext,media_fps:fps});
 }
});
test('both source conform clock endpoints must be bound',()=>{
 rejectFields(nativeFields,{...fieldsContext,conform_start_timecode:'00:00:00:01'});
 rejectFields(nativeFields,{...fieldsContext,conform_end_timecode:'00:00:00:12'});
 rejectFields(nativeFields,{...fieldsContext,conform_end_timecode:'00:00:00:60'});
});
test('a nonzero native media origin must be present exactly once and independently bound',()=>{
 const observed=mutateFields(p=>{
  p.entries[2].value='10:00:00:00';
  p.entries[3].value='10:00:00:21';
  p.entries.unshift({key:'MediaStartTC',type:10,subType:0,value:'10:00:00:00'});
  p.count++;
 });
 const context={...fieldsContext,media_start_timecode:'10:00:00:00',
  conform_start_timecode:'10:00:00:00',conform_end_timecode:'10:00:00:21'};
 assert.equal(galleryFieldsMatch(observed,context),true);
 rejectFields(observed,{...context,media_start_timecode:'09:00:00:00'});
 rejectFields(observed,{...fieldsContext,conform_start_timecode:'10:00:00:00',
  conform_end_timecode:'10:00:00:21'});
 const duplicate=keyed.decodeKeyedDict(observed);
 duplicate.entries.push(duplicate.entries[0]);
 duplicate.count++;
 rejectFields(keyed.encodeKeyedDict(duplicate),context);
});
test('unknown, repeated, reordered or changed Gallery keyed fields remain rejected',()=>{
 rejectFields(mutateFields(p=>{p.entries.push({key:'Unknown',type:2,subType:0,value:1});p.count++}));
 rejectFields(mutateFields(p=>p.entries[1].key='MediaFrameRate'));
 rejectFields(mutateFields(p=>{[p.entries[0],p.entries[1]]=[p.entries[1],p.entries[0]]}));
 rejectFields(mutateFields(p=>p.entries[1].value=2));
 rejectFields(mutateFields(p=>p.entries[1].subType=1));
});
test('Gallery field payload must be bounded and completely encoded',()=>{
 for(const value of ['',nativeFields+'0000','ff',nativeFields.slice(0,-2),'00'.repeat(16385)])rejectFields(value);
 rejectFields(nativeFields,{...fieldsContext,extra:true});
});

test('component fixtures contain no native Gallery XML or embedded image payloads',()=>{
 assert.equal(data.format,'dci-wire-component-fixtures-1');assert.equal(data.contains_media,false);
 assert.deepEqual(fs.readdirSync(H),['wire-components.json']);
 for(const sample of Object.values(samples)){
  assert.deepEqual(Object.keys(sample).sort(),['gallery_fields','gallery_fields_sha256','original_bytes','original_drx_sha256','primary_body','primary_body_sha256','source_evidence_path','track_body','track_body_sha256']);
  assert.match(sample.original_drx_sha256,/^[a-f0-9]{64}$/);
  assert.ok(sample.source_evidence_path.startsWith('work/'));
 }
});

test('real mixed source59.94 timeline30 export binds native record-frame ticks and exact source rate',()=>{
 const ticks=108003*2;
 assert.equal(compareTrack(track('native-clock30.drx'),approvedTrack,ticks,basis),true);
 rejectTrack(track('native-clock30.drx'),108003*4);
 const context={media_fps:[60000,1001],conform_start_timecode:'00:00:00:00',conform_end_timecode:'00:00:00:21'};
 assert.equal(galleryFieldsMatch(galleryFields('native-clock30.drx'),context),true);
 rejectFields(galleryFields('native-clock30.drx'),{...context,conform_end_timecode:'00:00:00:23'});
 assert.equal(Math.floor((12-1)*(60000/1001)/30),21);
 assert.equal(Math.floor(3*(60000/1001)/30),5);
});


// Deliberately not a complete JPEG: this layer verifies wire structure only.
// The Python preview validator must reject it before full-file acceptance.
const previewMarker='ffd8ffe00010ffd9';
function previewWire(ids,fn=()=>{}){
 const records=ids.map(n=>[1,2,encode([[1,0,String(n*2)],[2,2,encode([[1,0,'184'],[2,0,'92'],[3,0,'1'],[4,2,previewMarker]]).toString('hex')]]).toString('hex')]);
 fn(records);return encode(records).toString('hex');
}
function rejectPreviews(hex){assert.throws(()=>inspectThumbnails(hex,native))}
test('preview roles bind by twice the node ID and retain actual record order',()=>{
 const hex=previewWire([6,4,5]),r=inspectThumbnails(hex,native);
 assert.deepEqual(r.records.map(x=>x.node_id),['6','4','5']);assert.deepEqual(r.records.map(x=>x.preview_id),['12','8','10']);
 assert.equal(r.schema_verified,true);assert.equal(r.unknown_fields_ignored,false);assert.equal(r.picture_approved,false);
 assert.ok(r.records.every(x=>x.jpeg_format_verified===false));
});
test('preview duplicate, missing, unknown and incorrect identity mapping rejected',()=>{
 for(const ids of [[4,4,5],[4,5],[4,5,99]])rejectPreviews(previewWire(ids));
 rejectPreviews(previewWire([4,5,6],rows=>nested(rows,1,0,r=>one(r,1)[2]='4')));
});
test('preview wrappers, flags, dimensions, repeated fields and opaque additions remain strict',()=>{
 for(const mutate of [r=>r.push([99,0,'1']),r=>r.push([1,0,'8']),r=>nested(r,2,0,t=>one(t,1)[2]='185'),
  r=>nested(r,2,0,t=>one(t,3)[2]='2'),r=>nested(r,2,0,t=>t.push([99,0,'1']))]){
  rejectPreviews(previewWire([4,5,6],rows=>nested(rows,1,0,mutate)));
 }
});
test('preview container and JPEG marker payloads stay bounded',()=>{
 rejectPreviews('');rejectPreviews('00'.repeat(1024*1024+1));
 rejectPreviews(previewWire([4,5,6],rows=>nested(rows,1,0,r=>nested(r,2,0,t=>one(t,4)[2]='01020304'))));
});
