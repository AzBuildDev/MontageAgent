import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import {createRequire} from 'node:module';
import {drxTool} from '../server/tools/drx.mjs';
const require=createRequire(import.meta.url);
const {parseDRXContent}=require('../vendor/drx-codec/drx-parser.js');
const {generateMultiNodeDRX}=require('../vendor/drx-codec/drx-generator.js');
const call=(action,args)=>drxTool.handler({action,args});
const fixture=await fs.readFile(new URL('./fixtures/native-cst-v32.drx',import.meta.url),'utf8');
const trim={label:'Shot balance',params:{space:'drx',gain:{r:1.01,g:1,b:0.99,master:1},offset:{r:0,g:0,b:0}}};

test('native CST merge retains complete tool bytes, including undecoded boolean flags',async()=>{
 const before=await parseDRXContent(fixture);
 assert.equal(before.nodes[0].ofxTools[0].params.doFwdOOTF,null);
 assert.ok(Buffer.isBuffer(before.nodes[0]._rawToolList));
 assert.equal(Object.keys(before.nodes[0]).includes('_rawToolList'),false);
 const merged=await call('merge',{baseContent:fixture,newNodes:[trim]});
 const after=await parseDRXContent(merged.content);
 assert.equal(after.nodes.length,2);
 assert.deepEqual(after.nodes[0]._rawToolList,before.nodes[0]._rawToolList);
 assert.deepEqual(after.nodes[0].ofxTools,before.nodes[0].ofxTools);
 assert.equal(after.nodes[1].ofxTools,undefined);
 assert.ok(Math.abs(after.nodes[1].params.gain.r-1.01)<1e-6);
});

test('cached native parse still retains bytes across successive merges',async()=>{
 const a=await call('merge',{baseContent:fixture,newNodes:[trim]});
 const b=await call('merge',{baseContent:a.content,newNodes:[trim]});
 const before=await parseDRXContent(fixture),after=await parseDRXContent(b.content);
 assert.equal(after.nodes.length,3);
 assert.deepEqual(after.nodes[0]._rawToolList,before.nodes[0]._rawToolList);
});

test('merge preserves multiple plugin instances and a disabled instance without duplicating them into new nodes',async()=>{
 const native=await parseDRXContent(fixture);
 // Build a disabled native tool envelope directly: the authoring encoder's
 // supported subset always enables new plugins, so it cannot supply this case.
 const vi=n=>{const a=[];do{let b=n&127;n>>>=7;if(n)b|=128;a.push(b);}while(n);return Buffer.from(a);};
 const v=(f,n)=>Buffer.concat([vi(f*8),vi(n)]);
 const bytes=(f,b)=>Buffer.concat([vi(f*8+2),vi(b.length),b]);
 const text=(f,s)=>bytes(f,Buffer.from(s));
 const disabled=bytes(1,bytes(2,bytes(21,Buffer.concat([v(1,0x4F4659),text(2,'test.unknown.plugin'),text(3,'other-instance'),v(4,0),bytes(5,Buffer.concat([text(1,'opaqueEnum'),bytes(2,text(5,'vendor-specific'))]))]))));
 const tools=Buffer.concat([native.nodes[0]._rawToolList,disabled]);
 const base=await generateMultiNodeDRX([{id:1,params:{},_rawToolList:tools}],[],{});
 const before=await parseDRXContent(base);assert.equal(before.nodes[0].ofxTools.length,2);assert.equal(before.nodes[0].ofxTools[1].enabled,false);
 const merged=await call('merge',{baseContent:base,newNodes:[trim]});
 const after=await parseDRXContent(merged.content);
 assert.deepEqual(after.nodes[0]._rawToolList,tools);
 assert.deepEqual(after.nodes[0].ofxTools,before.nodes[0].ofxTools);
 assert.equal(after.nodes[1].ofxTools,undefined);
});

test('scalar-only grades and newly authored OFX nodes retain their existing behavior',async()=>{
 const base=await call('generate',{gradeParams:{space:'drx',gain:{r:1.05,g:1,b:1,master:1}}});
 const merged=await call('merge',{baseContent:base.content,newNodes:[{params:{space:'drx',ofx:{pluginId:'test.new.plugin',params:{amount:0.25}}}}]});
 const after=await parseDRXContent(merged.content);
 assert.ok(Math.abs(after.nodes[0].params.gain.r-1.05)<1e-6);
 assert.equal(after.nodes[0].ofxTools,undefined);
 assert.equal(after.nodes[1].ofxTools[0].pluginId,'test.new.plugin');
});
