// Complete primary-grade wire comparison for the pinned natural SDR DCI recipe.
// The caller must separately verify original DRX/XML, stage and live source basis.
// This module grants neither write authority nor picture approval.
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import zlib from 'node:zlib';
import {createRequire} from 'node:module';
import fs from 'node:fs';
import {fileURLToPath} from 'node:url';
import {fields,canonicalPayload} from './native_grade_body.mjs';

function varint(value){
 let n=BigInt(value);assert.ok(n>=0n&&n<=0xffffffffffffffffn);const bytes=[];
 do{const low=Number(n&127n);n>>=7n;bytes.push(low|(n?128:0));}while(n);return Buffer.from(bytes);
}
function encode(rows){return Buffer.concat(rows.flatMap(([n,w,v])=>{
 const tag=varint(BigInt(n)*8n+BigInt(w));if(w===0)return [tag,varint(v)];
 const b=Buffer.from(v,'hex');return w===2?[tag,varint(b.length),b]:[tag,b];
}));}
function checked(bytes){assert.ok(Buffer.isBuffer(bytes)&&bytes.length<=1024*1024);
 const rows=fields(bytes);assert.ok(encode(rows).equals(bytes),'noncanonical native wire');return rows;
}
function decoded(hex){assert.equal(typeof hex,'string');assert.ok(hex.length<=2*1024*1024+2);
 assert.match(hex,/^(80|81)(?:[a-fA-F0-9]{2})+$/);const b=Buffer.from(hex,'hex');
 const raw=b[0]===128?b.subarray(1):zlib.zstdDecompressSync(b.subarray(1),{maxOutputLength:1024*1024});checked(raw);return raw;
}

const exact=(rows,n,wire)=>{const a=rows.filter(r=>r[0]===n);assert.equal(a.length,1,'ambiguous graph field');assert.equal(a[0][1],wire,'wrong graph wire');return a[0]};
const nested=r=>{assert.equal(r[1],2);return checked(Buffer.from(r[2],'hex'))};
const scalar=(rows,n)=>{const r=exact(rows,n,0);assert.ok(BigInt(r[2])>=0n&&BigInt(r[2])<=0xffffffffn);return r};
const id=(rows,n)=>{const r=scalar(rows,n);assert.notEqual(r[2],'0','zero identity');return r};
const time=rows=>exact(rows,12,0);
const update=(row,children)=>{row[2]=encode(children).toString('hex')};
function canonicalGraphIdentityBytes(raw){
 const root=checked(raw);const hr=exact(root,1,2),header=nested(hr);time(header);
 const nr=header.filter(r=>r[0]===7);assert.equal(nr.length,3,'three-node contract');const nodes=nr.map(nested);const ids=nodes.map(n=>id(n,1)[2]);assert.equal(new Set(ids).size,3,'duplicate node definitions');
 nodes.forEach(n=>{scalar(n,2);time(n)});assert.equal(id(header,1)[2],ids[2],'last-node header reference');
 const er=header.filter(r=>r[0]===8);assert.equal(er.length,2);const edges=er.map(nested);
 const edgeIds=[];
 edges.forEach((e,i)=>{assert.equal(id(e,1)[2],ids[i],'ordered edge source');assert.equal(id(e,3)[2],ids[i+1],'ordered edge target');assert.equal(scalar(e,5)[2],'64');assert.equal(scalar(e,6)[2],'64');edgeIds.push(id(e,7)[2])});
 const endpointRows=[9,10].map(n=>exact(header,n,2)),endpoints=endpointRows.map(nested);const endpointIds=endpoints.map(e=>id(e,1)[2]);assert.equal(new Set(endpointIds).size,2,'duplicate endpoint definitions');
 const boundaryRows=endpoints.map(e=>exact(e,3,2)),boundaries=boundaryRows.map(nested);
 endpoints.forEach((e,i)=>{assert.equal(scalar(e,2)[2],i===0?'80':'64');const b=boundaries[i];assert.equal(scalar(b,2)[2],'64');assert.equal(id(b,3)[2],endpointIds[i],'endpoint reference');assert.equal(id(b,4)[2],ids[i===0?0:2],'boundary node reference');edgeIds.push(id(b,1)[2])});
 assert.equal(new Set(edgeIds).size,4,'duplicate connection definitions');
 // Namespaces remain separate; numeric collisions between roles are allowed.
 id(header,1)[2]='3';nodes.forEach((n,i)=>{id(n,1)[2]=String(i+1);update(nr[i],n)});
 edges.forEach((e,i)=>{id(e,1)[2]=String(i+1);id(e,3)[2]=String(i+2);id(e,7)[2]=String(i+1);update(er[i],e)});
 endpoints.forEach((e,i)=>{id(e,1)[2]=String(i+1);const b=boundaries[i];id(b,1)[2]=String(i+3);id(b,3)[2]=String(i+1);id(b,4)[2]=i===0?'1':'3';update(boundaryRows[i],b);update(endpointRows[i],e)});
 update(hr,header);return encode(root);
}


