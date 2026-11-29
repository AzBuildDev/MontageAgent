/** Author bounded, unverified HDR candidates from a pinned native CST tool. */
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fields, sanitizeIdentity, validateNode} from './source_color_template.mjs';

const require=createRequire(import.meta.url);
const {parseDRXContent}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js');
const {generateMultiNodeDRX}=require('../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-generator.js');
const profiles={
  sony_sgamut3cine_slog3: {inputColorSpace:'SGAMUT3CINE_COLORSPACE',inputGamma:'SONY_SLOG3_GAMMA',doFwdOOTF:1},
  tagged_rec709: {inputColorSpace:'REC709_COLORSPACE',inputGamma:'REC709_GAMMA',doFwdOOTF:0},
};
const sourceRecipe={...profiles.sony_sgamut3cine_slog3,outputColorSpace:'REC709_COLORSPACE',outputGamma:'TWOPOINTFOUR_GAMMA'};
const one=(values,field,wire)=>{
  const matched=values.filter(value=>value.field===field);
  assert.equal(matched.length,1,'Ambiguous CST field');
  assert.equal(matched[0].wire,wire,'Unexpected CST field type');
  return matched[0];
};

function varint(value){
  const bytes=[];
  do {
    const low=value%128;
    value=Math.floor(value/128);
    bytes.push(low+(value?128:0));
  } while(value);
  return Buffer.from(bytes);
}

function replaceDelimited(buffer,field,next){
  assert.equal(field.wire,2);
  const width=varint(field.value.length).length;
  return Buffer.concat([buffer.subarray(0,field.begin-width),varint(next.length),next,buffer.subarray(field.end)]);
}

function renderToolContainer(raw,transform){
  const entries=fields(raw).filter(entry=>entry.field===1 && entry.wire===2
    && one(fields(entry.value),1,0).value===0xc0000087);
  assert.equal(entries.length,1,'Exactly one native CST container is required');
  const root=entries[0], wrapper=one(fields(root.value),2,2), container=one(fields(wrapper.value),21,2);
  const updated=transform(container.value);
  const changedWrapper=replaceDelimited(wrapper.value,container,updated);
  return replaceDelimited(raw,root,replaceDelimited(root.value,wrapper,changedWrapper));
}

function replaceParam(raw, name, before, after){
  return renderToolContainer(raw,container=>{
    const named=fields(container).filter(entry=>entry.field===5 && entry.wire===2
      && one(fields(entry.value),1,2).value.toString()===name);
    assert.equal(named.length,1,'Ambiguous CST parameter');
    const entry=named[0], value=one(fields(entry.value),2,2);
    let changed;
    if(typeof before==='string'){
      const text=one(fields(value.value),5,2);
      assert.equal(text.value.toString(),before,'Unexpected CST source value');
      changed=replaceDelimited(value.value,text,Buffer.from(after));
    }else{
      const flag=one(fields(value.value),3,0);
      assert.equal(flag.value,before,'Unexpected CST OOTF value');
      changed=Buffer.concat([value.value.subarray(0,flag.begin),varint(after),value.value.subarray(flag.end)]);
    }
    return replaceDelimited(container,entry,replaceDelimited(entry.value,value,changed));
  });
}

