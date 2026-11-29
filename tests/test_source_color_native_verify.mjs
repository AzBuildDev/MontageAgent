import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {spawnSync} from 'node:child_process';
import zlib from 'node:zlib';
import {fields} from '../scripts/source_color_template.mjs';
import {verifyNeutral,verifyRoundtrip,verifyCompositeCST,verifyNaturalAuthored,compositeIdentity} from '../scripts/source_color_native_verify.mjs';
const neutral=await fs.readFile(new URL('./fixtures/source-color-neutral-native.drx',import.meta.url),'utf8');
const sony=await fs.readFile(new URL('../scripts/resources/source-color/native-cst-v2/sony_sgamut3cine_slog3.drx',import.meta.url),'utf8');
const apple=await fs.readFile(new URL('../scripts/resources/source-color/native-cst-v2/apple_native_log2_space_log_gamma.drx',import.meta.url),'utf8');
function bodyChange(xml){return xml.replace(/<Body>([\s\S]*?)<\/Body>/,(all,b)=>{const raw=Buffer.from(b.replace(/\s/g,''),'base64');raw[raw.length-1]^=1;return '<Body>'+raw.toString('base64')+'</Body>';});}
test('real native neutral fixture is accepted; unknown body and LUT rejected',async()=>{
 assert.equal((await verifyNeutral(neutral,216120)).neutral_native_body_verified,true);
 await assert.rejects(verifyNeutral(bodyChange(neutral),216120));
 await assert.rejects(verifyNeutral(neutral+'<LUT/>',216120));
});
test('fresh native export bookkeeping may vary but capture frame and all other bytes remain bound',async()=>{
 const second=await fs.readFile(new URL('./fixtures/source-color-neutral-native-second.drx',import.meta.url),'utf8');
 assert.equal((await verifyNeutral(second,216419)).neutral_native_body_verified,true);
 await assert.rejects(verifyNeutral(second,216120),/capture frame/);
 await assert.rejects(verifyNeutral(second,-1));
 await assert.rejects(verifyNeutral(second));
 // Append an unknown protobuf field to an otherwise readable neutral Body.
 const changed=second.replace(/<Body>([^<]+)<\/Body>/,(all,hex)=>{
  const encoded=Buffer.from(hex,'hex');const raw=zlib.zstdDecompressSync(encoded.subarray(1));
  return '<Body>'+Buffer.concat([Buffer.from([0x80]),raw,Buffer.from([0xf8,0x07,0x01])]).toString('hex')+'</Body>';
 });
 await assert.rejects(verifyNeutral(changed,216419));
});
test('roundtrip binds profile mapping and raw native identity container',async()=>{
 assert.equal((await verifyRoundtrip(sony,sony,'sony_sgamut3cine_slog3')).native_tool_bytes_verified,true);
 await assert.rejects(verifyRoundtrip(sony,sony,'invented'));
 await assert.rejects(verifyRoundtrip(sony,sony,'apple_native_log2_space_log_gamma'));
 await assert.rejects(verifyRoundtrip(sony,apple,'sony_sgamut3cine_slog3'));
 await assert.rejects(verifyRoundtrip(sony,bodyChange(sony),'sony_sgamut3cine_slog3'));
 await assert.rejects(verifyRoundtrip(sony,sony.replace('00000000-0000-0000-0000-000000000002','aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'),'sony_sgamut3cine_slog3'));
});
test('CLI supports Chinese paths and rejects extra arguments and symlinks',async()=>{
 const dir=await fs.mkdtemp(path.join(os.tmpdir(),'原生色彩 测试-'));
 try{const file=path.join(dir,'原生中性.drx');await fs.writeFile(file,neutral);const helper=fileURLToPath(new URL('../scripts/source_color_native_verify.mjs',import.meta.url));
 const result=spawnSync(process.execPath,[helper,'neutral',file,'216120'],{encoding:'utf8'});assert.equal(result.status,0,result.stderr);assert.equal(JSON.parse(result.stdout).neutral_native_body_verified,true);
 assert.notEqual(spawnSync(process.execPath,[helper,'neutral',file,'216120','extra']).status,0);
 const link=path.join(dir,'链接.drx');await fs.symlink(file,link);assert.notEqual(spawnSync(process.execPath,[helper,'neutral',link,'216120']).status,0);
 }finally{await fs.rm(dir,{recursive:true,force:true});}
});

