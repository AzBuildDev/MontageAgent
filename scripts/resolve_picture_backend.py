"""Completed-duplicate picture review with capture-byte and publication proof."""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
import re
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_capture_backend import png_artifact
from scripts.resolve_production_backend import _event, _sha, MAX_EVENT
from scripts.resolve_task_backend import _read, OFFICIAL
from scripts.resolve_timeline_backend import OfficialTimelineBackend


def _local(job, path):
    path=Path(path)
    if path.resolve(strict=True)!=path or not path.is_relative_to(job):
        raise ValueError('picture proof must remain canonical in its exact task')
    return path


def validate_published_review(job, digest, path, checked):
    """A partially published official review cannot admit later production."""
    job=Path(job);path=_local(job,path);proof=checked.get('official_review')
    if not isinstance(proof,dict) or set(proof)!={'format','journal_directory','capture_receipt_sha256'} or proof['format']!='montage-official-picture-review-1':
        raise ValueError('official picture review has no publication provenance')
    journal=_local(job,proof['journal_directory'])
    if journal.parent!=job or not re.fullmatch(r'native-official-picture-review-[0-9a-f]{32}',journal.name):
        raise ValueError('official picture review journal is outside its capability')
    binding=_read(journal/'binding.json',MAX_EVENT)
    retired=_read(journal/'retired-authority.json',MAX_EVENT)
    verified=_read(journal/'publication.verified.json',MAX_EVENT)
    prepared=_read(journal/'publication.prepared.json',MAX_EVENT)
    outcome=_read(journal/'business-result.json',MAX_EVENT)
    if (binding.get('backend')!=OFFICIAL or binding.get('purpose')!='commit_picture_review'
            or binding.get('job_id')!=job.name or binding.get('plan_sha256')!=digest
            or retired.get('job_id')!=job.name or retired.get('plan_sha256')!=digest
            or retired.get('journal_directory')!=str(journal) or list(journal.glob('*.unknown.json'))
            or outcome.get('status')!='picture_checked' or outcome.get('plan_sha256')!=digest
            or outcome.get('result')!={'status':'picture_checked','receipt_path':str(path),'final_film':False}
            or verified.get('status')!='verified' or verified.get('receipt_path')!=str(path)
            or verified.get('receipt_sha256')!=_sha(path)
            or verified.get('prepared_sha256')!=_sha(journal/'publication.prepared.json')
            or prepared.get('receipt_path')!=str(path) or prepared.get('checked')!=checked
            or checked.get('plan_sha256')!=digest):
        raise ValueError('official picture publication is incomplete or changed')
    pointer=job/'picture-check-current.json'
    if (verified.get('pointer_sha256')!=_sha(pointer)
            or _read(pointer)!={'plan_sha256':digest,'receipt_path':str(path)}):
        raise ValueError('official picture pointer changed after publication')
    capture_pointer=_read(job/'preview-current.json',MAX_EVENT)
    if _sha(_local(job,capture_pointer['frame_capture_receipt']))!=proof['capture_receipt_sha256']:
        raise ValueError('official picture capture provenance changed')
    anchors=prepared.get('input_anchors')
    if not isinstance(anchors,dict) or not 1<=len(anchors)<=512:
        raise ValueError('official picture publication has no bounded input proof')
    for name,sha in anchors.items():
        if _sha(_local(job,name))!=sha:raise ValueError('official picture inputs changed after publication')
    count=outcome.get('native_operations')
    if type(count) is not int or not 0<=count<=8:
        raise ValueError('official picture native export count is invalid')
    for index in range(1,count+1):
        prefix=f'operation-{index:04d}'
        for suffix in ('prepared','dispatched','observed','verified','authority'):
            record=journal/f'{prefix}.{suffix}.json'
            if str(record) not in anchors:raise ValueError('review export journal is outside the publication input proof')
        record=_read(journal/f'{prefix}.verified.json',MAX_EVENT);artifact=record.get('artifact') or {}
        if (record.get('tool'),record.get('action'))!=('timeline','export') or anchors.get(artifact.get('path'))!=artifact.get('sha256'):
            raise ValueError('review clock export is outside the publication input proof')
    return verified