// Recipe pins cover all content after the same independently established
// role-ID/save-time normalization used for the native comparison. They are
// not pins of a particular export, and never waive tools or unknown bytes.
const APPROVED_PRIMARY_CONTENT_SHA256='a35a5d70babca679b3c56bc7f5472941cd810afb2b8a557cd9434debf870390d';
function approvedPrimaryFingerprint(raw){
 const root=checked(raw);time(nested(exact(root,3,2)));
 const content=canonicalPayload(canonicalGraphIdentityBytes(raw));
 return crypto.createHash('sha256').update(JSON.stringify(content)).digest('hex');
}
const MATRIX_TYPES=[[2,2284847153],[3,2289041438],[4,2286944272],[5,2293235730],[6,2295332884],[18,2297430029]];
const scalarRow=(n,v)=>[n,0,String(v)];
const messageRow=(n,r)=>[n,2,encode(r).toString('hex')];
function defaultMatrixParameter(parameter){
 const values=[1,0,0,0,0.9375,0,0,0,1];
 const cells=values.map((v,i)=>{const b=Buffer.alloc(4);b.writeFloatLE(v);return [i+1,5,b.toString('hex')]});
 return messageRow(3,[scalarRow(1,parameter),messageRow(2,[messageRow(10,cells)])]);
}
function defaultCorrector(type,parameter){return messageRow(1,[scalarRow(1,type),scalarRow(3,1),messageRow(6,[messageRow(2,[scalarRow(1,1),defaultMatrixParameter(parameter)])])])}
function expectedDciPayload(approved){
 // This is a forward transform of the immutable approved recipe. No native
 // parameter, corrector wrapper or unknown byte is removed or rewritten.
 const root=checked(approved),hr=exact(root,1,2),h=nested(hr),gr=exact(h,3,2),g=nested(gr);
 scalar(g,4)[2]='4096';scalar(g,5)[2]='2160';
 const identity=Buffer.alloc(36);[1,0,0,0,1,0,0,0,1].forEach((v,i)=>identity.writeFloatLE(v,i*4));
 assert.equal(g.filter(r=>r[0]===15).length,0);g.push([15,2,identity.toString('hex')]);update(gr,g);
 h.filter(r=>r[0]===7).forEach((nr,index)=>{
  const n=nested(nr);let cr=n.find(r=>r[0]===9),correctors;
  if(index===0){assert.equal(cr,undefined);cr=[9,2,''];n.splice(n.findIndex(r=>r[0]===10),0,cr);correctors=[...MATRIX_TYPES.map(([t,p])=>defaultCorrector(t,p)),[2,2,'0304050612']];}
  else{
   correctors=nested(cr);const qualifier=correctors.filter(r=>r[0]===1).find(r=>scalar(nested(r),1)[2]==='2');
   const q=nested(qualifier),wr=exact(q,6,2),w=nested(wr),pr=exact(w,2,2),params=nested(pr);
   params.push(defaultMatrixParameter(MATRIX_TYPES[0][1]));update(pr,params);update(wr,w);update(qualifier,q);
   const pos=correctors.findIndex(r=>r[0]===2);assert.ok(pos>=0);correctors.splice(pos,0,...MATRIX_TYPES.slice(1).map(([t,p])=>defaultCorrector(t,p)));
  }
  update(cr,correctors);update(nr,n);
 });
 const vr=exact(root,3,2),v=nested(vr),tools=exact(v,9,2);assert.equal(tools[2],'');tools[2]='120106';update(vr,v);update(hr,h);return encode(root);
}

export function compareDciPrimaryBodies(nativeHex,approvedHex,basis){
 assert.deepEqual(basis,{source_resolution:'4096x2160',timeline_dimensions:[1920,1080]},'unverified DCI source/timeline basis');
 const approved=decoded(approvedHex);assert.equal(approvedPrimaryFingerprint(approved),APPROVED_PRIMARY_CONTENT_SHA256,'unsupported approved recipe');
 const native=decoded(nativeHex);const r=checked(native);time(nested(exact(r,3,2)));
 const expected=canonicalPayload(canonicalGraphIdentityBytes(expectedDciPayload(approved)));
 const observed=canonicalPayload(canonicalGraphIdentityBytes(native));
 return JSON.stringify(observed)===JSON.stringify(expected);
}


