/** Offline CST extraction. Requires codec in this workspace; never calls Resolve.
 * CLI: node scripts/source_color_template.mjs OUT SONY.drx APPLE.drx
 * OUT must not exist. Input files are read only. Native application remains unverified.
 */
import fs from 'node:fs/promises';
import path from 'node:path';
import crypto from 'node:crypto';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
const require=createRequire(import.meta.url);
const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
const hash=b=>crypto.createHash('sha256').update(b).digest('hex');
const plugin='com.blackmagicdesign.resolvefx.colorspacetransformv2';
const mappings={sony_sgamut3cine_slog3:['SGAMUT3CINE_COLORSPACE','SONY_SLOG3_GAMMA'],
 apple_native_log2_space_log_gamma:['APPLE_WG_COLORSPACE','APPLE_LOG_GAMMA']};
const neutral={lift:{r:0,g:0,b:0,master:0},gamma:{r:0,g:0,b:0,master:0},
 gain:{r:1,g:1,b:1,master:1},offset:{r:0,g:0,b:0},saturation:50,contrast:1,pivot:.435};
const anonymousClipId='00000000-0000-0000-0000-000000000002';
export function fields(buffer,start=0,end=buffer.length){
 const result=[];let offset=start;
 function varint(){let value=0n,shift=0n,count=0;while(offset<end){const byte=buffer[offset++];count++;
  assert.ok(count<=10&&(count!==10||byte<=1),'protobuf varint overflow');
  value|=BigInt(byte&127)<<shift;
  if(!(byte&128)){assert.ok(count===1||(byte&127)!==0,'noncanonical protobuf varint');assert.ok(value<=BigInt(Number.MAX_SAFE_INTEGER),'protobuf integer exceeds safe range');return Number(value);}
  shift+=7n;
 }throw Error('truncated protobuf');}
 while(offset<end){const tag=varint();assert.ok(tag<=0xffffffff,'protobuf tag exceeds 32 bits');
  const field=Math.floor(tag/8),wire=tag%8;assert.ok(field>0&&field<=0x1fffffff,'invalid protobuf field');let value,begin=offset,finish;
  if(wire===0){value=varint();finish=offset;}
  else if(wire===2){const size=varint();begin=offset;finish=offset+size;assert.ok(finish<=end);value=buffer.subarray(begin,finish);offset=finish;}
  else if(wire===1||wire===5){finish=offset+(wire===1?8:4);assert.ok(finish<=end);value=buffer.subarray(offset,finish);offset=finish;}
  else throw Error('unsupported protobuf wire');
  result.push({field,wire,value,begin,end:finish});
 }return result;
}
function one(list,field,wire){const rows=list.filter(f=>f.field===field&&f.wire===wire);assert.equal(rows.length,1,'ambiguous identity structure');return rows[0];}
function identityRange(raw,oldId){
 assert.match(oldId,/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
 const entries=fields(raw);assert.ok(entries.every(e=>e.field===1&&e.wire===2));
 const markers=new Map();
 for(const e of entries){const nested=fields(raw,e.begin,e.end),marker=one(nested,1,0).value;
  assert.ok([0xc0000001,0xc0000049,0xc000005e,0xc0000063,0xc0000087,0xc00000d2].includes(marker),'unknown tool marker');
  assert.ok(!markers.has(marker),'duplicate tool marker');markers.set(marker,nested);}
 assert.equal(markers.size,6,'missing tool marker');
 const instance=one(markers.get(0xc000005e),2,2);
 const text=one(fields(raw,instance.begin,instance.end),5,2);
 assert.equal(text.value.toString('utf8'),`OfxImageEffectContextFilter_${oldId}_1`,'instance/version binding mismatch');
 const wrapper=one(markers.get(0xc0000087),2,2);
 const container=one(fields(raw,wrapper.begin,wrapper.end),21,2);
 return {offset:text.begin+28,length:36,container:Buffer.from(container.value)};
}
export function sanitizeIdentity(raw,oldId,newId=anonymousClipId){
 const info=identityRange(raw,oldId);assert.match(newId,/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
 const result=Buffer.from(raw);Buffer.from(newId).copy(result,info.offset);
 verifyIdentityDelta(raw,result,oldId,newId);
 const masked=Buffer.from(raw);masked.fill(0,info.offset,info.offset+36);
 return {raw:result,offset:info.offset,length:36,non_identity_sha256:hash(masked),parameter_container_sha256:hash(info.container)};
}
export function verifyIdentityDelta(before,after,oldId,newId=anonymousClipId){
 const a=identityRange(before,oldId),b=identityRange(after,newId);assert.equal(a.offset,b.offset);assert.equal(before.length,after.length);
 assert.deepEqual(a.container,b.container,'OFX parameter bytes changed');
 assert.deepEqual(before.subarray(0,a.offset),after.subarray(0,a.offset),'nonidentity bytes changed');
 assert.deepEqual(before.subarray(a.offset+36),after.subarray(a.offset+36),'nonidentity bytes changed');
}

export function validateNode(parsed,profile){
 assert.ok(Object.hasOwn(mappings,profile),'unknown profile');
 assert.equal(parsed.nodes?.length,1,'exactly one CST node required');
 const node=parsed.nodes[0];
 assert.equal(node.enabled,true);assert.equal(node.keyframed,false);
 assert.deepEqual(node.correctors,[],'additional correctors unsupported');
 assert.deepEqual(node.params,neutral,'nonneutral decoded correction rejected');
 assert.equal(node.ofxTools?.length,1,'exactly one plugin required');
 const fx=node.ofxTools[0];assert.equal(fx.pluginId,plugin);assert.equal(fx.enabled,true);
 assert.deepEqual(Object.keys(fx.params).sort(),['doFwdOOTF','doInvOOTF','gmType','inputColorSpace','inputGamma','outputColorSpace','outputGamma','resolvefxVersion'].sort());
 const [space,gamma]=mappings[profile];
 assert.equal(fx.params.inputColorSpace,space);assert.equal(fx.params.inputGamma,gamma);
 assert.equal(fx.params.outputColorSpace,'REC709_COLORSPACE');assert.equal(fx.params.outputGamma,'TWOPOINTFOUR_GAMMA');
 assert.equal(fx.params.resolvefxVersion,'3.2');assert.equal(fx.params.gmType,'GM_RCM_1');
 assert.equal(fx.params.doFwdOOTF,null);assert.equal(fx.params.doInvOOTF,null);
 assert.ok(Buffer.isBuffer(node._rawToolList)&&node._rawToolList.length>0,'native tool bytes required');
 assert.ok(node._rawToolList.length<=4096,'oversized tool container');
 assert.equal(node._rawToolList.indexOf(Buffer.from([0xff,0xd8,0xff])),-1,'JPEG bytes in plugin container');
 return node;
}

export async function extractTemplate(content,profile){
 const {generateMultiNodeDRX}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-generator.js');
 assert.ok(Buffer.byteLength(content)<=128*1024,'input DRX size limit');
 const parsed=await parseDRXContent(content),node=validateNode(parsed,profile);
 const ids=[...content.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)];assert.equal(ids.length,1);
 const sanitized=sanitizeIdentity(node._rawToolList,ids[0][1]);
 // Only native plugin bytes cross this boundary. Fresh neutral corrector and
 // fresh graph discard all other source Body fields, IDs and track versions.
 let output=await generateMultiNodeDRX([{label:'Source technical CST',enabled:true,
  params:{space:'drx',...neutral},_rawToolList:sanitized.raw}],[],{
  label:'Source technical CST',sourceTimeline:'Anonymous source color template',
  sourceTC:'00:00:00:00',recordTC:'00:00:00:00',width:1920,height:1080});
 // Stable anonymous outer identities; no source identity/time is retained.
 let index=0;output=output.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`)
  .replace(/<CreateTime>[^<]*<\/CreateTime>/,'<CreateTime>2000-01-01T00:00:00.000</CreateTime>');
 const after=await parseDRXContent(output),fresh=validateNode(after,profile);
 assert.equal(output.match(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/)[1],anonymousClipId);
 verifyIdentityDelta(node._rawToolList,fresh._rawToolList,ids[0][1]);
 assert.ok(!/(?:GalleryPath>[^<]|Thumnail|Thumbnail|<Buffer>|\/Users\/|\/Volumes\/|ffd8ffe0)/i.test(output),'private media metadata retained');
 const oldIds=[...content.matchAll(/DbId="([^"]+)"/g)].map(m=>m[1]);
 for(const id of oldIds)if(!/^00000000-0000-0000-0000-00000000000[123]$/.test(id))assert.ok(!output.includes(id),'source identity retained');
 for(const value of [parsed.sourceTimeline,parsed.label])if(value&&!['Source technical CST','Anonymous source color template'].includes(value))assert.ok(!output.includes(value),'source label retained');
 for(const encoding of ['utf8','utf16le']){
  const text=fresh._rawToolList.toString(encoding);
  const maskedText=text.replace(anonymousClipId,'');
  assert.ok(!/\/Users\/|\/Volumes\/|\.gallery|ffd8ffe0|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i.test(maskedText),'private data in tool bytes');
 }
 return {content:output,tool_sha256:hash(fresh._rawToolList),identity_delta:{offset:sanitized.offset,length:36,
  replacement_clip_version:anonymousClipId,non_identity_sha256:sanitized.non_identity_sha256,parameter_container_sha256:sanitized.parameter_container_sha256}};
}

export async function authorTemplates(outputDir,inputs){
 const profiles=Object.keys(mappings);assert.deepEqual(Object.keys(inputs).sort(),profiles.sort());
 const assets=[];
 for(const profile of profiles){
  const stat=await fs.lstat(inputs[profile]);assert.ok(stat.isFile()&&!stat.isSymbolicLink());assert.ok(stat.size<=128*1024);
  const original=await fs.readFile(inputs[profile],'utf8');
  const result=await extractTemplate(original,profile);
  assets.push({profile,file:`${profile}.drx`,result});
 }
 // Exclusive directory creation occurs only after all inputs validate.
 await fs.mkdir(outputDir,{recursive:false});
 for(const asset of assets)await fs.writeFile(path.join(outputDir,asset.file),asset.result.content,{flag:'wx'});
 const manifest={schema_version:1,status:'offline_verified_pending_native_apply',packaging_allowed:false,target_pipeline:'rec709_gamma24_sdr',native_apply_verified:false,
  verification_scope:'offline_single_CST_identity_only_delta_other_tool_bytes_preserved_anonymous_envelope',
  limitations:['Decoded native OOTF null values are not interpreted or reconstructed.',
   'Historical Apple native labels do not establish an independent Apple Log2 transfer function.',
   'No HDR/PQ or Resolve application acceptance.'],
  assets:assets.map(a=>({profile:a.profile,file:a.file,sha256:hash(a.result.content),
   tool_sha256:a.result.tool_sha256,identity_delta:a.result.identity_delta,native_apply_verified:false}))};
 await fs.writeFile(path.join(outputDir,'manifest.json'),JSON.stringify(manifest,null,2)+'\n',{flag:'wx'});
 return manifest;
}
if(process.argv[1]&&await fs.realpath(process.argv[1]).catch(()=>null)===await fs.realpath(fileURLToPath(import.meta.url))){
 assert.equal(process.argv.length,5,'usage: OUT SONY.drx APPLE.drx');
 const result=await authorTemplates(path.resolve(process.argv[2]),{
  sony_sgamut3cine_slog3:process.argv[3],apple_native_log2_space_log_gamma:process.argv[4]});
 console.log(JSON.stringify({assets:result.assets.length,native_apply_verified:false}));
}
