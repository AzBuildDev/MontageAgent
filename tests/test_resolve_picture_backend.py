import copy
import gzip
import hashlib
import io
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
from scripts import openmontage_preview as preview
from scripts import resolve_picture_backend as picture
from scripts.resolve_backend import canonical
from scripts.resolve_internal_transport import execute_business_with_call, InternalTransportError
from tests import test_resolve_timeline_backend as attachment_fixture


class PictureReviewTests(unittest.IsolatedAsyncioTestCase):
    fixture_name='official-picture-review-native-proof.json.gz'
    attach=attachment_fixture.TimelineAttachmentTests.attach

    def setUp(self):
        attachment_fixture.TimelineAttachmentTests.setUp(self)
        data=json.loads(gzip.decompress((Path(__file__).parent/'fixtures'/self.fixture_name).read_bytes()))
        journal=self.job/'native-official-capture-439b7567d67a44bc83a50693a2bf3e07'
        binding=json.loads((journal/'binding.json').read_text())
        replacements={binding['assembly_evidence_sha256']:hashlib.sha256(canonical(self.backend.anchors)).hexdigest()}
        dims=tuple(int(self.backend.baseline['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
        image=io.BytesIO();Image.new('RGB',dims,(20,40,60)).save(image,format='PNG');png=image.getvalue()
        for artifact in data['capture_frame_artifacts']+data['capture_clock_artifacts']:
            path=Path(artifact['path'].replace('@WORKSPACE@',str(self.root)));path.parent.mkdir(parents=True,exist_ok=True)
            content=png if artifact['format']=='png' else b'<technical-clock-fixture/>'
            path.write_bytes(content);replacements[artifact['sha256']]=hashlib.sha256(content).hexdigest()
        for path in journal.glob('*.verified.json'):
            obj=json.loads(path.read_text())
            if obj.get('action')=='export':
                replacements[obj['artifact']['sha256']]=hashlib.sha256(b'<technical-clock-fixture/>').hexdigest()
        # Technical fixture only: generated solid PNGs never become production visual observations.
        for path in [*journal.glob('*.json'),self.job/'preview-current.json',*self.job.glob('preview-*/operation.json')]:
            value=path.read_text()
            for old,new in replacements.items():value=value.replace(old,new)
            obj=json.loads(value)
            if path.name.endswith('.verified.json') and obj.get('action')=='capture_frame':
                obj['artifact']['output']['size_bytes']=len(png)
            path.write_text(json.dumps(obj))
        self.backend=picture.OfficialPictureBackend(self.root,self.plan_path,self.digest)
        self.backend.directory.mkdir()
        self.backend.metadata=copy.deepcopy(self.snapshot);self.backend.context=self.backend.expected_context
        self.backend._snapshot=AsyncMock(return_value=copy.deepcopy(self.snapshot))
        self.reviews=[{'path':f['path'],'observation':'Technical fixture colored field; test input only.',
            'orientation_correct':True,'mirror_checked':True,'framing_acceptable':True} for f in self.backend.capture['frames']]
        self.params={'plan_path':self.plan_path,'plan_sha256':self.digest,'reviews':self.reviews,'ai_report_path':None}
        self.capture_journal=journal

    async def commit(self):
        capture=self.backend.capture
        values=(capture['review_timeline'],capture['review_candidates'],capture['review_geometry'])
        with patch.object(preview,'inspect_live',AsyncMock(return_value=copy.deepcopy(values))):
            return await execute_business_with_call(self.backend,self.root,'commit_picture_review',self.params,
                picture_review_guard=self.backend.before_publish)

    def finish(self,result):
        self.backend.verify_publication(result)
        records={'binding.json':{'backend':picture.OFFICIAL,'purpose':'commit_picture_review','job_id':self.job.name,'plan_sha256':self.digest},
            'retired-authority.json':{'job_id':self.job.name,'plan_sha256':self.digest,'journal_directory':str(self.backend.directory)},
            'business-result.json':{'status':'picture_checked','result':result,'plan_sha256':self.digest,'native_operations':self.backend.sequence}}
        for name,obj in records.items():(self.backend.directory/name).write_text(json.dumps(obj))

    async def test_existing_business_function_publishes_all_frame_observations_with_closed_proof(self):
        result=await self.commit();self.finish(result)
        checked=preview.checked_picture(self.job,self.backend.receipt)
        self.assertEqual(len(checked['candidates']),9)
        self.assertTrue(all(c['picture_repair']['status']=='checked_no_change' for c in checked['candidates']))
        self.assertEqual(sum(len(c['frame_observations']) for c in checked['candidates']),27)
        self.assertFalse(result['final_film'])

    async def test_changed_native_geometry_before_publication_preserves_existing_pointer(self):
        pointer=self.job/'picture-check-current.json';pointer.write_text('{"old":true}');old=pointer.read_bytes()
        self.backend._snapshot.return_value['inspection']['geometry'][next(iter(self.snapshot['inspection']['geometry']))]['transform']['Pan']=1
        with self.assertRaisesRegex(ValueError,'picture changed'):await self.commit()
        self.assertEqual(pointer.read_bytes(),old);self.assertEqual(list(self.job.glob('picture-check-*.json')),[pointer])

    async def test_changed_frame_bytes_before_publication_rejects_without_publishing(self):
        Path(self.reviews[0]['path']).write_bytes(b'changed pixels')
        with self.assertRaisesRegex(ValueError,'capture bytes'):await self.commit()
        self.assertFalse((self.job/'picture-check-current.json').exists())

    async def test_incomplete_publication_is_never_admitted(self):
        result=await self.commit();self.backend.verify_publication(result)
        with self.assertRaises((ValueError,OSError)):preview.checked_picture(self.job,self.backend.receipt)

    async def test_receipt_tampering_after_success_is_rejected(self):
        result=await self.commit();self.finish(result)
        path=Path(result['receipt_path']);obj=json.loads(path.read_text());obj['candidates'][0]['frame_observations'][0]['observation']='changed';path.write_text(json.dumps(obj))
        with self.assertRaisesRegex(ValueError,'publication'):preview.checked_picture(self.job,self.backend.receipt)

    async def test_current_capture_replacement_invalidates_old_verified_picture(self):
        result=await self.commit();self.finish(result)
        pointer=self.job/'preview-current.json';obj=json.loads(pointer.read_text());obj['frames'][0]['record_frame']+=1;pointer.write_text(json.dumps(obj))
        with self.assertRaisesRegex(ValueError,'inputs changed'):preview.checked_picture(self.job,self.backend.receipt)

    async def test_official_commit_cannot_skip_trusted_guard(self):
        with self.assertRaisesRegex(ValueError,'publication guard'):
            await preview.commit_picture_review_with_call(self.backend,self.root,self.plan_path,self.digest,self.reviews)
        self.assertFalse((self.job/'picture-check-current.json').exists())

    async def test_missing_or_negative_frame_observation_blocks_the_business(self):
        self.reviews[0]['orientation_correct']=False
        with self.assertRaisesRegex(ValueError,'geometry observation'):await self.commit()
        self.backend._snapshot.assert_not_called()

    def test_changed_png_cannot_attach_to_capture_journal(self):
        Path(self.reviews[0]['path']).write_bytes(b'changed')
        with self.assertRaises(Exception):picture.OfficialPictureBackend(self.root,self.plan_path,self.digest)

    def test_capture_unknown_or_missing_closed_business_receipt_rejects(self):
        (self.capture_journal/'operation-0003.unknown.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'closed successful'):picture.OfficialPictureBackend(self.root,self.plan_path,self.digest)
        (self.capture_journal/'operation-0003.unknown.json').unlink()
        (self.capture_journal/'business-result.json').unlink()
        with self.assertRaisesRegex(ValueError,'one closed official capture'):picture.OfficialPictureBackend(self.root,self.plan_path,self.digest)

    def test_changed_exact_capture_clock_artifact_rejects_before_native_client(self):
        path=next(Path(p) for p in self.backend.capture_anchors if Path(p).is_relative_to(self.job/'live-source-clock-evidence'))
        path.write_bytes(b'changed clock')
        with self.assertRaisesRegex(ValueError,'clock artifact changed'):picture.OfficialPictureBackend(self.root,self.plan_path,self.digest)

    async def test_guard_cannot_be_attached_to_other_business_actions(self):
        with self.assertRaisesRegex(InternalTransportError,'commit-only'):
            await execute_business_with_call(self.backend,self.root,'capture_picture',{
                'plan_path':self.plan_path,'plan_sha256':self.digest},picture_review_guard=self.backend.before_publish)

    async def test_capture_changed_between_construction_and_lease_prevents_native_client(self):
        from scripts import resolve_timeline_backend as timeline
        Path(self.reviews[0]['path']).write_bytes(b'changed after construction')
        with patch.object(timeline,'OfficialMCP') as client:
            with self.assertRaisesRegex(ValueError,'capture bytes'):
                async with self.backend:pass
        client.assert_not_called()

    async def test_source_stamp_change_during_review_prevents_publication(self):
        path=next(iter(self.backend.sources));s=Path(path).stat()
        self.backend.source_stamps[path]=(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)
        Path(path).write_bytes(b'changed source')
        with self.assertRaisesRegex(ValueError,'source changed'):await self.commit()
        self.assertFalse((self.job/'picture-check-current.json').exists())

    async def test_published_review_with_open_authority_is_not_complete(self):
        result=await self.commit();self.finish(result)
        (self.backend.directory/'retired-authority.json').unlink()
        with self.assertRaises((OSError,ValueError)):preview.checked_picture(self.job,self.backend.receipt)

    async def test_replaced_publication_pointer_cannot_reuse_a_closed_receipt(self):
        result=await self.commit();self.finish(result)
        pointer=self.job/'picture-check-current.json';value=json.loads(pointer.read_text());value['extra']='changed';pointer.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError,'pointer changed'):preview.checked_picture(self.job,self.backend.receipt)

    async def test_current_review_clock_and_operation_records_remain_bound_after_publication(self):
        xml=self.job/'live-source-clock-evidence/review-current.fcpxml';xml.write_bytes(b'<review-clock/>')
        artifact={'format':'fcpxml','path':str(xml),'sha256':hashlib.sha256(xml.read_bytes()).hexdigest()}
        for suffix in ('prepared','dispatched','observed','verified','authority'):
            obj={'status':'verified','tool':'timeline','action':'export','artifact':artifact}
            (self.backend.directory/f'operation-0001.{suffix}.json').write_text(json.dumps(obj))
        self.backend.sequence=1
        result=await self.commit();self.finish(result)
        self.assertIsNotNone(preview.checked_picture(self.job,self.backend.receipt))
        xml.write_bytes(b'tampered current source clock')
        with self.assertRaisesRegex(ValueError,'inputs changed'):preview.checked_picture(self.job,self.backend.receipt)

    async def test_verified_clock_missing_from_publication_anchors_cannot_admit_production(self):
        result=await self.commit();self.finish(result)
        path=self.backend.directory/'business-result.json';obj=json.loads(path.read_text());obj['native_operations']=1;path.write_text(json.dumps(obj))
        with self.assertRaisesRegex(ValueError,'outside the publication input proof'):
            preview.checked_picture(self.job,self.backend.receipt)


if __name__=='__main__':unittest.main()