function canonicalNeutralTrackIdentity(raw){
 const root=checked(raw),hr=exact(root,1,2),h=nested(hr);
 assert.equal(scalar(h,1)[2],'4294967295');assert.equal(scalar(h,2)[2],'1');
 assert.equal(h.filter(r=>r[0]===7||r[0]===8).length,0,'track must have no grading graph');
 const rows=[9,10].map(n=>exact(h,n,2)),ports=rows.map(nested);
 const identities=ports.map(p=>id(p,1)[2]);assert.equal(new Set(identities).size,2);
 ports.forEach((p,index)=>{
  assert.equal(scalar(p,2)[2],'64');
  // An empty track has endpoint definitions only, never connection references.
  // Additional bytes remain in the final full-content comparison.
  assert.equal(p.filter(r=>r[0]===3).length,0);
  id(p,1)[2]=String(index+1);update(rows[index],p);
 });
 update(hr,h);return encode(root);
}

const APPROVED_TRACK_CONTENT_SHA256='7410b2ed75a5eef9df89c0510779d8daf5a6fa02ad91a306bb31cb7896606287';
function approvedTrackFingerprint(raw){
 const root=checked(raw),hr=exact(root,1,2),h=nested(hr);
 time(h);time(nested(exact(root,3,2)));
 // The approved neutral track was captured before the grade. Its position is
 // not the later native export position, which is bound separately below.
 scalar(h,4)[2]='0';update(hr,h);
 const content=canonicalPayload(canonicalNeutralTrackIdentity(encode(root)));
 return crypto.createHash('sha256').update(JSON.stringify(content)).digest('hex');
}
export function compareDciTrackBodies(nativeHex,approvedHex,expectedCaptureTicks,basis){
 // The caller derives this position from its independently verified capture
 // context. Never pass the value read from the untrusted Gallery Body itself.
 assert.deepEqual(basis,{source_resolution:'4096x2160',timeline_dimensions:[1920,1080]});
 assert.ok(Number.isSafeInteger(expectedCaptureTicks)&&expectedCaptureTicks>=0&&expectedCaptureTicks<=0xffffffff,'unverified capture position');
 const approved=decoded(approvedHex);
 assert.equal(approvedTrackFingerprint(approved),APPROVED_TRACK_CONTENT_SHA256,'unsupported approved track recipe');
 const expected=checked(approved),hr=exact(expected,1,2),h=nested(hr);
 scalar(h,4)[2]=String(expectedCaptureTicks);update(hr,h);
 const observed=decoded(nativeHex),root=checked(observed),header=nested(exact(root,1,2));
 scalar(header,4);time(header);time(nested(exact(root,3,2)));
 // No dimensions, matrices, tools, order or unknown bytes are waived here.
 return JSON.stringify(canonicalPayload(canonicalNeutralTrackIdentity(observed)))===JSON.stringify(canonicalPayload(canonicalNeutralTrackIdentity(encode(expected))));
}