test('source graph accepts only observed paired native endpoints',async()=>{
 const source=await fs.readFile(new URL('./fixtures/source-color-neutral-native-source.drx',import.meta.url),'utf8');
 assert.equal((await verifyNeutral(source,216120)).neutral_native_body_verified,true);
 let body=0;
 const broken=source.replace(/<Body>([^<]+)<\/Body>/g,(all,hex)=>{
  if(body++!==1)return all;
  const raw=Buffer.from(zlib.zstdDecompressSync(Buffer.from(hex,'hex').subarray(1)));
  let start=0,end=raw.length,row;
  for(const field of [1,9,1]){row=fields(raw,start,end).find(r=>r.field===field);start=row.begin;end=row.end;}
  assert.equal(row.wire,0);assert.equal(end-start,1);raw[start]=8;
  return '<Body>'+Buffer.concat([Buffer.from([0x80]),raw]).toString('hex')+'</Body>';
 });
 await assert.rejects(verifyNeutral(broken,216120),/track graph/);
});


test('real merged Sony CST preserves bytes, rejects wrong profile, altered density and extra nodes',async()=>{
 const {createRequire}=await import('node:module');
 const require=createRequire(import.meta.url);
 const {mergeFromContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-merger.js');
 const nodes=[{label:'Density',params:{space:'drx',gain:{r:1.025,g:1.025,b:1.025}}},
              {label:'Black',params:{space:'drx',offset:{r:-.008,g:-.008,b:-.008}}}];
 const composed=await mergeFromContent(sony,nodes);
 assert.equal((await verifyCompositeCST(sony,composed,'sony_sgamut3cine_slog3',true)).native_tool_bytes_verified,true);
 await assert.rejects(verifyRoundtrip(sony,composed,'sony_sgamut3cine_slog3'));
 await assert.rejects(verifyCompositeCST(sony,composed,'apple_native_log2_space_log_gamma',true));
 await assert.rejects(verifyCompositeCST(sony,composed,'sony_sgamut3cine_slog3'));
 for(const change of [n=>n[0].params.gain.r=1, n=>n[0].params.saturation=75,
                       n=>n.push(n[1]), n=>n.reverse()]){
  const altered=structuredClone(nodes);change(altered);
  await assert.rejects(verifyCompositeCST(sony,await mergeFromContent(sony,altered),'sony_sgamut3cine_slog3',true));
 }
});


test('real neutral merge accepts only the two authored density controls, with no CST',async()=>{
 const {createRequire}=await import('node:module');const require=createRequire(import.meta.url);
 const {mergeFromContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-merger.js');
 const nodes=[{params:{space:'drx',gain:{r:1.025,g:1.025,b:1.025}}},
              {params:{space:'drx',offset:{r:-.008,g:-.008,b:-.008}}}];
 assert.equal((await verifyNaturalAuthored(neutral,await mergeFromContent(neutral,nodes))).natural_authored_controls_verified,true);
 await assert.rejects(verifyNaturalAuthored(neutral,await mergeFromContent(sony,nodes)));
 for(const change of [n=>n[0].params.saturation=75,n=>n[1].params.contrast=1.2,n=>n.reverse(),n=>n.push(n[0])]){
  const altered=structuredClone(nodes);change(altered);
  await assert.rejects(verifyNaturalAuthored(neutral,await mergeFromContent(neutral,altered)));
 }
});


test('actual Resolve composite export binds version UUID and current node ID without ignoring parameter bytes',async()=>{
 const native=await fs.readFile(new URL('./fixtures/source-color-natural-sony-native.drx',import.meta.url),'utf8');
 const {createRequire}=await import('node:module');const require=createRequire(import.meta.url);
 const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
 const parsed=await parseDRXContent(native),n=parsed.nodes[0];
 assert.equal(n.id,5);
 assert.equal((await verifyCompositeCST(sony,native,'sony_sgamut3cine_slog3')).native_tool_bytes_verified,true);
 await assert.rejects(verifyCompositeCST(sony,native,'apple_native_log2_space_log_gamma'));
 const version=[...native.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)][0][1];
 assert.throws(()=>compositeIdentity(n._rawToolList,version,1));
 assert.throws(()=>compositeIdentity(n._rawToolList,'00000000-0000-0000-0000-000000000002',5));
 const base=await parseDRXContent(sony);
 const approved=compositeIdentity(base.nodes[0]._rawToolList,'00000000-0000-0000-0000-000000000002',1);
 const actual=compositeIdentity(n._rawToolList,version,5);
 assert.deepEqual(actual.canonical,approved.canonical);
 const changed=Buffer.from(n._rawToolList);
 const position=changed.indexOf(Buffer.from('SONY_SLOG3_GAMMA'));
 assert.ok(position>=0);changed[position]=88;
 assert.notDeepEqual(compositeIdentity(changed,version,5).canonical,approved.canonical);
 await assert.rejects(verifyRoundtrip(sony,native,'sony_sgamut3cine_slog3'));
});

test('composite instance canonicalization supports bound multi-digit IDs and rejects malformed identities',async()=>{
 const {createRequire}=await import('node:module');const require=createRequire(import.meta.url);
 const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
 const native=await fs.readFile(new URL('./fixtures/source-color-natural-sony-native.drx',import.meta.url),'utf8');
 const n=(await parseDRXContent(native)).nodes[0];
 const version=[...native.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)][0][1];
 function varint(v){const out=[];do{let b=v%128;v=Math.floor(v/128);out.push(b|(v?128:0));}while(v);return Buffer.from(out);}
 function encode(r){const value=r.wire===0?varint(r.value):r.wire===2?Buffer.concat([varint(r.value.length),r.value]):r.value;return Buffer.concat([varint(r.field*8+r.wire),value]);}
 function withInstance(text){return Buffer.concat(fields(n._rawToolList).map(e=>{
  const nested=fields(e.value);if(nested.find(r=>r.field===1&&r.wire===0)?.value!==0xc000005e)return encode(e);
  return encode({...e,value:Buffer.concat(nested.map(r=>r.field===2&&r.wire===2
   ?encode({...r,value:Buffer.concat(fields(r.value).map(t=>encode(t.field===5&&t.wire===2?{...t,value:Buffer.from(text)}:t)))})
   :encode(r)))});
 }));}
 const expected=compositeIdentity(n._rawToolList,version,5);
 for(const id of [9,10,99,100,Number.MAX_SAFE_INTEGER]){
  const actual=compositeIdentity(withInstance(`OfxImageEffectContextFilter_${version}_${id}`),version,id);
  assert.deepEqual(actual,expected);
 }
 for(const suffix of ['05','5junk','','-5','5_1'])
  assert.throws(()=>compositeIdentity(withInstance(`OfxImageEffectContextFilter_${version}_${suffix}`),version,5));
 for(const id of [0,-1,NaN,1.5,Number.MAX_SAFE_INTEGER+1])assert.throws(()=>compositeIdentity(n._rawToolList,version,id));
 assert.throws(()=>compositeIdentity(Buffer.concat([Buffer.from([0x8a,0]),n._rawToolList.subarray(1)]),version,5));
 assert.throws(()=>compositeIdentity(n._rawToolList.subarray(0,-1),version,5));
});