export async function authorHdrCandidate(content,profile){
  assert.ok(Object.hasOwn(profiles,profile),'Unsupported HDR candidate source profile');
  assert.ok(Buffer.byteLength(content)<=128*1024,'Oversized CST prototype');
  const parsed=await parseDRXContent(content);
  const node=validateNode(parsed,'sony_sgamut3cine_slog3');
  const requested={...profiles[profile],outputColorSpace:'REC2020_COLORSPACE',outputGamma:'PQ_GAMMA'};
  let tool=node._rawToolList;
  for(const name of Object.keys(requested)){
    tool=replaceParam(tool,name,sourceRecipe[name],requested[name]);
  }
  let restored=tool;
  for(const name of Object.keys(requested)){
    restored=replaceParam(restored,name,requested[name],sourceRecipe[name]);
  }
  assert.deepEqual(restored,node._rawToolList,'CST candidate modified opaque tool bytes');
  let contentOut=await generateMultiNodeDRX([{
    label:'HDR technical candidate',enabled:true,params:{space:'drx',...node.params},_rawToolList:tool,
  }],[],{label:'HDR technical candidate',sourceTimeline:'Anonymous HDR candidate',
    sourceTC:'00:00:00:00',recordTC:'00:00:00:00',width:1920,height:1080});
  let index=0;
  contentOut=contentOut.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`)
    .replace(/<CreateTime>[^<]*<\/CreateTime>/,'<CreateTime>2000-01-01T00:00:00.000</CreateTime>');
  const check=await parseDRXContent(contentOut);
  assert.equal(check.nodes.length,1);
  const final=check.nodes[0];
  assert.equal(final.enabled,true);
  assert.equal(final.keyframed,false);
  assert.deepEqual(final.correctors,[]);
  assert.deepEqual(final.params,node.params);
  assert.deepEqual(final._rawToolList,tool);
  assert.equal(final.ofxTools.length,1);
  const parsedParams={...node.ofxTools[0].params,...requested,doFwdOOTF:null};
  assert.deepEqual(final.ofxTools[0],{...node.ofxTools[0],params:parsedParams});
  return {content:contentOut,requested,tool_bytes_preserved_except_named_parameters:true,native_verified:false};
}

export async function verifyHdrCandidateTool(template,actual){
  const expected=(await parseDRXContent(template)).nodes;
  const found=(await parseDRXContent(actual)).nodes;
  assert.equal(expected.length,1);
  assert.equal(found.length,1);
  const node=found[0];
  assert.equal(node.enabled,true);
  assert.equal(node.keyframed,false);
  assert.deepEqual(node.ofxTools,expected[0].ofxTools);
  const ids=[...actual.matchAll(/<pClipFullVer>\s*<ListMgt::LmVersion DbId="([^"]+)"/g)];
  assert.equal(ids.length,1);
  const normalized=sanitizeIdentity(node._rawToolList,ids[0][1]);
  assert.deepEqual(normalized.raw,expected[0]._rawToolList,'Native HDR CST tool bytes differ');
  return {native_tool_bytes_verified:true,rendered_pixels_verified:false};
}

export async function authorRec709ToneMappingTrial(content,destinationNits=203){
  assert.ok(Number.isInteger(destinationNits)&&destinationNits>=203&&destinationNits<=1000,
    'Rec.709 trial maximum must stay within the bounded calibration range');
  const original=await authorHdrCandidate(content,'tagged_rec709');
  const node=(await parseDRXContent(original.content)).nodes[0];
  const parameters={tmType:'TM_RCM_1',isSrcLumMaxCustomEnabled:true,srcLumMax:10000,
    isDstLumMaxCustomEnabled:true,dstLumMax:destinationNits};
  function delimited(field,value){
    return Buffer.concat([varint(field*8+2),varint(value.length),value]);
  }
  function encode(value){
    if(typeof value==='string') return delimited(5,Buffer.from(value));
    if(typeof value==='boolean') return Buffer.from([3*8,Number(value)]);
    const number=Buffer.alloc(8);
    number.writeDoubleLE(value);
    return Buffer.concat([Buffer.from([2*8+1]),number]);
  }
  const added=Buffer.concat(Object.entries(parameters).map(([name,value])=>delimited(5,Buffer.concat([
    delimited(1,Buffer.from(name)),delimited(2,encode(value)),
  ]))));
  const tool=renderToolContainer(node._rawToolList,body=>Buffer.concat([body,added]));
  assert.deepEqual(renderToolContainer(tool,body=>body.subarray(0,-added.length)),node._rawToolList);
  const template=await generateMultiNodeDRX([{
    label:'Rec.709 HDR tone mapping trial',enabled:true,params:{space:'drx',...node.params},_rawToolList:tool,
  }],[],{label:'Rec.709 HDR tone mapping trial',sourceTimeline:'Anonymous HDR chart trial',
    sourceTC:'00:00:00:00',recordTC:'00:00:00:00',width:1920,height:1080});
  let index=0;
  const output=template.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`);
  const parsed=(await parseDRXContent(output)).nodes[0];
  assert.deepEqual(parsed._rawToolList,tool);
  assert.deepEqual(parsed.ofxTools[0].params,{...node.ofxTools[0].params,...parameters,
    isSrcLumMaxCustomEnabled:null,isDstLumMaxCustomEnabled:null});
  return {content:output,requested:parameters,native_verified:false};
}

