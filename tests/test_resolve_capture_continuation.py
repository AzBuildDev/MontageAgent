import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts import resolve_capture_continuation as continuation
from scripts.openmontage_preview import load_job
from scripts.resolve_backend import canonical
from scripts.resolve_pending_quarantine import PUBLICATION
from scripts.resolve_production_backend import _event, _sha
import tests.test_resolve_color_recovery_publication as fixture


class CaptureContinuationTests(unittest.TestCase):
    def setUp(self):
        self.f=fixture.RecoveryPublicationTests('test_new_task_loads_with_old_failure_unchanged_and_no_transferred_approval')
        self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.media=self.f.root/'media.mp4';self.media.write_bytes(b'unchanged source')
        self.f.basis['sources']={str(self.media):_sha(self.media)}
        self.f.publish()
        self.root=self.f.root;self.source=self.f.job;self.digest=self.f.digest
        self.old=self.source/('native-official-capture-'+'4'*32);self.old.mkdir()
        _event(self.source/PUBLICATION,{'format':'montage-recovery-environment-publication-1',
                                      'original_journal_directory':str(self.old)})
        _event(self.old/'operation-0005.unknown.json',{'status':'unknown','automatic_retry_allowed':False})
        self.old_bytes=(self.old/'operation-0005.unknown.json').read_bytes()
        self.environment={'baseline':copy.deepcopy(self.f.snapshot),
                          'anchors':{str(self.source/PUBLICATION):_sha(self.source/PUBLICATION)}}
        mocked=patch('scripts.resolve_capture_continuation.validate_environment_publication',return_value=self.environment)
        self.environment_mock=mocked.start();self.addCleanup(mocked.stop)

    def publish(self):
        return continuation.publish_capture_continuation(self.root,self.source/'assembly-plan.json',self.digest)

    def validate(self,job):
        return continuation.validate_capture_continuation(self.root,job/'assembly-plan.json',self.digest)

    def test_new_job_preserves_plan_unknown_and_no_approvals_then_reuses_exact_job(self):
        result=self.publish();target=Path(result['plan_path']).parent
        self.assertNotEqual(target,self.source);self.assertEqual(result['source_job_id'],self.source.name)
        self.assertEqual(result['native_operations'],0);self.assertFalse(result['old_capture_retry_allowed'])
        self.assertEqual((target/'assembly-plan.json').read_bytes(),(self.source/'assembly-plan.json').read_bytes())
        _,_,receipt=load_job(self.root,str(target/'assembly-plan.json'),self.digest)
        self.assertNotIn('picture_check_receipt',receipt);self.assertNotIn('picture_preview',receipt)
        self.assertFalse(receipt['editing_authorized']);self.assertFalse(list(target.glob('native-official-capture-*')))
        checked=self.validate(target);self.assertFalse(checked['picture_approved'])
        self.assertIn(str(self.source/PUBLICATION),checked['anchors'])
        self.assertIn(str(self.source/'source-color-recovery.json'),checked['anchors'])
        before={p.name for p in (self.root/'work').iterdir()}
        self.assertEqual(self.publish(),result)
        self.assertEqual(before,{p.name for p in (self.root/'work').iterdir()})
        self.assertEqual((self.old/'operation-0005.unknown.json').read_bytes(),self.old_bytes)
        self.assertEqual(continuation.continuation_advice(self.source)['capture_continuation_state'],'published')
        self.assertEqual(continuation.continuation_advice(target)['capture_continuation_source_job_id'],self.source.name)

    def test_current_global_authority_prevents_even_metadata_claim(self):
        _event(self.root/'work/.resolve-active-native-write.json',{'status':'unknown'})
        with self.assertRaisesRegex(ValueError,'已有原生写入'):self.publish()
        self.assertFalse((self.source/continuation.CLAIM).exists())

    def test_bridge_routes_only_exact_bound_metadata_request_without_native_start(self):
        from scripts.macos_app_bridge import _command, BlueprintError
        params={'workspace_root':str(self.root),'plan_path':str(self.source/'assembly-plan.json'),'plan_sha256':self.digest}
        with self.assertRaises(BlueprintError):
            _command({'command':'create_openmontage_capture_continuation','params':{**params,'force':True}})
        with patch('scripts.resolve_official_mcp.OfficialMCP',side_effect=AssertionError('native forbidden')):
            result=_command({'command':'create_openmontage_capture_continuation','params':params})
        self.assertEqual(result['native_operations'],0)
        self.assertNotEqual(result['job_id'],self.source.name)

    def test_unverified_source_and_recursive_environment_do_not_create_claim(self):
        with patch('scripts.resolve_capture_continuation.validate_environment_publication',side_effect=ValueError('unverified')):
            with self.assertRaisesRegex(ValueError,'unverified'):self.publish()
        _event(self.source/continuation.INHERITED,{})
        with self.assertRaisesRegex(ValueError,'one original environment root'):self.publish()
        self.assertFalse((self.source/continuation.CLAIM).exists())

    def test_partial_publication_is_hidden_and_cannot_repeat_creation(self):
        original=continuation._event
        def fail(path,value):
            if Path(path).name==continuation.INHERITED:raise OSError('disk full')
            return original(path,value)
        with patch('scripts.resolve_capture_continuation._event',side_effect=fail):
            with self.assertRaises(OSError):self.publish()
        claim=json.loads((self.source/continuation.CLAIM).read_text());target=self.root/'work'/claim['job_id']
        self.assertTrue((target/continuation.PENDING).exists());self.assertFalse((target/continuation.SEAL).exists())
        with self.assertRaisesRegex(ValueError,'incomplete'):
            load_job(self.root,str(target/'assembly-plan.json'),self.digest)
        before={p.name for p in (self.root/'work').iterdir()}
        with self.assertRaisesRegex(ValueError,'不会重复创建'):self.publish()
        self.assertEqual(before,{p.name for p in (self.root/'work').iterdir()})
        self.assertEqual(continuation.continuation_advice(self.source)['capture_continuation_state'],'incomplete')

    def test_missing_final_seal_and_changed_records_cannot_load(self):
        result=self.publish();target=Path(result['plan_path']).parent
        paths=[target/continuation.SEAL,target/continuation.INHERITED,self.source/continuation.CLAIM,
               self.source/continuation.CURRENT,self.source/PUBLICATION]
        for path in paths:
            raw=path.read_bytes();path.write_bytes(b'{}')
            with self.subTest(path=path.name),self.assertRaises((ValueError,KeyError)):
                self.validate(target)
            path.write_bytes(raw)
        (target/continuation.SEAL).unlink()
        with self.assertRaisesRegex(ValueError,'incomplete'):
            load_job(self.root,str(target/'assembly-plan.json'),self.digest)

    def test_foreign_origin_and_role_are_not_interchangeable(self):
        source=continuation._sealed(self.root,self.source,self.digest)
        for key in ('context','registered_timeline_ids','sources','baseline'):
            target=copy.deepcopy(source);target['binding'][key]={'foreign':True}
            with self.subTest(key=key),self.assertRaises(ValueError):continuation._same_basis(source,target)
        target=copy.deepcopy(source);target['recovery']['origin']['export_directory']='/foreign'
        with self.assertRaisesRegex(ValueError,'origin or checkpoint'):continuation._same_basis(source,target)
        target=copy.deepcopy(source);target['receipt']['source_color_variant']['style_card_sha256']='foreign'
        with self.assertRaisesRegex(ValueError,'style policy'):continuation._same_basis(source,target)

    def test_symlinked_inherited_record_and_two_roots_are_rejected(self):
        result=self.publish();target=Path(result['plan_path']).parent
        path=target/continuation.INHERITED;preserved=target/'preserved-inheritance.json';path.rename(preserved)
        path.symlink_to(preserved)
        with self.assertRaises((ValueError,OSError)):self.validate(target)
        path.unlink();preserved.rename(path)
        _event(target/PUBLICATION,{'format':'montage-recovery-environment-publication-1'})
        with self.assertRaisesRegex(ValueError,'ambiguous'):self.validate(target)

    def test_source_change_during_target_publication_prevents_final_seal(self):
        original=continuation._publish_checkpoint_recovery_locked
        def changed(*args,**kwargs):
            result=original(*args,**kwargs)
            (self.source/PUBLICATION).write_bytes(canonical({'format':'changed'}))
            return result
        with patch('scripts.resolve_capture_continuation._publish_checkpoint_recovery_locked',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'identity changed'):self.publish()
        target=self.root/'work'/json.loads((self.source/continuation.CLAIM).read_text())['job_id']
        self.assertFalse((target/continuation.SEAL).exists())

    def test_core_publisher_stages_pending_before_plan_and_keeps_old_entry_usable(self):
        self.assertEqual(continuation.continuation_advice(self.source)['capture_continuation_state'],'required')
        original=fixture.recovery._create;observed=[]
        def record(path,raw):
            if Path(path).name=='assembly-plan.json':
                observed.append((Path(path).parent/continuation.PENDING).exists())
            return original(path,raw)
        with patch.object(fixture.recovery,'_create',side_effect=record):self.publish()
        self.assertEqual(observed,[True])
        # Both independent sealed tasks still load; original capture records persist.
        load_job(self.root,str(self.source/'assembly-plan.json'),self.digest)

    def test_media_change_after_source_verification_rejects_validation(self):
        result=self.publish();target=Path(result['plan_path']).parent
        original=continuation._sealed
        def changed(workspace,job,digest):
            value=original(workspace,job,digest)
            if job==target:self.media.write_bytes(b'changed after verified source')
            return value
        with patch('scripts.resolve_capture_continuation._sealed',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'identity changed'):self.validate(target)

    def test_media_change_during_creation_prevents_final_publication(self):
        original=continuation._sealed
        def changed(workspace,job,digest):
            value=original(workspace,job,digest)
            if job!=self.source:self.media.write_bytes(b'changed during creation')
            return value
        with patch('scripts.resolve_capture_continuation._sealed',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'identity changed'):self.publish()
        target=self.root/'work'/json.loads((self.source/continuation.CLAIM).read_text())['job_id']
        self.assertFalse((target/continuation.SEAL).exists())

    def test_unrelated_unknown_and_failure_sidecar_are_not_exempted(self):
        other=self.source/('native-official-capture-'+'5'*32);other.mkdir()
        unknown=other/'operation-0001.unknown.json';_event(unknown,{'status':'unknown'})
        with self.assertRaisesRegex(ValueError,'outside its verified quarantine'):self.publish()
        self.assertFalse((self.source/continuation.CLAIM).exists())
        unknown.unlink();sidecar=self.source/'recovered-capture-failure.json';_event(sidecar,{'status':'failed'})
        with self.assertRaisesRegex(ValueError,'outside its verified quarantine'):self.publish()

    def test_late_unknown_appearing_after_source_verification_is_rejected(self):
        result=self.publish();target=Path(result['plan_path']).parent
        original=continuation._sealed
        def changed(workspace,job,digest):
            value=original(workspace,job,digest)
            if job==target:
                extra=self.source/('native-official-capture-'+'6'*32);extra.mkdir()
                _event(extra/'operation-0001.unknown.json',{'status':'unknown'})
            return value
        with patch('scripts.resolve_capture_continuation._sealed',side_effect=changed):
            with self.assertRaisesRegex(ValueError,'inventory changed'):self.validate(target)

    def test_final_inventory_scan_cannot_hide_media_or_target_metadata_change(self):
        result=self.publish();target=Path(result['plan_path']).parent
        original=continuation._capture_inventory
        for mutate in ('media','target'):
            count=0
            path=self.media if mutate=='media' else target/continuation.INHERITED
            before=path.read_bytes()
            def changed(job):
                nonlocal count
                value=original(job);count+=1
                if count==2:path.write_bytes(b'changed during final inventory scan')
                return value
            with self.subTest(mutate=mutate),patch('scripts.resolve_capture_continuation._capture_inventory',side_effect=changed):
                with self.assertRaisesRegex(ValueError,'identity changed'):self.validate(target)
            path.write_bytes(before)