class OfficialPictureBackend(OfficialTimelineBackend):
    def __init__(self,workspace,plan_path,digest):
        super().__init__(workspace,plan_path,digest)
        self.purpose='commit_picture_review'
        self.directory=self.job/('native-official-picture-review-'+uuid.uuid4().hex)
        self.capture_anchors={};self.expected_publication=None
        from scripts.openmontage_preview import load_picture_capture
        self.capture,self.capture_pointer=load_picture_capture(self.job,digest)
        self.capture_path=Path(self.capture_pointer['frame_capture_receipt'])
        for path in (self.job/'preview-current.json',self.capture_path):self._bind(path)
        journals=list(self.job.glob('native-official-capture-*'))
        if len(journals)>64:raise ValueError('capture journal inventory exceeds the bounded review scope')
        matching=[]
        for journal in journals:
            outcome=journal/'business-result.json'
            if outcome.is_file() and _read(outcome,MAX_EVENT).get('result')==self.capture:matching.append(journal)
        if len(matching)!=1:raise ValueError('review requires one closed official capture business receipt')
        journal=_local(self.job,matching[0]);binding=self._bind(journal/'binding.json')
        outcome=self._bind(journal/'business-result.json');retired=self._bind(journal/'retired-authority.json')
        count=outcome.get('native_operations')
        if (binding.get('purpose')!='capture_picture' or binding.get('backend')!=OFFICIAL
                or binding.get('job_id')!=self.job.name or binding.get('plan_sha256')!=digest
                or binding.get('assembly_evidence_sha256')!=hashlib.sha256(canonical(self.anchors)).hexdigest()
                or retired.get('job_id')!=self.job.name or retired.get('plan_sha256')!=digest
                or retired.get('journal_directory')!=str(journal)
                or outcome.get('status')!='frames_ready_for_review' or outcome.get('plan_sha256')!=digest
                or outcome.get('picture_verified') is not False or outcome.get('final_film') is not False
                or outcome.get('original_view')!=outcome.get('restored_view')
                or type(count) is not int or not 1<=count<=64 or list(journal.glob('*.unknown.json'))):
            raise ValueError('official capture is not a closed successful restored-view operation')
        exports=[];clocks=0;pages=0
        for index in range(1,count+1):
            prefix=f'operation-{index:04d}'
            records={suffix:self._bind(journal/f'{prefix}.{suffix}.json') for suffix in ('prepared','dispatched','observed','verified','authority')}
            prepared,observed,verified=records['prepared'],records['observed'],records['verified']
            if (prepared.get('operation_id')!=prefix or prepared.get('expected_context')!=self.expected_context
                    or any(prepared.get(k)!=v for k,v in binding.items())
                    or any(records['dispatched'].get(k)!=v or verified.get(k)!=v for k,v in prepared.items())
                    or verified.get('status')!='verified' or verified.get('value')!=observed.get('value')
                    or verified.get('readback')!=observed.get('snapshot')
                    or any(records['authority'].get(k)!=v for k,v in {'operation_id':prefix,'job_id':self.job.name,'plan_sha256':digest,'journal_directory':str(journal)}.items())):
                raise ValueError('capture operation contradicts its immutable native readback')
            self._assert_live(prepared['preflight']);self._assert_live(observed['snapshot'])
            key=prepared.get('tool'),prepared.get('action')
            if key==('timeline','capture_frame'):
                if prepared['preflight']!=observed['snapshot']:
                    raise ValueError('native frame export did not preserve the bound picture state')
                artifact=verified.get('artifact') or {};output=artifact.get('output') or {}
                exports.append((prepared['params'],output))
            elif key==('timeline','export'):
                artifact=verified.get('artifact') or {};path=_local(self.job,artifact.get('path',''))
                target=Path(prepared['params'].get('path',''))
                if (artifact.get('format')!='fcpxml' or target.parent!=self.job/'live-source-clock-evidence'
                        or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',target.name)
                        or path not in (target,target/'Info.fcpxml')
                        or _sha(path)!=artifact.get('sha256')):
                    raise ValueError('capture source-clock artifact changed')
                self.capture_anchors[str(path)]=artifact['sha256'];clocks+=1
            elif key==('resolve_control','open_page'):pages+=1
            else:raise ValueError('capture journal contains an action outside frame capture')
        if (len(exports)!=len(self.capture['frames']) or len(exports)!=3*len(self.plan['shots'])
                or clocks!=2 or pages not in (0,2)):
            raise ValueError('review frame count differs from native capture proof')
        dimensions=tuple(int(self.baseline['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
        for frame,(params,output) in zip(self.capture['frames'],exports):
            path=_local(self.job,frame['path']);artifact=png_artifact(path,dimensions)
            if (params.get('path')!=str(path) or params.get('record_frame')!=frame['record_frame'] or output!=artifact):
                raise ValueError('reviewed PNG differs from its exact native capture artifact')
            self.capture_anchors[str(path)]=artifact['sha256']
        self._check_capture()

    def _bind(self,path):
        path=_local(self.job,path);value=_read(path,MAX_EVENT);sha=_sha(path)
        if value!=_read(path,MAX_EVENT) or sha!=_sha(path):raise ValueError('capture proof changed while binding')
        self.capture_anchors[str(path)]=sha
        return value

    def _check_anchors(self):
        super()._check_anchors()
        for name,sha in getattr(self,'capture_anchors',{}).items():
            if _sha(_local(self.job,name))!=sha:raise ValueError('capture bytes or current capture pointer changed during review')
        for name,stamp in getattr(self,'source_stamps',{}).items():
            s=Path(name).stat()
            if (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)!=stamp:raise ValueError('source changed during picture review')

    def _check_capture(self):
        self._check_anchors()

    async def before_publish(self,path,checked):
        self._check_capture()
        current=await self._snapshot();self._assert_live(current)
        if current!=self.metadata:raise ValueError('native picture changed before review publication')
        if not 0<=self.sequence<=8:raise ValueError('review native export count exceeds its scope')
        for index in range(1,self.sequence+1):
            prefix=f'operation-{index:04d}'
            records={suffix:self._bind(self.directory/f'{prefix}.{suffix}.json')
                for suffix in ('prepared','dispatched','observed','verified','authority')}
            record=records['verified'];artifact=record.get('artifact') or {}
            if ((record.get('tool'),record.get('action'))!=('timeline','export')
                    or record.get('status')!='verified' or artifact.get('format')!='fcpxml'):
                raise ValueError('picture review can bind only verified clock exports')
            artifact_path=_local(self.job,artifact['path'])
            if _sha(artifact_path)!=artifact['sha256']:raise ValueError('review clock export changed before publication')
            self.capture_anchors[str(artifact_path)]=artifact['sha256']
        for name,stamp in self.source_stamps.items():
            s=Path(name).stat()
            if (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns)!=stamp:raise ValueError('source changed before review publication')
        if (path.parent!=self.job or not re.fullmatch(r'picture-check-[0-9a-f]{32}\.json',path.name)
                or os.path.lexists(path) or checked.get('timeline_id')!=self.work_id
                or checked.get('plan_sha256')!=self.digest or self.expected_publication is not None):
            raise ValueError('picture publication is outside the one current review')
        proof={'format':'montage-official-picture-review-1','journal_directory':str(self.directory),
            'capture_receipt_sha256':self.capture_anchors[str(self.capture_path)]}
        self.expected_publication={**copy.deepcopy(checked),'official_review':proof}
        _event(self.directory/'publication.prepared.json',{'receipt_path':str(path),'checked':self.expected_publication,
            'input_anchors':{**self.anchors,**self.capture_anchors},'native_snapshot':current})
        return proof

    def verify_publication(self,result):
        self._check_capture();path=_local(self.job,result['receipt_path']);checked=_read(path,MAX_EVENT)
        pointer=self.job/'picture-check-current.json'
        if (self.expected_publication is None or checked!=self.expected_publication
                or result!={'status':'picture_checked','receipt_path':str(path),'final_film':False}
                or _read(pointer)!={'plan_sha256':self.digest,'receipt_path':str(path)}):
            raise ValueError('picture publication differs from its guarded result')
        _event(self.directory/'publication.verified.json',{'status':'verified','receipt_path':str(path),
            'receipt_sha256':_sha(path),'pointer_sha256':_sha(pointer),
            'prepared_sha256':_sha(self.directory/'publication.prepared.json')})


async def commit_official_picture(workspace,params):
    from scripts.resolve_internal_transport import execute_business_with_call
    async with OfficialPictureBackend(workspace,params['plan_path'],params['plan_sha256']) as backend:
        result=await execute_business_with_call(backend,Path(workspace),'commit_picture_review',params,
            picture_review_guard=backend.before_publish)
        backend.verify_publication(result)
        _event(backend.directory/'business-result.json',{'status':'picture_checked','result':result,
            'plan_sha256':backend.digest,'native_operations':backend.sequence,'final_film':False})
    validate_published_review(backend.job,backend.digest,Path(result['receipt_path']),_read(Path(result['receipt_path']),MAX_EVENT))
    return result