export function dciGalleryFieldsMatch(hex,context){
 assert.equal(typeof hex,'string');assert.ok(hex.length<=32768);assert.match(hex,/^(?:[a-fA-F0-9]{2})+$/);
 const hasOrigin=Object.hasOwn(context,'media_start_timecode');
 const clockKeys=['conform_end_timecode','conform_start_timecode'];
 if(hasOrigin)clockKeys.push('media_start_timecode');
 assert.deepEqual(Object.keys(context).sort(),[...clockKeys,'media_fps'].sort());
 const fps=context.media_fps;assert.ok(Array.isArray(fps)&&fps.length===2&&fps.every(n=>Number.isSafeInteger(n)&&n>0&&n<=1000000));
 const rate=fps[0]/fps[1];assert.ok(rate>=1&&rate<=240);
 for(const key of clockKeys){
  assert.equal(typeof context[key],'string');const m=context[key].match(/^(\d{2}):([0-5]\d):([0-5]\d)[:;](\d{2,3})$/);
  assert.ok(m&&Number(m[4])<Math.round(rate),'unsupported source clock');
 }
 const require=createRequire(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/package.json',import.meta.url));
 const codec=require('./vendor/drp-format/keyed-dict.js'),observed=codec.decodeKeyedDict(hex);
 assert.equal(Buffer.from(codec.encodeKeyedDict(observed),'hex').toString('hex'),hex.toLowerCase(),'Gallery fields must roundtrip losslessly');
 const bytes=Buffer.alloc(16);bytes.writeDoubleLE(rate,0);
 const entries=[
  {key:'MediaFrameRate',type:12,subType:0,value:bytes.toString('hex')},
  {key:'GraphThumbnailBAVersion',type:2,subType:0,value:1},
  {key:'ConformStartSourceTC',type:10,subType:0,value:context.conform_start_timecode},
  {key:'ConformEndSourceTC',type:10,subType:0,value:context.conform_end_timecode}
 ];
 if(hasOrigin)entries.unshift({key:'MediaStartTC',type:10,subType:0,value:context.media_start_timecode});
 return JSON.stringify(observed)===JSON.stringify({hdr:1,count:entries.length,entries});
}

export function inspectDciClipThumbnails(hex,nativePrimaryHex){
 assert.equal(typeof hex,'string');assert.ok(hex.length>0&&hex.length<=2*1024*1024);assert.match(hex,/^(?:[a-fA-F0-9]{2})+$/);
 const primary=checked(decoded(nativePrimaryHex)),header=nested(exact(primary,1,2));
 const nodes=header.filter(r=>r[0]===7).map(nested);assert.ok(nodes.length===1||nodes.length===3);
 const ids=nodes.map(n=>id(n,1)[2]);assert.equal(new Set(ids).size,ids.length);
 const byPreview=new Map(ids.map(n=>[(BigInt(n)*2n).toString(),n]));
 const raw=Buffer.from(hex,'hex'),rows=checked(raw);assert.equal(rows.length,ids.length);
 const seen=new Set();const records=rows.map(row=>{
  assert.equal(row[0],1);assert.equal(row[1],2);const record=nested(row);
  assert.deepEqual(record.map(r=>[r[0],r[1]]),[[1,0],[2,2]]);
  const previewId=exact(record,1,0)[2];assert.ok(byPreview.has(previewId)&&!seen.has(previewId));seen.add(previewId);
  const thumbnail=nested(exact(record,2,2));assert.deepEqual(thumbnail.map(r=>[r[0],r[1]]),[[1,0],[2,0],[3,0],[4,2]]);
  assert.equal(scalar(thumbnail,1)[2],'184');assert.equal(scalar(thumbnail,2)[2],'92');assert.equal(scalar(thumbnail,3)[2],'1');
  const jpegHex=exact(thumbnail,4,2)[2],jpeg=Buffer.from(jpegHex,'hex');assert.ok(jpeg.length>4&&jpeg.length<=512*1024);
  assert.ok(jpeg.subarray(0,3).equals(Buffer.from([255,216,255]))&&jpeg.subarray(-2).equals(Buffer.from([255,217])));
  return {node_id:byPreview.get(previewId),preview_id:previewId,width:184,height:92,jpeg_hex:jpegHex,
   jpeg_sha256:crypto.createHash('sha256').update(jpeg).digest('hex'),jpeg_format_verified:false};
 });
 // Preview-record order is retained. Bind its unique roles by ID, never by
 // array position. The caller still verifies each JPEG format and dimensions.
 return {records,wire_sha256:crypto.createHash('sha256').update(raw).digest('hex'),
  schema_verified:true,unknown_fields_ignored:false,preview_content_reviewed:false,write_authorized:false,picture_approved:false};
}


if(process.argv[1]&&fs.realpathSync(fileURLToPath(import.meta.url))===fs.realpathSync(process.argv[1])){
 try{
  assert.equal(process.argv.length,2);const chunks=[],buffer=Buffer.alloc(8192);let total=0,size;
  while((size=fs.readSync(0,buffer,0,buffer.length,null))>0){total+=size;assert.ok(total<=8*1024*1024);chunks.push(Buffer.from(buffer.subarray(0,size)))}
  const text=new TextDecoder('utf-8',{fatal:true}).decode(Buffer.concat(chunks)),p=JSON.parse(text);
  assert.equal(JSON.stringify(p),text,'canonical request required');
  assert.deepEqual(Object.keys(p).sort(),['approved_primary','approved_track','basis','capture_ticks','clip_thumbnails','gallery_fields','native_primary','native_track','source_fields']);
  const value={primary_matches:compareDciPrimaryBodies(p.native_primary,p.approved_primary,p.basis),
   track_matches:compareDciTrackBodies(p.native_track,p.approved_track,p.capture_ticks,p.basis),
   gallery_fields_match:dciGalleryFieldsMatch(p.gallery_fields,p.source_fields),
   thumbnails:inspectDciClipThumbnails(p.clip_thumbnails,p.native_primary)};
  const output=JSON.stringify(value);assert.ok(Buffer.byteLength(output)<=4*1024*1024);process.stdout.write(output);
 }catch{process.stderr.write('DCI component comparison failed');process.exitCode=1}
}
