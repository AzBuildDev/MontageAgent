"""Real FD/flock and atomic exchange; upstream native grade/frame guard mocked."""
import copy
import hashlib
import os
from pathlib import Path
import pickle
import unittest
from unittest.mock import patch

from scripts import resolve_owned_capture as capture
from scripts.resolve_backend import canonical
from tests.test_resolve_native_lease import LeaseFixture
from scripts.resolve_recovered_timeline_backend import RecoveredCaptureBackend


class OwnedCapturePublicationTests(LeaseFixture,unittest.IsolatedAsyncioTestCase):
    backend_type=RecoveredCaptureBackend
    def sha(self,path):return hashlib.sha256(path.read_bytes()).hexdigest()
    def put(self,path,value):path.write_bytes(canonical(value)+b'\n')

    def configure(self,owner,*,missing_pointer=False,packages=False,movie=False):
        owner.sources={};owner.receipt={};owner.color_binding={};owner._owned_capture_commit=None
        owner.anchors={};pointer=owner.job/'preview-current.json'
        cached=None
        if movie:
            cached=owner.job/'EarlierPreview.mp4';cached.write_bytes(b'cached movie remains unapproved')
        if not missing_pointer:
            self.put(pointer,{'job_id':owner.job.name,'plan_sha256':owner.digest,'picture_preview':str(cached) if cached else None,'status':'old'})
            owner.anchors[str(pointer)]=self.sha(pointer)
        immutable=owner.job/'immutable.json';self.put(immutable,{'safe':True});owner.anchors[str(immutable)]=self.sha(immutable)
        owner._capture_origin=capture.capture_origin(owner)
        preview=owner.job/('preview-'+'3'*32);images=preview/'frames';images.mkdir(parents=True)
        owner.capture_output=images
        receipt=preview/'operation.json';self.put(receipt,{'job_id':owner.job.name,'plan_sha256':owner.digest,'status':'started'})
        frames=[];hashes={}
        for i in range(3):
            path=images/f'frame-{i}.png';path.write_bytes(f'upstream PNG fixture {i}'.encode())
            frames.append({'path':str(path),'cut_index':1,'record_frame':i});hashes[str(path)]=self.sha(path)
        clocks=owner.job/'live-source-clock-evidence';clocks.mkdir()
        for i in range(1,4):
            if packages:
                package=clocks/f'native-source-clock-{i:032x}.fcpxml';package.mkdir();package.chmod(0o777)
                path=package/'Info.fcpxml'
            else:path=clocks/f'clock-{i}.fcpxml'
            path.write_bytes(f'upstream clock fixture {i}'.encode())
            if packages:path.chmod(0o666)
            self.put(owner.directory/f'operation-{i:04d}.verified.json',{
                'tool':'timeline','action':'export','status':'verified','job_id':owner.job.name,
                'plan_sha256':owner.digest,'expected_context':owner.expected_context,
                'artifact':{'path':str(path),'sha256':self.sha(path),'format':'fcpxml'}})
        owner.sequence=3
        result={'job_id':owner.job.name,'plan_sha256':owner.digest,'operation':'frames','status':'frames_ready_for_review',
                'frames':frames,'frame_capture_receipt':str(receipt),'picture_preview':None,'final_film':False}
        owner.capture_publication={'result_sha256':hashlib.sha256(canonical(result)).hexdigest(),
            'frame_sha256':hashes,'grade_before_sha256':'a'*64,'grade_after_sha256':'b'*64,'picture_approved':False}
        self.put(owner.directory/'capture-publication.prepared.json',owner.capture_publication)
        owner._check_fresh_grade=lambda:None;owner._bound_frames=lambda r:copy.deepcopy(hashes)
        def check():
            if any(self.sha(Path(path))!=sha for path,sha in owner.anchors.items()):raise ValueError('anchor changed')
        owner._check_anchors=check
        proposed={**copy.deepcopy(result),'receipt_path':str(receipt)}
        return result,proposed,pointer,receipt

    async def test_exact_one_use_exchange_preserves_old_files_and_rotates_only_pointer(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            old_pointer=pointer.read_bytes();old_receipt=receipt.read_bytes();anchors=copy.deepcopy(owner.anchors)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            with self.assertRaises(TypeError):pickle.dumps(ticket)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertEqual(pointer.read_bytes(),canonical(proposed)+b'\n')
            self.assertEqual(receipt.read_bytes(),canonical(proposed)+b'\n')
            self.assertEqual((owner.directory/'owned-capture-pointer.stage.json').read_bytes(),old_pointer)
            self.assertEqual((owner.directory/'owned-capture-receipt.stage.json').read_bytes(),old_receipt)
            expected={**anchors,str(pointer):self.sha(pointer)};self.assertEqual(owner.anchors,expected)
            capture.verify_owned_capture(owner,{**result,'receipt_path':str(receipt)})
            self.assertFalse(owner.unknown)
            with self.assertRaisesRegex(ValueError,'consumed'):
                capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)

    async def test_first_pointer_is_created_without_overwriting_a_foreign_file(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner,missing_pointer=True)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertEqual(pointer.read_bytes(),canonical(proposed)+b'\n')

    async def test_pointer_change_after_ticket_fails_before_any_exchange(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            self.put(pointer,{'foreign':'pointer'});before=receipt.read_bytes()
            with self.assertRaises(ValueError):capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertTrue(owner.unknown);self.assertEqual(receipt.read_bytes(),before)
            self.assertTrue((owner.directory/'owned-capture-publication.unknown.json').exists())

    async def test_raced_foreign_pointer_is_preserved_by_atomic_swap(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed);original=capture._swap
            foreign=canonical({'foreign':'raced'})+b'\n'
            def race(stage,target):
                if target==pointer:pointer.write_bytes(foreign)
                original(stage,target)
            with patch.object(capture,'_swap',side_effect=race):
                with self.assertRaisesRegex(ValueError,'displaced evidence retained'):
                    capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertEqual((owner.directory/'owned-capture-pointer.stage.json').read_bytes(),foreign)
            self.assertTrue(owner.unknown)

    async def test_new_frame_or_native_record_tampering_is_not_hidden_by_anchor_rotation(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            Path(result['frames'][0]['path']).write_bytes(b'changed image')
            with self.assertRaises(ValueError):capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertTrue(owner.unknown)

    async def test_proposal_change_and_closed_capability_cannot_publish(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            altered={**proposed,'picture_preview':'foreign.mp4'}
            with self.assertRaisesRegex(ValueError,'proposal differs'):
                capture.prepare_owned_capture(owner,result,altered)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            from scripts.resolve_internal_instance import _close_native_session
            _close_native_session(owner)
            with self.assertRaises(ValueError):capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertNotEqual(pointer.read_bytes(),canonical(proposed)+b'\n')

    async def test_published_capture_cannot_hide_later_pointer_or_immutable_changes(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.put(owner.job/'immutable.json',{'changed':True})
            with self.assertRaises(ValueError):capture.verify_owned_capture(owner,{**result,'receipt_path':str(receipt)})
            self.assertTrue(owner.unknown)

    async def test_resolve_native_packages_keep_real_permissions_without_relaxing_control_files(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner,packages=True)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            capture.verify_owned_capture(owner,{**result,'receipt_path':str(receipt)})
            for package in (owner.job/'live-source-clock-evidence').iterdir():
                self.assertEqual(package.stat().st_mode&0o777,0o777)
                self.assertEqual((package/'Info.fcpxml').stat().st_mode&0o777,0o666)
            origin=capture.capture_origin(owner)
            self.assertEqual(len(origin['files']),3)

    async def test_foreign_writable_package_and_writable_control_json_are_rejected(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner,packages=True)
            foreign=owner.job/'live-source-clock-evidence'/('native-source-clock-'+'f'*32+'.fcpxml')
            foreign.mkdir();foreign.chmod(0o777);(foreign/'Info.fcpxml').write_bytes(b'unverified')
            with self.assertRaises(ValueError):capture.capture_origin(owner)
            (foreign/'Info.fcpxml').unlink();foreign.rmdir()
            (owner.job/'immutable.json').chmod(0o666)
            with self.assertRaises(ValueError):capture.prepare_owned_capture(owner,result,proposed)

    async def test_child_task_cannot_consume_its_parent_publication_ticket(self):
        import asyncio
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            async def child():capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            with self.assertRaisesRegex(ValueError,'different process, thread, task'):
                await asyncio.create_task(child())
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            self.assertFalse(owner.unknown)

    async def test_post_commit_full_grade_verification_failure_preserves_session(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts.resolve_recovered_timeline_backend import RecoveredCaptureBackend
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            def fail(*args):raise ValueError('full grade verification failed')
            owner._verify_capture_publication=fail
            with self.assertRaisesRegex(ValueError,'full grade verification failed'):
                RecoveredCaptureBackend.verify_capture_publication(owner,{**result,'receipt_path':str(receipt)})
            self.assertTrue(owner.unknown)
            owner.client=SimpleNamespace(close=AsyncMock())
            await owner.__aexit__(None,None,None)
            from scripts.resolve_internal_instance import native_write_pending
            self.assertTrue(native_write_pending(owner.workspace))
            self.assertFalse((owner.directory/'retired-authority.json').exists())

    async def test_business_result_write_failure_after_commit_preserves_native_session(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts import resolve_recovered_timeline_backend as recovered
        from scripts.resolve_internal_instance import native_write_pending
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            owner.client=SimpleNamespace(close=AsyncMock())
            owner._snapshot=AsyncMock(return_value={'view':{'page':'edit','timecode':'00:00:00:00'}})
            owner._assert_live=lambda s:None
            owner.export_grade_checkpoint=AsyncMock();owner.verify_source_clock=AsyncMock()
            owner.before_capture_publish=AsyncMock();owner.verify_capture_publication=lambda r:None
            owner.grade_proof={'checkpoint_sha256':'a'*64};owner.final_grade_proof={'checkpoint_sha256':'b'*64}
            class Entered:
                async def __aenter__(inner):return owner
                async def __aexit__(inner,*exc):return await owner.__aexit__(*exc)
            async def identity(*args):return {'database_type':'Disk','resolve_version':'21.1.0','identity':owner.expected_context}
            async def execute(*args,**kwargs):
                ticket=capture.prepare_owned_capture(owner,result,proposed)
                full={**result,'receipt_path':str(receipt)};capture.publish_owned_capture(ticket,full,proposed)
                self.put(owner.directory/'capture-publication.verified.json',{'synthetic':'upstream verification'})
                return full
            def event(path,value):
                if path.name=='business-result.json':raise FileExistsError('business result collision')
                self.put(path,value)
            with patch.object(recovered,'RecoveredCaptureBackend',return_value=Entered()), \
                 patch('scripts.resolve_official_actions.OfficialActions',return_value=identity), \
                 patch('scripts.resolve_internal_transport.execute_business_with_call',side_effect=execute), \
                 patch.object(recovered,'_event',side_effect=event):
                with self.assertRaisesRegex(FileExistsError,'business result collision'):
                    await recovered.capture_recovered_timeline(owner.workspace,str(owner.job/'assembly-plan.json'),owner.digest)
            self.assertTrue(owner.unknown);self.assertTrue(native_write_pending(owner.workspace))
            self.assertFalse((owner.directory/'retired-authority.json').exists())

    async def test_identical_pointer_bytes_with_a_replaced_inode_fail_live_verification(self):
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner)
            ticket=capture.prepare_owned_capture(owner,result,proposed)
            capture.publish_owned_capture(ticket,{**result,'receipt_path':str(receipt)},proposed)
            raw=pointer.read_bytes();pointer.rename(pointer.with_name('retained-pointer.json'));pointer.write_bytes(raw)
            with self.assertRaisesRegex(ValueError,'identity changed'):
                capture.verify_owned_capture(owner,{**result,'receipt_path':str(receipt)})
            self.assertTrue(owner.unknown)

    async def test_actual_preview_publisher_uses_ticket_and_exact_movie_fallback(self):
        import shutil
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from scripts import openmontage_preview as preview
        with self.held() as (owner,cap):
            result,proposed,pointer,receipt=self.configure(owner,movie=True)
            root=receipt.parent;shutil.rmtree(root)
            async def guarded(instance,value,*,_publication=None):
                instance.capture_publication['result_sha256']=hashlib.sha256(canonical(value)).hexdigest()
                self.put(instance.directory/'capture-publication.prepared.json',instance.capture_publication)
                return capture.prepare_owned_capture(instance,value,_publication)
            async def images(*args):
                self.assertEqual(args[-1],root);owner.capture_output.mkdir()
                for i,frame in enumerate(result['frames']):Path(frame['path']).write_bytes(f'upstream PNG fixture {i}'.encode())
                return copy.deepcopy(result['frames'])
            current={'id':'child'};receipt_body={'source_color_variant':{'parent_job_id':'parent'}}
            previous={'picture_preview':str(owner.job/'EarlierPreview.mp4'),'picture_frames':[],'frame_capture_receipt':None}
            async def call(*args):return {}
            original_writer=preview.write_json
            with patch.object(RecoveredCaptureBackend,'before_capture_publish',guarded), \
                 patch.object(preview,'load_job',return_value=(owner.job,{},receipt_body)), \
                 patch.object(preview,'checked_picture',return_value=None), \
                 patch.object(preview,'preview_state',return_value=previous), \
                 patch.object(preview,'inspect_live',new=AsyncMock(return_value=(current,[],[]))), \
                 patch.object(preview,'capture_job_frames',new=AsyncMock(side_effect=images)), \
                 patch('scripts.resolve_task_backend._has_backend_marker',return_value=True), \
                 patch.object(preview.uuid,'uuid4',return_value=SimpleNamespace(hex='3'*32)), \
                 patch.object(preview,'write_json',wraps=original_writer) as writer:
                published=await preview.run_preview_with_call(call,owner.workspace,str(owner.job/'assembly-plan.json'),
                    owner.digest,before_publish=owner.before_capture_publish)
                self.assertFalse(any(Path(c.args[0])==pointer for c in writer.call_args_list))
            self.assertIsNone(published['picture_preview'])
            actual=capture.decode_json(pointer.read_bytes())
            self.assertEqual(actual['picture_preview'],previous['picture_preview'])
            capture.verify_owned_capture(owner,published)
            self.assertFalse(owner.unknown)

class CompletedColorClockOriginTests(LeaseFixture,unittest.TestCase):
    """Internal origin pins only parent outputs from an already-bound lineage."""
    backend_type=RecoveredCaptureBackend

    def configure_parent_clock(self,owner):
        from scripts.resolve_color_child_binding import _Files
        parent=owner.job.parent/('openmontage-app-'+'4'*32);parent.mkdir(exist_ok=True)
        journal=parent/('native-official-color-execution-'+'5'*32);journal.mkdir(mode=0o700,exist_ok=True)
        root=owner.job/'live-source-clock-evidence';root.mkdir(mode=0o700)
        package=root/('native-source-clock-'+'6'*32+'.fcpxml');package.mkdir();package.chmod(0o777)
        image=package/'Info.fcpxml';image.write_bytes(b'bound native clock');image.chmod(0o666)
        record=journal/'operation-0001.verified.json'
        value={'tool':'timeline','action':'export','status':'verified','job_id':parent.name,
            'plan_sha256':owner.digest,'expected_context':owner.expected_context,
            'artifact':{'path':str(image),'sha256':hashlib.sha256(image.read_bytes()).hexdigest(),'format':'fcpxml'}}
        record.write_bytes(canonical(value)+b'\n')
        owner.color_binding={'format':'montage-completed-color-child-binding-1','job_id':owner.job.name,
            'parent_job_id':parent.name,'publication_journal':str(journal),'plan_sha256':owner.digest,
            'context':owner.expected_context,'anchors':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in (record,image)},
            'file_stamps':{str(p):_Files.stamp(p.lstat()) for p in (record,image)},'directory_stamps':{}}
        owner.sources={};owner.anchors={}
        return record,image,value

    def test_exact_parent_export_is_pinned_without_changing_native_permissions(self):
        with self.held() as (owner,cap):
            record,image,value=self.configure_parent_clock(owner)
            origin=capture.capture_origin(owner)
            self.assertEqual(set(origin['files']),{str(image)})
            self.assertEqual(image.parent.stat().st_mode&0o777,0o777)
            self.assertEqual(image.stat().st_mode&0o777,0o666)
            self.assertIn(str(image.parent),origin['directories'])

    def test_recovered_prefix_clock_requires_its_pinned_operation(self):
        with self.held() as (owner, cap):
            record, image, _ = self.configure_parent_clock(owner)
            binding = owner.color_binding
            publication = record.parent.parent / ('native-official-color-execution-' + 'a' * 32)
            publication.mkdir()
            binding['publication_journal'] = str(publication)
            binding['clock_journals'] = [str(publication), str(record.parent)]
            self.assertIn(str(image), capture.capture_origin(owner)['files'])
            del binding['file_stamps'][str(record)]
            with self.assertRaisesRegex(ValueError, 'unbound completed color operation'):
                capture.capture_origin(owner)

    def test_unanchored_parent_operation_and_clock_are_rejected(self):
        for kind in ('record','clock'):
            with self.subTest(kind=kind),self.held() as (owner,cap):
                # Each subcase uses an independent directory tree.
                owner.job=self.job/('case-'+kind);owner.job.mkdir()
                record,image,value=self.configure_parent_clock(owner)
                del owner.color_binding['anchors'][str(record if kind=='record' else image)]
                with self.assertRaises(ValueError):capture.capture_origin(owner)

    def test_parent_context_and_sha_tampering_are_rejected(self):
        from scripts.resolve_color_child_binding import _Files
        with self.held() as (owner,cap):
            record,image,value=self.configure_parent_clock(owner)
            value['expected_context']={'project_id':'foreign','timeline_id':'child'}
            record.write_bytes(canonical(value)+b'\n')
            owner.color_binding['anchors'][str(record)]=hashlib.sha256(record.read_bytes()).hexdigest()
            owner.color_binding['file_stamps'][str(record)]=_Files.stamp(record.lstat())
            with self.assertRaisesRegex(ValueError,'foreign completed color clock export'):capture.capture_origin(owner)
            value['expected_context']=owner.expected_context;record.write_bytes(canonical(value)+b'\n')
            owner.color_binding['anchors'][str(record)]=hashlib.sha256(record.read_bytes()).hexdigest()
            owner.color_binding['file_stamps'][str(record)]=_Files.stamp(record.lstat())
            image.write_bytes(b'changed')
            with self.assertRaises(ValueError):capture.capture_origin(owner)

    def test_identical_bytes_file_replacement_and_extra_member_are_rejected(self):
        with self.held() as (owner,cap):
            record,image,value=self.configure_parent_clock(owner)
            (image.parent/'extra.json').write_text('{}')
            with self.assertRaisesRegex(ValueError,'package changed'):capture.capture_origin(owner)
            (image.parent/'extra.json').unlink()
            replacement=image.with_name('replacement');replacement.write_bytes(image.read_bytes());replacement.replace(image)
            with self.assertRaisesRegex(ValueError,'file replaced'):capture.capture_origin(owner)

    def test_foreign_journal_and_unverified_writable_package_are_rejected(self):
        with self.held() as (owner,cap):
            record,image,value=self.configure_parent_clock(owner)
            original=owner.color_binding['publication_journal']
            owner.color_binding['publication_journal']=str(owner.job/record.parent.name)
            with self.assertRaisesRegex(ValueError,'foreign completed color publication journal'):capture.capture_origin(owner)
            owner.color_binding['publication_journal']=original
            package=image.parent.parent/('native-source-clock-'+'7'*32+'.fcpxml');package.mkdir();package.chmod(0o777)
            (package/'Info.fcpxml').write_bytes(b'foreign')
            with self.assertRaisesRegex(ValueError,'unsafe evidence directory'):capture.capture_origin(owner)