export async function authorRec709LinearWhiteTrial(content,masterGain=203/10000){
  assert.ok(Number.isFinite(masterGain)&&masterGain>0&&masterGain<=1,'HDR trial gain is outside the calibration range');
  const node=validateNode(await parseDRXContent(content),'sony_sgamut3cine_slog3');
  const technicalTool=values=>{
    let raw=node._rawToolList;
    for(const [key,value] of Object.entries(values)){
      raw=replaceParam(raw,key,sourceRecipe[key],value);
    }
    return raw;
  };
  const input={inputColorSpace:'REC709_COLORSPACE',inputGamma:'TWOPOINTFOUR_GAMMA',doFwdOOTF:0,
    outputColorSpace:'REC2020_COLORSPACE',outputGamma:'LINEAR_GAMMA'};
  const output={inputColorSpace:'REC2020_COLORSPACE',inputGamma:'LINEAR_GAMMA',doFwdOOTF:0,
    outputColorSpace:'REC2020_COLORSPACE',outputGamma:'PQ_GAMMA'};
  const last=technicalTool(output);
  const firstIdentity=Buffer.from('OfxImageEffectContextFilter_00000000-0000-0000-0000-000000000002_1');
  const position=last.indexOf(firstIdentity);
  assert.ok(position>=0 && last.lastIndexOf(firstIdentity)===position,'Ambiguous CST instance index');
  last[position+firstIdentity.length-1]='3'.charCodeAt(0);
  const grade=await generateMultiNodeDRX([
    {label:'Decode SDR display light',params:{space:'drx',...node.params},_rawToolList:technicalTool(input)},
    {label:'203 nit reference white trial',params:{space:'drx',gain:{r:1,g:1,b:1,master:masterGain}}},
    {label:'Encode Rec.2020 PQ',params:{space:'drx',...node.params},_rawToolList:last},
  ],[{from:1,to:2},{from:2,to:3}],{label:'SDR white calibration trial',sourceTimeline:'Anonymous HDR chart trial',
    sourceTC:'00:00:00:00',recordTC:'00:00:00:00',width:1920,height:1080});
  let index=0;
  const anonymous=grade.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`);
  const check=await parseDRXContent(anonymous);
  assert.equal(check.nodes.length,3);
  assert.equal(check.connections.length,2);
  assert.equal(check.nodes[0].ofxTools[0].params.outputGamma,'LINEAR_GAMMA');
  assert.equal(check.nodes[2].ofxTools[0].params.outputGamma,'PQ_GAMMA');
  assert.ok(Math.abs(check.nodes[1].params.gain.master-masterGain)<1e-6);
  return {content:anonymous,master_gain:masterGain,native_verified:false};
}

/** Diagnostic display-referred curve. No approval for production clips. */
export async function authorRec709PqCurveTrial(content){
  const node=validateNode(await parseDRXContent(content),'sony_sgamut3cine_slog3');
  const gamut={inputColorSpace:'REC709_COLORSPACE',inputGamma:'TWOPOINTFOUR_GAMMA',doFwdOOTF:0,
    outputColorSpace:'REC2020_COLORSPACE',outputGamma:'TWOPOINTFOUR_GAMMA'};
  let tool=node._rawToolList;
  for(const [name,value] of Object.entries(gamut)){
    tool=replaceParam(tool,name,sourceRecipe[name],value);
  }
  const pq=signal=>{
    if(signal===0) return 0;
    const p=Math.pow(.0203*Math.pow(signal,2.4),2610/16384);
    return Math.pow((3424/4096+(2413/128)*p)/(1+(2392/128)*p),2523/32);
  };
  const points=Array.from({length:33},(_,index)=>{
    const x=index===32?1022/1023:index/32;
    return {x,y:pq(x)};
  });
  const grade=await generateMultiNodeDRX([
    {label:'Rec.709 to Rec.2020 gamut',params:{space:'drx',...node.params},_rawToolList:tool},
    {label:'Display light to 203 nit PQ trial',params:{space:'drx',customCurves:{r:points,g:points,b:points}}},
  ],[{from:1,to:2}],{label:'SDR display-referred PQ curve trial',sourceTimeline:'Anonymous HDR chart trial',
    sourceTC:'00:00:00:00',recordTC:'00:00:00:00',width:1920,height:1080});
  let index=0;
  const anonymous=grade.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`);
  const check=await parseDRXContent(anonymous);
  assert.equal(check.nodes.length,2);
  assert.equal(check.connections.length,1);
  assert.equal(check.nodes[0].ofxTools[0].params.outputGamma,'TWOPOINTFOUR_GAMMA');
  return {content:anonymous,curve_samples:points,native_verified:false};
}

