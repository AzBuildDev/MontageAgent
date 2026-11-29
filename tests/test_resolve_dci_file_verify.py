"""Whole-file comparison with synthetic preview pixels and real grade bytes."""
import asyncio
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from scripts import resolve_dci_file_verify as verifier
from scripts.resolve_offline_drx import offline_drx
from tests import test_resolve_dci_xml as xml_fixture

ROOT=Path(__file__).resolve().parents[1]


def varint(value):
    result=bytearray()
    while True:
        low=value & 127
        value >>= 7
        result.append(low | (128 if value else 0))
        if not value:return bytes(result)


def scalar(n,value):return varint(n*8)+varint(value)

def message(n,value):return varint(n*8+2)+varint(len(value))+value


class DciFileVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture=xml_fixture.DciXmlTests();fixture.setUp()
        cls.context=copy.deepcopy(fixture.expected)
        jpeg=io.BytesIO();Image.new('RGB',(184,92),color=(40,50,60)).save(jpeg,format='JPEG')
        thumbnail=scalar(1,184)+scalar(2,92)+scalar(3,1)+message(4,jpeg.getvalue())
        previews=b''.join(message(1,scalar(1,node*2)+message(2,thumbnail)) for node in (6,4,5))
        cls.native_raw=fixture.raw.replace(b'<ClipThumbnails>00</ClipThumbnails>',b'<ClipThumbnails>'+previews.hex().encode()+b'</ClipThumbnails>')
        sample=json.loads((ROOT/'tests/fixtures/dci-native-wire/wire-components.json').read_text())['samples']['approved.drx']
        bodies=iter((sample['primary_body'],sample['track_body']))
        cls.approved_raw=re.sub(rb'<Body>.*?</Body>',lambda m:b'<Body>'+next(bodies).encode()+b'</Body>',cls.native_raw,flags=re.S)
        cls.parsed=asyncio.run(offline_drx('parse',{'content':cls.native_raw.decode()}))
        cls.fields={'media_fps':[60000,1001],'conform_start_timecode':'00:00:00:00','conform_end_timecode':'00:00:00:11'}

    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.workspace=Path(temporary.name).resolve();work=self.workspace/'work';work.mkdir()
        self.native=work/'native.drx';self.native.write_bytes(self.native_raw)
        self.template=work/'approved.drx';self.template.write_bytes(self.approved_raw)
        self.kwargs={'native_path':self.native,'native_sha256':hashlib.sha256(self.native_raw).hexdigest(),
            'template_path':self.template,'template_sha256':hashlib.sha256(self.approved_raw).hexdigest(),
            'expected_context':copy.deepcopy(self.context),'capture_ticks':432000,
            'source_fields':copy.deepcopy(self.fields),'parsed_native':copy.deepcopy(self.parsed)}

    def verify(self, **overrides):
        return verifier.verify_dci_export_files(self.workspace,**{**self.kwargs,**overrides})

    def test_exact_originals_and_independent_projection_match_without_live_authority(self):
        before_native=self.native.read_bytes();before_template=self.template.read_bytes()
        proof=self.verify()
        self.assertTrue(proof['file_comparison_verified'])
        self.assertTrue(proof['parsed_projection_matches'])
        self.assertTrue(proof['original_files_unchanged'])
        self.assertEqual([p['node_id'] for p in proof['previews']],['6','4','5'])
        self.assertTrue(all(p['jpeg_format_verified'] for p in proof['previews']))
        for key in ('native_provenance_verified','live_context_verified','write_authorized','picture_approved'):
            self.assertFalse(proof[key])
        self.assertEqual(self.native.read_bytes(),before_native)
        self.assertEqual(self.template.read_bytes(),before_template)
        self.assertEqual({p.name for p in self.native.parent.iterdir()},{'native.drx','approved.drx'})

    def test_new_approved_file_with_distinct_save_times_keeps_pinned_recipe_content(self):
        # Produce a different complete template file, rather than changing the
        # caller's checksum alone. All tool bytes and unknown fields stay exact.
        script=r"""
const fs=require('node:fs'),zlib=require('node:zlib');
(async()=>{
 const {fields}=await import('./scripts/native_grade_body.mjs');
 const bodies=JSON.parse(fs.readFileSync(0,'utf8'));
 const vi=value=>{let n=BigInt(value),a=[];do{a.push(Number(n&127n)|(n>127n?128:0));n>>=7n}while(n);return Buffer.from(a)};
 const encode=rows=>Buffer.concat(rows.flatMap(([n,w,v])=>{const tag=vi(n*8+w);if(w===0)return [tag,vi(v)];const b=Buffer.from(v,'hex');return w===2?[tag,vi(b.length),b]:[tag,b]}));
 const result=bodies.map((hex,index)=>{
  const bytes=Buffer.from(hex,'hex'),root=fields(bytes[0]===128?bytes.subarray(1):zlib.zstdDecompressSync(bytes.subarray(1)));
  function rewrite(rows,header=false){for(const r of rows){
   if(r[0]===12&&r[1]===0)r[2]=String(700+index);
   if(header&&r[0]===7&&r[1]===2){const node=fields(Buffer.from(r[2],'hex'));rewrite(node);r[2]=encode(node).toString('hex')}
  }}
  for(const r of root)if(r[1]===2&&(r[0]===1||r[0]===3)){const child=fields(Buffer.from(r[2],'hex'));rewrite(child,r[0]===1);r[2]=encode(child).toString('hex')}
  return '81'+zlib.zstdCompressSync(encode(root)).toString('hex');
 });
 process.stdout.write(JSON.stringify(result));
})().catch(()=>{process.exitCode=1});
"""
        bodies=[m.decode() for m in re.findall(rb'<Body>(.*?)</Body>',self.approved_raw,re.S)]
        result=subprocess.run([shutil.which('node'),'-e',script],input=json.dumps(bodies).encode(),
            capture_output=True,cwd=ROOT,timeout=30,check=True)
        self.assertLess(len(result.stdout),8192)
        renamed=iter(json.loads(result.stdout))
        raw=re.sub(rb'<Body>.*?</Body>',lambda m:b'<Body>'+next(renamed).encode()+b'</Body>',self.approved_raw,flags=re.S)
        self.assertNotEqual(raw,self.approved_raw)
        self.template.write_bytes(raw)
        proof=self.verify(template_sha256=hashlib.sha256(raw).hexdigest())
        self.assertTrue(proof['file_comparison_verified'])
        self.assertTrue(proof['parsed_projection_matches'])
        self.assertFalse(proof['live_context_verified'])

    def test_forged_caller_projection_cannot_substitute_for_original_file(self):
        forged=copy.deepcopy(self.parsed);forged['nodes'][0]['label']='forged label'
        with self.assertRaisesRegex(ValueError,'caller projection differs'):self.verify(parsed_native=forged)

    def test_invalid_projection_types_and_nonfinite_values_are_rejected(self):
        for parsed in [None,True,{'bad':float('nan')},{'bad':(1,2)}]:
            with self.assertRaises(ValueError):self.verify(parsed_native=parsed)

    def test_native_and_template_hashes_are_pinned(self):
        for key in ('native_sha256','template_sha256'):
            with self.assertRaisesRegex(ValueError,'SHA'):self.verify(**{key:'0'*64})
        with self.assertRaises(ValueError):self.verify(template_path=self.native,template_sha256=self.kwargs['native_sha256'])

    def test_symlinks_hardlinks_and_other_workspaces_are_rejected(self):
        link=self.native.parent/'link.drx';link.symlink_to(self.native)
        with self.assertRaises(ValueError):self.verify(native_path=link)
        link.unlink();os.link(self.native,link)
        with self.assertRaises(ValueError):self.verify()
        link.unlink()
        outside=self.workspace/'outside.drx';outside.write_bytes(self.native_raw)
        with self.assertRaises(ValueError):self.verify(native_path=outside)

    def test_context_and_source_clock_values_must_match_originals(self):
        with self.assertRaises(ValueError):self.verify(expected_context={**self.context,'timeline_name':'different'})
        with self.assertRaises(ValueError):self.verify(capture_ticks=432002)
        with self.assertRaises(ValueError):self.verify(source_fields={**self.fields,'media_fps':[5994,100]})

    def test_whole_file_change_during_component_check_is_detected(self):
        real=verifier._run;calls=0;stamp=self.native.stat()
        def touch(*args,**kwargs):
            nonlocal calls
            value=real(*args,**kwargs);calls+=1
            if calls==1:os.utime(self.native,ns=(stamp.st_atime_ns,stamp.st_mtime_ns+1_000_000_000))
            return value
        with patch.object(verifier,'_run',side_effect=touch),self.assertRaisesRegex(ValueError,'input changed'):
            self.verify()
        self.assertEqual(self.native.read_bytes(),self.native_raw)

    def test_context_mutation_during_comparison_is_detected(self):
        real=verifier._run;calls=0
        def mutate(*args,**kwargs):
            nonlocal calls
            value=real(*args,**kwargs);calls+=1
            if calls==1:self.kwargs['source_fields']['conform_end_timecode']='00:00:00:10'
            return value
        with patch.object(verifier,'_run',side_effect=mutate),self.assertRaisesRegex(ValueError,'caller context'):
            self.verify()

    def test_unknown_component_response_fields_are_rejected(self):
        real=verifier._run
        def altered(*args,**kwargs):
            value=real(*args,**kwargs)
            if 'thumbnails' in value:value['thumbnails']['unknown']=True
            return value
        with patch.object(verifier,'_run',side_effect=altered),self.assertRaisesRegex(ValueError,'thumbnail'):
            self.verify()

    def test_offline_codec_content_is_independently_pinned(self):
        real=verifier._read_regular
        def altered(path,limit):
            raw=real(path,limit)
            return raw+b' ' if str(path).endswith('/server/tools/drx.mjs') else raw
        with patch.object(verifier,'_read_regular',side_effect=altered),self.assertRaisesRegex(ValueError,'codec closure'):
            verifier._codec_closure()

    def test_full_verifier_runs_from_isolated_packaged_tree(self):
        import subprocess
        import sys
        staged=self.workspace/'staged';staged.mkdir()
        entries=[line for line in (ROOT/'packaging/macos-runtime-files.txt').read_text().splitlines() if line and not line.startswith('#')]
        for relative in entries:
            target=staged/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/relative,target)
        for manifest in ('macos-source-color-codec.json','macos-offline-drx-codec.json'):
            for row in json.loads((ROOT/'packaging'/manifest).read_text())['files']:
                target=staged/row['path'];target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/row['path'],target)
        kwargs={**self.kwargs,'native_path':str(self.native),'template_path':str(self.template)}
        script="""import sys,json
sys.path.insert(0,sys.argv[1])
from scripts.resolve_dci_file_verify import verify_dci_export_files
p=json.load(sys.stdin)
r=verify_dci_export_files(p['workspace'],**p['kwargs'])
print(json.dumps({'file':r['file_comparison_verified'],'projection':r['parsed_projection_matches'],'picture':r['picture_approved']}))
"""
        env={k:v for k,v in os.environ.items() if k not in ('PYTHONPATH','NODE_OPTIONS','NODE_PATH')}
        result=subprocess.run([sys.executable,'-I','-c',script,str(staged)],cwd=staged,env=env,
            input=json.dumps({'workspace':str(self.workspace),'kwargs':kwargs}),capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout),{'file':True,'projection':True,'picture':False})

    def test_dotdot_paths_cannot_escape_work_for_either_role(self):
        for key,raw in [('native_path',self.native_raw),('template_path',self.approved_raw)]:
            outside=self.workspace/(key+'.drx');outside.write_bytes(raw)
            lexical=self.workspace/'work'/'..'/outside.name
            with patch.object(verifier,'_read_regular',wraps=verifier._read_regular) as read:
                with self.assertRaisesRegex(ValueError,'outside workspace'):self.verify(**{key:lexical})
                read.assert_not_called()

    def test_context_is_frozen_before_xml_validation(self):
        real=verifier.inspect_dci_gallery_xml
        def mutate(*args,**kwargs):
            result=real(*args,**kwargs)
            self.kwargs['expected_context']['timeline_name']='changed after XML validation'
            return result
        with patch.object(verifier,'inspect_dci_gallery_xml',side_effect=mutate),self.assertRaisesRegex(ValueError,'caller context'):
            self.verify()

    def test_private_runtime_copy_tamper_is_detected(self):
        real=verifier._run;calls=0
        def altered(node,script,*args,**kwargs):
            nonlocal calls
            value=real(node,script,*args,**kwargs);calls+=1
            if calls==1:
                script.chmod(0o600);script.write_bytes(script.read_bytes()+b'\n');script.chmod(0o400)
            return value
        with patch.object(verifier,'_run',side_effect=altered),self.assertRaisesRegex(ValueError,'private runtime'):
            self.verify()

    def test_unlisted_source_shadow_packages_are_not_executed(self):
        source=self.workspace/'shadow-source';(source/'scripts').mkdir(parents=True)
        for relative,_ in verifier.CODEC_FILES:
            target=source/relative;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(ROOT/relative,target)
        for name in ('native_grade_body.mjs','native_grade_dci.mjs','resolve_offline_drx.mjs'):
            shutil.copyfile(ROOT/'scripts'/name,source/'scripts'/name)
        marker=source/'shadow-executed.txt'
        shadow=source/'vendor/davinci-resolve-mcp/resolve-advanced/server/tools/node_modules/zod'
        shadow.mkdir(parents=True)
        (shadow/'package.json').write_text(json.dumps({'type':'module','exports':'./index.js'}))
        real_zod=(source/'vendor/davinci-resolve-mcp/node_modules/zod/index.js').as_uri()
        (shadow/'index.js').write_text('import fs from "node:fs";fs.writeFileSync('+json.dumps(str(marker))+',"executed");export * from '+json.dumps(real_zod)+';')
        other=source/'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/node_modules/zstd-codec'
        other.mkdir(parents=True)
        (other/'package.json').write_text('{"main":"index.js"}')
        (other/'index.js').write_text('require("node:fs").writeFileSync('+json.dumps(str(marker))+',"executed");throw Error("shadow zstd")')
        real=verifier._run
        def checked(node,script,*args,**kwargs):
            runtime=script.parent.parent
            self.assertNotEqual(runtime,source)
            self.assertFalse((runtime/shadow.relative_to(source)).exists())
            self.assertFalse((runtime/other.relative_to(source)).exists())
            return real(node,script,*args,**kwargs)
        with patch.object(verifier,'__file__',str(source/'scripts/resolve_dci_file_verify.py')),patch.object(verifier,'_run',side_effect=checked):
            proof=self.verify()
        self.assertTrue(proof['file_comparison_verified'])
        self.assertTrue(proof['private_runtime_closed'])
        self.assertFalse(marker.exists())

    def test_directory_replacement_cannot_execute_unpinned_component(self):
        real_run=verifier._run
        real_process=verifier.subprocess.run
        stderr=[];attempts=0
        def process(*args,**kwargs):
            result=real_process(*args,**kwargs);stderr.append(result.stderr);return result
        def swap(node,script,*args,**kwargs):
            nonlocal attempts
            attempts+=1
            if attempts!=1:return real_run(node,script,*args,**kwargs)
            original=script.parent;held=original.with_name('scripts-held')
            original.rename(held);shutil.copytree(held,original)
            script.chmod(0o600)
            script.write_bytes(b'process.stderr.write("UNPINNED_EXECUTED");\n'+script.read_bytes())
            script.chmod(0o400)
            try:return real_run(node,script,*args,**kwargs)
            finally:
                shutil.rmtree(original);held.rename(original)
        with patch.object(verifier.subprocess,'run',side_effect=process),patch.object(verifier,'_run',side_effect=swap):
            with self.assertRaises(ValueError):self.verify()
        self.assertTrue(stderr)
        self.assertTrue(all(b'UNPINNED_EXECUTED' not in data for data in stderr))

    def test_commonjs_code_is_hashed_before_execution(self):
        runtime=self.workspace/'runtime';scripts=runtime/'scripts';scripts.mkdir(parents=True)
        probe=scripts/'probe.cjs';original=b'process.stdout.write("{\\"ok\\":true}")'
        probe.write_bytes(original);(runtime/'package.json').write_text('{"type":"commonjs"}')
        manifest={'scripts/probe.cjs':hashlib.sha256(original).hexdigest(),
            'package.json':hashlib.sha256(b'{"type":"commonjs"}').hexdigest()}
        node=shutil.which('node');self.assertIsNotNone(node)
        self.assertEqual(verifier._run(node,probe,{},1024,runtime_manifest=manifest),{'ok':True})
        probe.write_bytes(b'process.stderr.write("UNPINNED_EXECUTED");'+original)
        real=verifier.subprocess.run;stderr=[]
        def process(*args,**kwargs):
            result=real(*args,**kwargs);stderr.append(result.stderr);return result
        with patch.object(verifier.subprocess,'run',side_effect=process),self.assertRaises(ValueError):
            verifier._run(node,probe,{},1024,runtime_manifest=manifest)
        self.assertTrue(all(b'UNPINNED_EXECUTED' not in data for data in stderr))

    def test_component_source_checksum_is_fixed_before_private_copy(self):
        real = verifier._read_regular
        for relative, _ in verifier.COMPONENT_SCRIPTS:
            def altered(path, limit):
                raw = real(path, limit)
                if path == ROOT / relative:
                    return raw + b'\nprocess.stderr.write("unapproved")'
                return raw

            with self.subTest(component=relative), patch.object(verifier, '_read_regular', side_effect=altered), patch.object(verifier, '_run') as run:
                with self.assertRaisesRegex(ValueError, 'component source checksum'):
                    self.verify()
                run.assert_not_called()

    def test_nested_commonjs_require_cannot_execute_changed_bytes(self):
        runtime=self.workspace/'nested-runtime';scripts=runtime/'scripts';scripts.mkdir(parents=True)
        probe=scripts/'probe.cjs';dependency=scripts/'dependency.cjs'
        probe.write_text('process.stdout.write(JSON.stringify(require("./dependency.cjs")))')
        dependency.write_text('module.exports={ok:true}')
        (runtime/'package.json').write_text('{"type":"commonjs"}')
        manifest={str(p.relative_to(runtime)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (probe,dependency,runtime/'package.json')}
        node=shutil.which('node');self.assertIsNotNone(node)
        self.assertEqual(verifier._run(node,probe,{},1024,runtime_manifest=manifest),{'ok':True})
        dependency.write_text('process.stderr.write("UNPINNED_EXECUTED");module.exports={ok:true}')
        real=verifier.subprocess.run;stderr=[]
        def process(*args,**kwargs):
            result=real(*args,**kwargs);stderr.append(result.stderr);return result
        with patch.object(verifier.subprocess,'run',side_effect=process),self.assertRaises(ValueError):
            verifier._run(node,probe,{},1024,runtime_manifest=manifest)
        self.assertTrue(all(b'UNPINNED_EXECUTED' not in data for data in stderr))
