// Local DRX codec entry point. No MCP server, Resolve or network connection.
import {drxTool} from '../vendor/davinci-resolve-mcp/resolve-advanced/server/tools/drx.mjs';
import fs from 'node:fs/promises';
let raw='';
for await (const chunk of process.stdin) {
  raw+=chunk;
  if(Buffer.byteLength(raw)>1024*1024) throw Error('DRX request exceeds bound');
}
const request=JSON.parse(raw);
if(!['parse','merge','author_hdr_candidate','author_managed_hdr_candidate','author_managed_hdr_creative','verify_hdr_candidate'].includes(request.action)) throw Error('Unsupported offline DRX operation');
const authoring=request.action==='author_hdr_candidate';
const managedAuthoring=request.action==='author_managed_hdr_candidate';
const creativeAuthoring=request.action==='author_managed_hdr_creative';
const verifying=request.action==='verify_hdr_candidate';
const outputPath=authoring||managedAuthoring||creativeAuthoring||request.action==='merge' ? request.args?.outputPath : null;
if((authoring||managedAuthoring||creativeAuthoring)&&!outputPath) throw Error('HDR candidate requires a scoped output path');
if(outputPath) {
  request.args={...request.args};
  delete request.args.outputPath;
}
// The codec's legacy diagnostic output must never contaminate JSON transport.
const originalLog=console.log;
let value;
try {
  console.log=()=>{};
  if(authoring){
    const {authorHdrCandidate}=await import('./source_color_hdr_template.mjs');
    value=await authorHdrCandidate(request.args.baseContent,request.args.profile);
  }else if(managedAuthoring){
    const {authorManagedRec709Exposure,authorManagedSlog3HighlightGrade,
      authorManagedSlog3PeakRevision,authorManagedSlog3ExposureRevision}=await import('./source_color_hdr_template.mjs');
    const authors={sony_sgamut3cine_slog3:authorManagedSlog3HighlightGrade,
      rec709_display:authorManagedRec709Exposure,rec709_scene:authorManagedRec709Exposure,
      sony_peak_revision:authorManagedSlog3PeakRevision,sony_exposure_revision:authorManagedSlog3ExposureRevision};
    if(!Object.hasOwn(authors,request.args.profile)) throw Error('Unsupported managed HDR grade profile');
    value=await authors[request.args.profile]();
  }else if(creativeAuthoring){
    const {authorManagedHdrCreative}=await import('./source_color_hdr_template.mjs');
    value=await authorManagedHdrCreative(request.args.profile,request.args.nodes);
  }else if(verifying){
    const {verifyHdrCandidateTool}=await import('./source_color_hdr_template.mjs');
    const [template,actual]=await Promise.all(['basePath','drxPath'].map(key=>fs.readFile(request.args[key],'utf8')));
    value=await verifyHdrCandidateTool(template,actual);
  }else{
    value=await drxTool.handler(request);
  }
} finally {
  console.log=originalLog;
}
if(outputPath) {
  if(typeof value.content!=='string' || Buffer.byteLength(value.content)>16*1024*1024)
    throw Error('Missing or oversized merged DRX');
  const handle=await fs.open(outputPath,'wx',0o600);
  try {await handle.writeFile(value.content);await handle.sync();}
  finally {await handle.close();}
  value=managedAuthoring
    ? {outputPath,bytes:Buffer.byteLength(value.content),native_verified:value.native_verified,
       exposure_stops:value.specular_exposure_stops??value.exposure_stops}
    : authoring
    ? {outputPath,bytes:Buffer.byteLength(value.content),requested:value.requested,
       tool_bytes_preserved_except_named_parameters:value.tool_bytes_preserved_except_named_parameters,
       native_verified:value.native_verified}
    : {outputPath,bytes:Buffer.byteLength(value.content),...(value.warnings?{warnings:value.warnings}:{})};
}
const output=JSON.stringify(value);
if(Buffer.byteLength(output)>32*1024*1024) throw Error('DRX result exceeds bound');
process.stdout.write(output);