/** Technical gain for display-referred Rec.709 in the verified RCM working space. */
export async function authorManagedRec709Exposure(){
  const exposureStops=Math.log2(203/100);
  const content=await authorManagedHdrGrade('HDR reference white calibration',{hdrGlobal:{exposure:exposureStops}});
  return {content,exposure_stops:exposureStops,native_verified:false};
}

/** Preserves the neutral response tested through code 941 in the Sony RCM probe. */
export async function authorManagedSlog3HighlightGrade(){
  const exposureStops=-2.1;
  const content=await authorManagedHdrGrade('S-Log3 highlight calibration',{hdrSpecular:{exposure:exposureStops}});
  return {content,specular_exposure_stops:exposureStops,native_verified:false};
}

export async function authorManagedSlog3PeakRevision(){
  const exposureStops=-2.25;
  const content=await authorManagedHdrGrade('S-Log3 peak revision',{hdrSpecular:{exposure:exposureStops}});
  return {content,specular_exposure_stops:exposureStops,native_verified:false};
}

export async function authorManagedSlog3ExposureRevision(){
  const exposureStops=-.065;
  const content=await authorManagedHdrGrade('S-Log3 peak revision',
    {hdrSpecular:{exposure:-2.1},hdrGlobal:{exposure:exposureStops}});
  return {content,exposure_stops:exposureStops,native_verified:false};
}

async function authorManagedHdrGrade(label,params){
  const grade=await generateMultiNodeDRX([{label,params:{space:'drx',...params}}],[],
    {label,sourceTimeline:'Anonymous HDR chart trial'});
  let index=0;
  return grade.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`);
}

export async function authorManagedHdrCreative(profile,nodes){
  const technical={
    sony_sgamut3cine_slog3:{label:'S-Log3 highlight calibration',params:{hdrSpecular:{exposure:-2.1}}},
    sony_peak_revision:{label:'S-Log3 peak revision',params:{hdrSpecular:{exposure:-2.25}}},
    sony_exposure_revision:{label:'S-Log3 peak revision',
      params:{hdrSpecular:{exposure:-2.1},hdrGlobal:{exposure:-.065}}},
    rec709_scene:{label:'HDR reference white calibration',params:{hdrGlobal:{exposure:Math.log2(203/100)}}},
  };
  assert.ok(Object.hasOwn(technical,profile),'Unsupported technical node prototype');
  assert.deepEqual(nodes.map(node=>node.label),['HDR Creative Palette','HDR Creative Density']);
  const base=technical[profile];
  const grade=await generateMultiNodeDRX([{...base,params:{space:'drx',...base.params}},...nodes],
    [{from:1,to:2},{from:2,to:3}],{label:'HDR Creative look',sourceTimeline:'Anonymous HDR creative'});
  let index=0;
  return {content:grade.replace(/DbId="[^"]*"/g,()=>`DbId="00000000-0000-0000-0000-${String(++index).padStart(12,'0')}"`)};
}