// Native ResetAllGrades control exports: source media and stills are not fixtures.
async function controlFixture(stage){return fs.readFile(new URL('./fixtures/source-color-native-control-'+stage+'.drx',import.meta.url),'utf8');}
function rewriteNativeBody(xml,index,fn){let body=0;return xml.replace(/<Body>([^<]+)<\/Body>/g,(all,hex)=>{
 if(body++!==index)return all;const encoded=Buffer.from(hex.replace(/\s/g,''),'hex');
 const raw=encoded[0]===0x80?encoded.subarray(1):zlib.zstdDecompressSync(encoded.subarray(1));
 return '<Body>'+Buffer.concat([Buffer.from([0x80]),fn(Buffer.from(raw))]).toString('hex')+'</Body>';
});}
function integerChange(xml,index,keys,value){return rewriteNativeBody(xml,index,raw=>{
 let start=0,end=raw.length,row;
 for(const field of keys){const found=fields(raw,start,end).filter(r=>r.field===field);assert.equal(found.length,1);row=found[0];start=row.begin;end=row.end;}
 assert.equal(row.wire,0);assert.equal(end-start,1);raw[start]=value;return raw;
});}
test('observed native source sizes preserve the complete scaffold; nearby sizes and hidden fields reject',async()=>{
 const xml=await fs.readFile(new URL('./fixtures/source-color-neutral-native-4096.drx',import.meta.url),'utf8');
 assert.equal((await verifyNeutral(xml,216180)).neutral_native_body_verified,true);
 await assert.rejects(verifyNeutral(xml,216181),/capture frame/);
 function dimension(keys,value,base=xml){return rewriteNativeBody(base,0,raw=>{
  let start=0,end=raw.length,row;
  for(const field of keys){row=fields(raw,start,end).find(r=>r.field===field);assert.ok(row);start=row.begin;end=row.end;}
  assert.equal(row.wire,0);assert.equal(end-start,2);
  raw[start]=(value&127)|128;raw[start+1]=value>>>7;return raw;
 });}
 // No arbitrary source-size normalization: unknown dimensions remain blocked.
 for(const width of [4095,4097,1920])await assert.rejects(verifyNeutral(dimension([1,3,4],width),216180));
 for(const height of [2159,2161])await assert.rejects(verifyNeutral(dimension([1,3,5],height),216180));
 const portrait=dimension([1,3,4],6016);
 const portraitGraph=dimension([1,3,5],3384,portrait);
 assert.equal((await verifyNeutral(portraitGraph,216180)).neutral_native_body_verified,true);
 await assert.rejects(verifyNeutral(portrait,216180),/unknown neutral node structure/);
 await assert.rejects(verifyNeutral(portraitGraph,216181),/capture frame/);
 await assert.rejects(verifyNeutral(rewriteNativeBody(portraitGraph,0,raw=>Buffer.concat([raw,Buffer.from([0xf8,0x07,0x01])])),216180));
 for(const index of [0,1])await assert.rejects(verifyNeutral(rewriteNativeBody(xml,index,raw=>Buffer.concat([raw,Buffer.from([0xf8,0x07,0x01])])),216180));
 const {createRequire}=await import('node:module');const require=createRequire(import.meta.url);
 const {mergeFromContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-merger.js');
 await assert.rejects(verifyNeutral(await mergeFromContent(xml,[{params:{space:'drx',gain:{r:1.025,g:1.025,b:1.025}}}]),216180));
});
test('native reset identities bind every node and endpoint reference; complete observed root structure is retained and positive gain stays rejected',async()=>{
 for(const stage of ['original','before-reset','reset-neutral','reset-return'])assert.equal((await verifyNeutral(await controlFixture(stage),216150)).neutral_native_body_verified,true);
 for(const stage of ['positive-gain'])await assert.rejects(verifyNeutral(await controlFixture(stage),216150));
 const xml=await controlFixture('reset-neutral');
 for(const keys of [[1,1],[1,7,1],[1,9,1],[1,9,3,1],[1,9,3,3],[1,9,3,4],
                    [1,10,1],[1,10,3,1],[1,10,3,3],[1,10,3,4],[1,9,2],[1,10,2]]){
  await assert.rejects(verifyNeutral(integerChange(xml,0,keys,19),216150),keys.join('.'));
 }
 for(const index of [0,1])await assert.rejects(verifyNeutral(rewriteNativeBody(xml,index,raw=>Buffer.concat([raw,Buffer.from([0xf8,0x07,0x01])])),216150));
 await assert.rejects(verifyNeutral(integerChange(xml,1,[1,9,1],8),216150),/track graph/);
 await assert.rejects(verifyNeutral(xml,216151),/capture frame/);
 await assert.rejects(verifyNeutral(integerChange(neutral,0,[1,7,2],7),216120),/representation/);
 // Consistent identities can change, but type codes, topology and parameters cannot.
 let renamed=xml;
 for(const keys of [[1,1],[1,7,1],[1,9,3,4],[1,10,3,4]])renamed=integerChange(renamed,0,keys,23);
 for(const keys of [[1,9,1],[1,9,3,1],[1,9,3,3]])renamed=integerChange(renamed,0,keys,19);
 for(const keys of [[1,10,1],[1,10,3,1],[1,10,3,3]])renamed=integerChange(renamed,0,keys,31);
 assert.equal((await verifyNeutral(renamed,216150)).neutral_native_body_verified,true);
});

test('retained root is exact native evidence, never a mask for real sizing or other root parameters',async()=>{
 const {neutralGraphDigests}=await import('../scripts/source_color_native_verify.mjs');
 const base=await controlFixture('before-reset');
 const digest=neutralGraphDigests(base,216150).bodies[0];
 function rawBodies(xml){return [...xml.matchAll(/<Body>([^<]+)<\/Body>/g)].map(m=>{
  const data=Buffer.from(m[1].replace(/\s/g,''),'hex');return data[0]===128?data.subarray(1):zlib.zstdDecompressSync(data.subarray(1));
 });}
 function varint(value){const bytes=[];do{let b=value%128;value=Math.floor(value/128);if(value)b|=128;bytes.push(b);}while(value);return Buffer.from(bytes);}
 for(const name of ['node-sizing','custom-curve-y','gradient-window']){
  const xml=await fs.readFile(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/test/fixtures/'+name+'.drx',import.meta.url),'utf8');
  const candidates=rawBodies(xml).flatMap(raw=>fields(raw).filter(r=>r.field===3&&r.wire===2));
  assert.ok(candidates.length>0,name);
  // Transplant only the root scaffold into an otherwise verified neutral body.
  // The main node and the entire track body remain untouched.
  const changed=rewriteNativeBody(base,0,raw=>{
   const rows=fields(raw);assert.deepEqual(rows.map(r=>r.field),[1,3]);
   const value=candidates[0].value;
   return Buffer.concat([raw.subarray(0,rows[0].end),Buffer.from([0x1a]),varint(value.length),value]);
  });
  assert.notEqual(neutralGraphDigests(changed,216150).bodies[0],digest,name);
  await assert.rejects(verifyNeutral(changed,216150),name);
 }
 const extra=rewriteNativeBody(base,0,raw=>Buffer.concat([raw,Buffer.from([0x20,1])]));
 await assert.rejects(verifyNeutral(extra,216150),/root structure/);
 await assert.rejects(verifyNeutral(integerChange(base,0,[3,7],0),216150));
});

test('Apple registered CST composes with the same fixed density graph and cannot borrow the Sony mapping',async()=>{
 const {createRequire}=await import('node:module');const require=createRequire(import.meta.url);
 const {mergeFromContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-merger.js');
 const nodes=[{params:{space:'drx',gain:{r:1.025,g:1.025,b:1.025}}},
              {params:{space:'drx',offset:{r:-.008,g:-.008,b:-.008}}}];
 const authored=await mergeFromContent(apple,nodes);
 assert.equal((await verifyCompositeCST(apple,authored,'apple_native_log2_space_log_gamma',true)).native_tool_bytes_verified,true);
 await assert.rejects(verifyCompositeCST(sony,authored,'sony_sgamut3cine_slog3',true));
 await assert.rejects(verifyCompositeCST(apple,authored,'sony_sgamut3cine_slog3',true));
 await assert.rejects(verifyCompositeCST(apple,await mergeFromContent(apple,nodes.slice().reverse()),'apple_native_log2_space_log_gamma',true));
});
