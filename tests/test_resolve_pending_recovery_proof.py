import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scripts.resolve_pending_recovery_proof import PendingProofExports, _dispatch_matches
from scripts.resolve_navigation_verifier import _stable_read


class PendingProofTests(unittest.IsolatedAsyncioTestCase):
    def test_original_dispatch_allows_only_its_explicit_timestamp_extension(self):
        prepared={'action':'capture_frame','operation_id':'operation-0005'}
        self.assertTrue(_dispatch_matches(prepared,{**prepared,'dispatched_at':1793068820.240476}))
        for values in ({**prepared}, {**prepared,'dispatched_at':True},
                {**prepared,'dispatched_at':float('nan')}, {**prepared,'dispatched_at':1,'extra':True},
                {**prepared,'dispatched_at':1,'action':'different'}):
            self.assertFalse(_dispatch_matches(prepared,values))
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.root=Path(temp.name).resolve()
        self.job=self.root/'work/openmontage-app-test';self.directory=self.job/'diagnostic';self.directory.mkdir(parents=True)
        self.marker=self.root/'work/pending.json';self.marker.write_text('{}');self.marker.chmod(0o600)
        self.original=self.marker.read_bytes();self.hashes={str(self.marker):_stable_read(self.marker)[1]}
        self.context={'project_id':'p','timeline_id':'t'}
        self.expected={'context':self.context,'project':{'id':'p','name':'Project'},'rendering':False,
            'timelines':[],'settings':{},'inventory':{},'structure':{'tracks':{'video':{'tracks':[{'items':[]}]}}},
            'inspection':{'timeline_frame_rate':24}}
        self.backend=SimpleNamespace(workspace=self.root,job=self.job,digest='a'*64,
            expected_context=self.context,owned_project_id='p',receipt={'project':{'id':'p','name':'Project'},'shots':[]},
            grade_inputs={},media={},sources={},_check_anchors=lambda:None,_snapshot_params=lambda:{'full':True})
        self.client=SimpleNamespace(_fixed_script=AsyncMock(side_effect=self.send))
        self.fail_ack=False;self.writes=[]
        self.exports=PendingProofExports(self.backend,self.directory,self.client,self.expected,self.hashes)

    async def send(self,script):
        if 'manager.ExportProject(' in script:
            self.writes.append('grade');(self.directory/'CurrentGradeReadback.drp').write_bytes(b'drp')
            value={'success':not self.fail_ack,'project_id':'p','with_stills_and_luts':True}
        elif 't.Export(' in script:
            self.writes.append('clock');(self.directory/'SourceClock.fcpxml').write_text('<fcpxml/>')
            value={'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'}
        else:value=self.expected
        return {'value':value,'context':self.context}

    def artifact(self,path,project):
        return {'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'format':'drp'}

    async def test_fixed_grade_then_clock_never_retires_original(self):
        with patch('scripts.resolve_pending_recovery_proof._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value={'all_grade_bodies_match':True,'grade_bindings':[]}), \
             patch('scripts.openmontage_source_clock.verify_source_clock',return_value=[]):
            await self.exports.export('grade');await self.exports.export('clock')
        self.assertEqual(self.writes,['grade','clock']);self.assertEqual(self.exports.sequence,2)
        self.assertEqual(self.marker.read_bytes(),self.original)
        with self.assertRaisesRegex(ValueError,'one grade then one'):await self.exports.export('grade')

    async def test_wrong_order_never_dispatches(self):
        with self.assertRaisesRegex(ValueError,'one grade then one'):await self.exports.export('clock')
        self.client._fixed_script.assert_not_awaited()

    async def test_lost_ack_keeps_diagnostic_and_original_authority_without_retry(self):
        self.fail_ack=True
        with self.assertRaisesRegex(ValueError,'acknowledgement'):await self.exports.export('grade')
        self.assertTrue((self.directory/'operation-0001.diagnostic-authority.json').exists())
        self.assertTrue((self.directory/'operation-0001.unknown.json').exists())
        self.assertEqual(self.marker.read_bytes(),self.original)
        with self.assertRaisesRegex(ValueError,'one grade then one'):await self.exports.export('grade')
        self.assertEqual(self.writes,['grade'])

    async def test_authority_or_native_state_change_blocks_export(self):
        self.marker.write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError,'authority'):await self.exports.export('grade')
        self.client._fixed_script.assert_not_awaited()
        self.marker.write_bytes(self.original)
        self.client._fixed_script.side_effect=None
        self.client._fixed_script.return_value={'context':self.context,'value':dict(self.expected,rendering=True)}
        with self.assertRaisesRegex(ValueError,'native state changed'):await self.exports.export('grade')
        self.assertEqual(self.writes,[])

    async def test_records_changed_during_postreadback_cannot_be_retired(self):
        reads=0
        async def altered(script):
            nonlocal reads
            result=await self.send(script)
            if 'manager.ExportProject(' not in script:
                reads+=1
                if reads==3:
                    for suffix in ('prepared','dispatched','diagnostic-authority'):
                        (self.directory/f'operation-0001.{suffix}.json').write_text('{"tampered":true}')
            return result
        self.client._fixed_script.side_effect=altered
        with self.assertRaisesRegex(ValueError,'inputs or code changed'):
            await self.exports.export('grade')
        self.assertTrue((self.directory/'operation-0001.diagnostic-authority.json').exists())
        self.assertFalse((self.directory/'operation-0001.retired-diagnostic-authority.json').exists())
        self.assertEqual(self.marker.read_bytes(),self.original)

    async def test_artifact_changed_after_body_verification_is_not_adopted(self):
        reads=0
        async def altered(script):
            nonlocal reads
            result=await self.send(script)
            if 'manager.ExportProject(' not in script:
                reads+=1
                if reads==4:(self.directory/'CurrentGradeReadback.drp').write_bytes(b'tampered')
            return result
        self.client._fixed_script.side_effect=altered
        with patch('scripts.resolve_pending_recovery_proof._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value={'all_grade_bodies_match':True,'grade_bindings':[]}):
            with self.assertRaisesRegex(ValueError,'inputs or code changed'):
                await self.exports.export('grade')
        self.assertEqual(self.exports.sequence,0)
        self.assertTrue((self.directory/'operation-0001.unknown.json').exists())
        self.assertEqual(self.marker.read_bytes(),self.original)

    async def test_source_changed_during_preflight_is_never_dispatched(self):
        source=self.root/'source.mov';source.write_bytes(b'source')
        self.backend.sources={str(source):hashlib.sha256(b'source').hexdigest()}
        self.exports=PendingProofExports(self.backend,self.directory,self.client,self.expected,self.hashes)
        async def changed(script):
            source.write_bytes(b'changed')
            return {'context':self.context,'value':self.expected}
        self.client._fixed_script.side_effect=changed
        with self.assertRaisesRegex(ValueError,'inputs or code changed'):await self.exports.export('grade')
        self.assertEqual(self.writes,[])
        self.assertFalse((self.directory/'operation-0001.dispatched.json').exists())

    async def test_clock_replacement_during_verification_is_not_bound_to_old_ranges(self):
        def changed(xml,*args,**kwargs):
            xml.write_text('<changed/>')
            return []
        with patch('scripts.resolve_pending_recovery_proof._drp_artifact',side_effect=self.artifact), \
             patch('scripts.resolve_color_checkpoint.verify_color_checkpoint',return_value={'all_grade_bodies_match':True,'grade_bindings':[]}):
            await self.exports.export('grade')
        with patch('scripts.openmontage_source_clock.verify_source_clock',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'clock artifact changed'):
                await self.exports.export('clock')
        self.assertTrue((self.directory/'operation-0002.diagnostic-authority.json').exists())
        self.assertTrue((self.directory/'operation-0002.unknown.json').exists())
        self.assertEqual(self.marker.read_bytes(),self.original)
