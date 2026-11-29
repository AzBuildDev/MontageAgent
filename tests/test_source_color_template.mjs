import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {createRequire} from 'node:module';
import crypto from 'node:crypto';
import zlib from 'node:zlib';
import {extractTemplate,validateNode,authorTemplates,sanitizeIdentity,verifyIdentityDelta} from '../scripts/source_color_template.mjs';
import {authorHdrCandidate,authorRec709LinearWhiteTrial,authorRec709PqCurveTrial,authorRec709ToneMappingTrial,
        verifyHdrCandidateTool} from '../scripts/source_color_hdr_template.mjs';
const require=createRequire(import.meta.url);
const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
const base=new URL('../scripts/resources/source-color/native-cst-v2/',import.meta.url);
const manifest=JSON.parse(await fs.readFile(new URL('manifest.json',base),'utf8'));
const assets=Object.fromEntries(await Promise.all(manifest.assets.map(async a=>[a.profile,await fs.readFile(new URL(a.file,base),'utf8')])));
test('Rec.709 display curve trial keeps the numeric reference and requires native approval',async()=>{
 const result=await authorRec709PqCurveTrial(assets.sony_sgamut3cine_slog3);
 assert.equal(result.native_verified,false);
 const points=result.curve_samples;
 assert.deepEqual(points[0],{x:0,y:0});
 assert.ok(points.slice(1).every((point,index)=>point.x>points[index].x&&point.y>points[index].y));
 assert.ok(Math.abs(points.at(-1).y-.58069)<.001);
});
test('Rec.709 white trials preserve explicit bounds and carry no approval',async()=>{
 const source=assets.sony_sgamut3cine_slog3;
 const tone=await authorRec709ToneMappingTrial(source,430);
 assert.equal(tone.native_verified,false);
 assert.equal(tone.requested.dstLumMax,430);
 const linear=await authorRec709LinearWhiteTrial(source,.55);
 assert.equal(linear.native_verified,false);
 assert.equal(linear.master_gain,.55);
 await assert.rejects(authorRec709ToneMappingTrial(source,1001),/bounded/);
 await assert.rejects(authorRec709LinearWhiteTrial(source,1.01),/range/);
});
test('HDR candidate templates roundtrip native CST parameters without adopting SDR approval',async()=>{
 const original=assets.sony_sgamut3cine_slog3;
 for(const [profile,inputSpace,inputGamma,forward] of [
  ['sony_sgamut3cine_slog3','SGAMUT3CINE_COLORSPACE','SONY_SLOG3_GAMMA',1],
  ['tagged_rec709','REC709_COLORSPACE','REC709_GAMMA',0],
 ]){
  const result=await authorHdrCandidate(original,profile);
  assert.equal(result.native_verified,false);
  assert.equal(result.tool_bytes_preserved_except_named_parameters,true);
  assert.equal(result.requested.doFwdOOTF,forward);
  const {params}=((await parseDRXContent(result.content)).nodes[0].ofxTools[0]);
  assert.equal(params.inputColorSpace,inputSpace);
  assert.equal(params.inputGamma,inputGamma);
  assert.equal(params.outputColorSpace,'REC2020_COLORSPACE');
  assert.equal(params.outputGamma,'PQ_GAMMA');
  assert.deepEqual(await verifyHdrCandidateTool(result.content,result.content),
    {native_tool_bytes_verified:true,rendered_pixels_verified:false});
 }
 const sony=(await authorHdrCandidate(original,'sony_sgamut3cine_slog3')).content;
 const rec709=(await authorHdrCandidate(original,'tagged_rec709')).content;
 await assert.rejects(verifyHdrCandidateTool(sony,rec709));
 await assert.rejects(authorHdrCandidate(original,'tagged_rec2100_hlg'),/Unsupported HDR/);
 await assert.rejects(authorHdrCandidate(assets.apple_native_log2_space_log_gamma,'tagged_rec709'));
});
test('packaged assets have exact manifest hashes, private byte preservation and no media payload',async()=>{
 assert.equal(manifest.native_apply_verified,true);
 assert.equal(manifest.packaging_allowed,true);
 for(const asset of manifest.assets){
  const content=assets[asset.profile];assert.ok(Buffer.byteLength(content)<10000);
  assert.equal(crypto.createHash('sha256').update(content).digest('hex'),asset.sha256);
  const result=await extractTemplate(content,asset.profile);
  assert.equal(result.tool_sha256,asset.tool_sha256);
 }
});
test('v1 rejected evidence cannot be extracted using mismatched anonymous outer version',async()=>{
 const rejected=JSON.parse(await fs.readFile(new URL('../scripts/resources/source-color/native-cst-v1/manifest.json',import.meta.url),'utf8'));
 assert.equal(rejected.status,'rejected_pending_identity_sanitization');assert.equal(rejected.packaging_allowed,false);
 const first=rejected.assets[0];const xml=await fs.readFile(new URL('../scripts/resources/source-color/native-cst-v1/'+first.file,import.meta.url),'utf8');
 await assert.rejects(extractTemplate(xml,first.profile),/binding mismatch/);
});
test('identity change is confined to exact offset; duplicates unknown markers and parameter mutation rejected',async()=>{
 const raw=(await parseDRXContent(assets.sony_sgamut3cine_slog3)).nodes[0]._rawToolList;
 const anonymous='00000000-0000-0000-0000-000000000002',other='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
 const result=sanitizeIdentity(raw,anonymous,other);assert.equal(result.offset,116);assert.equal(result.length,36);
 verifyIdentityDelta(raw,result.raw,anonymous,other);
 assert.throws(()=>sanitizeIdentity(raw,other),/binding mismatch/);
 assert.throws(()=>sanitizeIdentity(Buffer.concat([raw,raw]),anonymous),/duplicate/);
 const unknown=Buffer.from(raw),at=unknown.indexOf(Buffer.from([0x81,0x80,0x80,0x80,0x0c]));assert.ok(at>=0);unknown[at]=0x82;
 assert.throws(()=>sanitizeIdentity(unknown,anonymous),/unknown/);
 const changed=Buffer.from(result.raw);changed[changed.indexOf(Buffer.from('GM_RCM_1'))]^=1;
 assert.throws(()=>verifyIdentityDelta(raw,changed,anonymous,other),/parameter bytes/);
});
test('oversized aliased tags, noncanonical overflowing truncated varints and parent lengths rejected',()=>{
 const id='00000000-0000-0000-0000-000000000002';
 function encode(value){let n=BigInt(value);const out=[];do{let byte=Number(n&127n);n>>=7n;if(n)byte|=128;out.push(byte);}while(n);return Buffer.from(out);}
 const bad=[Buffer.concat([encode(0x10000000a),Buffer.from([0])]), // would alias F1/wire2
  Buffer.from([0]), // forbidden field zero
  Buffer.from([0x8a,0x00,0]), // noncanonical tag10
  Buffer.from([0x80]), // truncated tag
  Buffer.from(Array(10).fill(0xff).concat([0x01])), // overflowing varint
  Buffer.from([0x0a,0x80]), // truncated length
  Buffer.from([0x0a,0x64,0]), // length beyond parent
  Buffer.concat([Buffer.from([0x0a]),encode(2n**63n)])];
 for(const raw of bad)assert.throws(()=>sanitizeIdentity(raw,id));
});
test('unknown profile and damaged content rejected',async()=>{
 await assert.rejects(extractTemplate(Object.values(assets)[0],'unknown'));
 await assert.rejects(extractTemplate('broken','sony_sgamut3cine_slog3'));
 await assert.rejects(extractTemplate('x'.repeat(130000),'sony_sgamut3cine_slog3'));
});
test('nonCST, unknown mapping, extra nodes, correction and missing native bytes rejected',async()=>{
 const profile='sony_sgamut3cine_slog3';
 for(const mutate of [p=>p.nodes[0].ofxTools[0].pluginId='other',
  p=>p.nodes[0].ofxTools[0].params.inputGamma='unverified',
  p=>p.nodes.push(p.nodes[0]),p=>p.nodes[0].params.contrast=1.2,
  p=>p.nodes[0].ofxTools.push(p.nodes[0].ofxTools[0]),
  p=>p.nodes[0].ofxTools[0].enabled=false,
  p=>p.nodes[0].correctors.push({lut:'unknown'}),
  p=>p.nodes[0].ofxTools[0].params.doFwdOOTF=false]){
   const source=await parseDRXContent(assets[profile]);
   const parsed=JSON.parse(JSON.stringify(source));
   Object.defineProperty(parsed.nodes[0],'_rawToolList',{value:Buffer.from(source.nodes[0]._rawToolList)});
   mutate(parsed);
   assert.throws(()=>validateNode(parsed,profile));
 }
 const lost=JSON.parse(JSON.stringify(await parseDRXContent(assets[profile])));
 assert.throws(()=>validateNode(lost,profile));
});
test('author output is explicit exclusive directory and cannot overwrite',async()=>{
 const temp=await fs.mkdtemp(path.join(os.tmpdir(),'cst-author-'));
 try{
  const inputs={};for(const profile of Object.keys(assets)){
   inputs[profile]=path.join(temp,profile+'.drx');await fs.writeFile(inputs[profile],assets[profile]);
  }
  const out=path.join(temp,'out');await authorTemplates(out,inputs);
  const before=await fs.readFile(path.join(out,'manifest.json'));
  await assert.rejects(authorTemplates(out,inputs));
  assert.deepEqual(await fs.readFile(path.join(out,'manifest.json')),before);
 }finally{await fs.rm(temp,{recursive:true,force:true});}
});
test('semantic rerun permits only five generated timestamp fields, preserving anonymous binding and all other bytes',async()=>{
 function wireFields(buffer,start=0,end=buffer.length){
  let offset=start;const result=[];
  function vi(){let n=0n,s=0n;while(offset<end){const b=buffer[offset++];n|=BigInt(b&127)<<s;if(!(b&128))return Number(n);s+=7n;}throw Error('truncated test protobuf');}
  while(offset<end){const tag=vi(),field=Math.floor(tag/8),wire=tag%8;let begin=offset,finish,value;
   if(wire===0){value=vi();finish=offset;}
   else if(wire===2){const length=vi();begin=offset;finish=offset+length;assert.ok(finish<=end);offset=finish;}
   else if(wire===1||wire===5){finish=offset+(wire===1?8:4);offset=finish;}
   else throw Error('unexpected test wire');
   result.push({field,wire,begin,end:finish,value});
  }return result;
 }
 function locate(buffer,path){let start=0,end=buffer.length,row;
  for(let i=0;i<path.length;i++){
   const matches=wireFields(buffer,start,end).filter(f=>f.field===path[i]);
   assert.equal(matches.length,1,'timestamp path must be unique');row=matches[0];
   assert.equal(row.wire,i===path.length-1?0:2);start=row.begin;end=row.end;
  }return row;
 }
 const paths=[[[1,7,12],[1,12],[3,12]],[[1,12],[3,12]]];
 const savedNow=Date.now;
 try{
  for(const profile of Object.keys(assets)){
   Date.now=()=>1800000000000;
   const first=await extractTemplate(assets[profile],profile);
   Date.now=()=>1800000002000;
   const second=await extractTemplate(assets[profile],profile);
   assert.deepEqual(first.identity_delta,second.identity_delta);
   assert.equal(first.tool_sha256,second.tool_sha256);
   assert.equal(first.content.replace(/<Body>[^<]+<\/Body>/g,'<Body/>'),second.content.replace(/<Body>[^<]+<\/Body>/g,'<Body/>'));
   const bodies=content=>[...content.matchAll(/<Body>([^<]+)<\/Body>/g)].map(m=>{
    const encoded=Buffer.from(m[1],'hex');assert.equal(encoded[0],0x81);
    return zlib.zstdDecompressSync(encoded.subarray(1));
   });
   const before=bodies(first.content),after=bodies(second.content);assert.equal(before.length,2);assert.equal(after.length,2);
   for(let i=0;i<2;i++){
    assert.equal(before[i].length,after[i].length);
    for(const timestampPath of paths[i]){
     const a=locate(before[i],timestampPath),b=locate(after[i],timestampPath);
     assert.equal(a.begin,b.begin);assert.equal(a.end,b.end);assert.equal(b.value-a.value,2);
     assert.equal(a.value,1800000000+(i===1&&timestampPath[0]===3?100:0));
     before[i].fill(0,a.begin,a.end);after[i].fill(0,b.begin,b.end);
    }
    // Byte equality covers every non-timestamp protobuf field, including the
    // complete F21 container and the qualified anonymous instance identity.
    assert.deepEqual(before[i],after[i]);
   }
  }
 }finally{Date.now=savedNow;}
});
