import copy
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import resolve_timeline_backend as timeline
from scripts.openmontage_resolve import plan_sha256
from scripts.resolve_backend import canonical
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_internal_instance import OFFICIAL_NATIVE_SESSION


class TimelineAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        fixture = json.loads(gzip.decompress((Path(__file__).parent/'fixtures'/getattr(self,'fixture_name','official-inspection-native-proof.json.gz')).read_bytes()))
        self.job = self.root/'work'/fixture['job_name']; self.job.mkdir(parents=True)
        replace = {'@WORKSPACE@':str(self.root)}
        for i,placeholder in enumerate(fixture['source_placeholders']):
            path = self.root/f'fixture-source-{i}.mp4'; path.write_bytes(f'technical-test-source-{i}'.encode())
            replace[placeholder] = str(path)
        def mapped(value, replacements):
            if isinstance(value,str):
                for a,b in replacements.items(): value=value.replace(a,b)
                return value
            if isinstance(value,list):return [mapped(x,replacements) for x in value]
            if isinstance(value,dict):return {mapped(k,replacements):mapped(v,replacements) for k,v in value.items()}
            return value
        files = mapped(fixture['files'],replace)
        plan = files['assembly-plan.json']; old_plan = plan['plan_sha256']
        source_hashes = {s['source_sha256']:hashlib.sha256(Path(s['source_path']).read_bytes()).hexdigest() for s in plan['shots']}
        files = mapped(files,source_hashes)
        plan=files['assembly-plan.json']
        new_sha=plan_sha256(plan)
        source_binding = hashlib.sha256(canonical({s['source_path']:s['source_sha256'] for s in plan['shots']})).hexdigest()
        binding=files['native-official-assembly/binding.json']
        proof=files['resolve-receipt.json']['source_clock_validation']
        xml=Path(proof['xml_path']);xml.parent.mkdir(parents=True);xml.write_bytes(b'<fixture-clock/>')
        replacements={old_plan:new_sha,binding['source_bindings_sha256']:source_binding,
            proof['xml_sha256']:hashlib.sha256(xml.read_bytes()).hexdigest()}
        files=mapped(files,replacements)
        for name,value in files.items():
            path=self.job/name;path.parent.mkdir(parents=True,exist_ok=True)
            path.write_text(json.dumps(value))
        self.plan_path=str(self.job/'assembly-plan.json');self.digest=new_sha
        self.backend=self.attach()
        self.snapshot={**copy.deepcopy(self.backend.baseline),'rendering':False,
            'inspection':{'timeline_frame_rate':'59.94','geometry':{r['timeline_item_id']:{'transform':{'Pan':0},'crop':{'CropLeft':0}}
                for t in self.backend.baseline['structure']['tracks']['video']['tracks'] for r in t['items']}}}
        self.backend.metadata=copy.deepcopy(self.snapshot)

    def attach(self):
        return timeline.OfficialTimelineBackend(self.root,self.plan_path,self.digest)

    def test_real_native_proof_binds_source_work_and_all_original_operations(self):
        self.assertEqual(len(self.backend.media),9)
        self.assertNotEqual(self.backend.source_id,self.backend.work_id)
        self.assertGreater(len(self.backend.anchors),110)
        self.assertNotEqual(self.backend.directory,self.backend.assembly)
        self.backend._assert_live(self.snapshot)

    def test_missing_archive_or_unknown_operation_cannot_attach(self):
        original=self.job/'native-official-assembly/operation-0001.authority.json'
        data=original.read_bytes();original.unlink()
        with self.assertRaisesRegex(ValueError,'incomplete'):self.attach()
        original.write_bytes(data)
        (self.job/'native-official-assembly/operation-0001.unknown.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'closed successful'):self.attach()

    def test_changed_receipt_native_identity_cannot_attach_even_with_same_plan(self):
        path=self.job/'resolve-receipt.json';v=json.loads(path.read_text())
        v['project']['id']='different-native-project';path.write_text(json.dumps(v))
        with self.assertRaisesRegex(ValueError,'native identities'):self.attach()

    def test_changed_exact_clock_or_verified_readback_cannot_attach(self):
        path=Path(self.backend.receipt['source_clock_validation']['xml_path'])
        path.write_bytes(b'changed clock')
        with self.assertRaisesRegex(ValueError,'clock proof changed'):self.attach()

    def test_verified_readback_cannot_disagree_with_observed_native_result(self):
        path=self.job/'native-official-assembly/operation-0001.verified.json'
        value=json.loads(path.read_text());value['readback']['context']['project_id']='other-native-project'
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'contradicts'):self.attach()

    def test_recovered_assembly_import_must_bind_both_snapshots_and_the_retained_dispatch(self):
        from scripts.resolve_official_mcp import OfficialProtocolError, operation_failure_evidence, tool_error_diagnostic
        from scripts.resolve_production_backend import _sha
        journal = self.backend.assembly
        prefix = journal/'operation-0004'
        paths = {key: prefix.with_suffix(f'.{key}.json') for key in ('prepared', 'observed', 'verified', 'dispatched')}
        prepared, observed, verified, dispatched = (json.loads(paths[key].read_text()) for key in paths)
        before, after = prepared['preflight'], observed['snapshot']
        before['rendering'] = after['rendering'] = False
        for suffix, key in (('observed', 'snapshot'), ('verified', 'readback')):
            path = journal/f'operation-0003.{suffix}.json'
            previous = json.loads(path.read_text())
            previous[key]['rendering'] = False
            path.write_text(json.dumps(previous))
        verified['preflight'] = dispatched['preflight'] = before
        verified['readback'] = after
        failure = operation_failure_evidence(OfficialProtocolError('official tool rejected operation',
            diagnostic=tool_error_diagnostic('sandbox timed out')))
        result = self.backend._assembly_setup_readback_value('media_pool', 'safe_import_media', prepared['params'],
                                                             before, after, after, failure, before['project']['id'])
        template = compile_production_action('media_pool', 'safe_import_media', prepared['params'], before['context'],
                                             preflight=before)[2]
        for key, value in (('prepared', prepared), ('verified', verified), ('dispatched', dispatched)):
            value['template_sha256'] = template
            if key == 'verified':
                value['value'] = result
            paths[key].write_text(json.dumps(value))
        paths['observed'].write_text(json.dumps({**observed, 'value': result}))
        rejected = prefix.with_suffix('.dispatch-failed.json')
        rejected.write_text(json.dumps({'failure': failure, 'automatic_write_retry_allowed': False}))
        proof = prefix.with_suffix('.reconciled.json')
        record = {'status': 'independently_reconciled', 'operation_id': prefix.name,
                  'dispatch_failure_sha256': _sha(rejected), 'dispatched_sha256': _sha(paths['dispatched']),
                  'second_snapshot': after}
        proof.write_text(json.dumps(record))
        self.assertIn(str(proof), self.attach().anchors)
        proof.write_text(json.dumps({**record, 'second_snapshot': before}))
        with self.assertRaisesRegex(ValueError, 'reconciliation'):
            self.attach()

    async def test_pending_authority_from_any_task_blocks_new_attachment_client(self):
        marker=self.root/'work'/OFFICIAL_NATIVE_SESSION;marker.write_text('{}')
        with patch.object(timeline,'OfficialMCP') as client:
            with self.assertRaisesRegex(ValueError,'结果待核对'):
                async with self.backend:pass
        client.assert_not_called()
        self.assertTrue(marker.exists())

    def test_current_other_project_or_layout_is_not_automatically_selected(self):
        for field in ['context','structure','inventory']:
            snapshot=copy.deepcopy(self.snapshot)
            if field=='context':snapshot[field]['project_id']='other'
            elif field=='structure':snapshot[field]['end_frame']+=1
            else:snapshot[field]['clips'][0]['id']='relinked'
            with self.subTest(field=field),self.assertRaises(ValueError):self.backend._assert_live(snapshot)

    async def test_inspection_refuses_assembly_and_grade_actions_before_native_call(self):
        self.backend._script=AsyncMock()
        for tool,action,params in [('project_manager','safe_project_create',{}),('media_pool','append_to_timeline',{}),
            ('timeline','duplicate',{}),('timeline_item_color','safe_apply_drx',{})]:
            with self.subTest(action=action),self.assertRaises(ValueError):await self.backend(tool,action,params)
        self.backend._script.assert_not_awaited()

    async def test_modified_source_refuses_attachment_before_creating_client_or_session(self):
        Path(next(iter(self.backend.sources))).write_bytes(b'replaced source')
        with patch.object(timeline,'OfficialMCP') as client:
            with self.assertRaisesRegex(ValueError,'source bytes changed'):
                async with self.backend:pass
        client.assert_not_called()
        self.assertFalse((self.root/'work'/OFFICIAL_NATIVE_SESSION).exists())
        self.assertFalse(self.backend.directory.exists())

    def test_only_new_clock_exports_in_exact_child_directory_are_admitted(self):
        self.backend.context=self.backend.expected_context
        folder=self.job/'live-source-clock-evidence';folder.mkdir()
        valid=folder/('native-source-clock-'+'a'*32+'.fcpxml')
        self.backend._validate('timeline','export',{'path':str(valid),'format':'fcpxml'},self.snapshot)
        for path in [self.job/valid.name,folder/'overwrite.fcpxml',self.root/valid.name]:
            with self.subTest(path=path),self.assertRaises(ValueError):
                self.backend._validate('timeline','export',{'path':str(path),'format':'fcpxml'},self.snapshot)
        valid.write_bytes(b'old proof')
        with self.assertRaises(ValueError):
            self.backend._validate('timeline','export',{'path':str(valid),'format':'fcpxml'},self.snapshot)
        self.assertEqual(valid.read_bytes(),b'old proof')

    def test_mutated_assembly_journal_after_attachment_stops_before_next_export(self):
        path=self.job/'native-official-assembly/operation-0001.verified.json'
        path.write_text('{}')
        with self.assertRaisesRegex(ValueError,'evidence changed'):
            self.backend._validate('timeline','export',{},self.snapshot)

    def test_symlink_clock_directory_cannot_redirect_native_export(self):
        self.backend.context=self.backend.expected_context
        external=self.root/'outside-job';external.mkdir()
        folder=self.job/'live-source-clock-evidence';folder.symlink_to(external,target_is_directory=True)
        target=folder/('native-source-clock-'+'b'*32+'.fcpxml')
        with self.assertRaises(ValueError):
            self.backend._validate('timeline','export',{'path':str(target),'format':'fcpxml'},self.snapshot)
        self.assertEqual(list(external.iterdir()),[])

    def test_geometry_templates_remain_closed_and_compile(self):
        context=self.backend.expected_context
        for action in ['get_transform','get_crop']:
            params={'track_type':'video','track_index':1,'item_index':0}
            _,script,_=compile_production_action('timeline_item',action,params,context)
            compile(script,'<geometry-template>','exec')
            with self.assertRaises(ValueError):
                compile_production_action('timeline_item',action,{**params,'code':'arbitrary'},context)

    async def test_leaf_reads_use_one_bound_snapshot_and_return_detached_values(self):
        self.backend.context=self.backend.expected_context
        self.backend._script=AsyncMock()
        locator={'track_type':'video','track_index':1,'item_index':0}
        identity=await self.backend('timeline_item','get_unique_id',locator)
        self.assertEqual(identity['id'],self.snapshot['structure']['tracks']['video']['tracks'][0]['items'][0]['timeline_item_id'])
        geometry=await self.backend('timeline_item','get_transform',locator)
        geometry['Pan']=10
        self.assertEqual((await self.backend('timeline_item','get_transform',locator))['Pan'],0)
        self.backend._script.assert_not_awaited()

    def test_geometry_change_after_cached_read_rejects_export(self):
        self.backend.context=self.backend.expected_context
        changed=copy.deepcopy(self.snapshot)
        first=next(iter(changed['inspection']['geometry'].values()));first['transform']['Pan']=5
        with self.assertRaisesRegex(ValueError,'geometry changed'):
            self.backend._validate('timeline','export',{},changed)

    def test_inspection_snapshot_option_is_boolean_and_requires_full_state(self):
        for params in [{'full':True,'inspection':1},{'full':False,'inspection':True}]:
            with self.assertRaises(ValueError):
                compile_production_action('production','snapshot',params,self.backend.expected_context)

    async def test_cached_fps_comes_from_native_timeline_not_project_default(self):
        self.backend.context=self.backend.expected_context
        self.backend.metadata['inspection']['timeline_frame_rate']='23.976'
        value=await self.backend('timeline','get_setting',{'name':'timelineFrameRate'})
        self.assertEqual(value,{'settings':'23.976'})

    async def test_snapshot_failure_keeps_bounded_diagnostic_and_does_not_dispatch_write(self):
        self.backend.directory.mkdir()
        self.backend.context=self.backend.expected_context
        from scripts.resolve_official_mcp import OfficialProtocolError
        diagnostic={'reason':'sandbox_timeout','exception_type':None,'error_sha256':'a'*64}
        self.backend._script=AsyncMock(side_effect=OfficialProtocolError('official tool rejected operation',diagnostic=diagnostic))
        with self.assertRaises(OfficialProtocolError):await self.backend._snapshot()
        record=json.loads((self.backend.directory/'read-0001.failed.json').read_text())
        self.assertEqual(record['diagnostic'],diagnostic)
        self.assertFalse(record['automatic_write_retry_allowed'])
        self.assertFalse(list(self.backend.directory.glob('*.dispatched.json')))


if __name__=='__main__':unittest.main()
