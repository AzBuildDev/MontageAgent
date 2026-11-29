"""Native application and roundtrip of the prepared HDR CST on an owned copy."""
import copy
import os
from pathlib import Path
import uuid

from scripts.openmontage_hdr_technical import POINTER, hdr_technical_state
from scripts.openmontage_preview import capture_frames, inspect_live, load_job
from scripts.openmontage_style import export_clip_grade, native_grade_content
from scripts.resolve_color_apply_backend import OfficialColorApplyBackend
from scripts.resolve_color_child_binding import JOB, _Files, _directory, _operation_segment
from scripts.resolve_gallery_backend import OfficialGalleryBackend
from scripts.resolve_offline_drx import offline_drx
from scripts.resolve_production_backend import _event, _sha
from scripts.source_color_receipts import publish_json, read_object_with_sha
from scripts.source_color_registry import _read_regular

CLAIM = 'hdr-technical-native-claim.json'
CONTINUATION = 'hdr-technical-native-continuation.json'
NATIVE_READY = 'hdr_cst_native_roundtrip_pending_pq_render'


def hdr_native_state(job,prepared_path,digest):
    """Describe the closed native result for navigation, without granting authority."""
    claim_path=job/CLAIM
    if not os.path.lexists(claim_path):
        return {'hdr_native_can_apply':True}
    files=_Files()
    prepared=files.obj(prepared_path,job)
    claim=files.obj(claim_path,job)
    child=_directory(claim['child_path'])
    if child.parent!=job.parent or not JOB.fullmatch(child.name) or child==job:
        raise ValueError('HDR native result left its claimed child')
    operation=child/'hdr-technical-native-operation.json'
    if not os.path.lexists(operation):
        return {'hdr_native_status':'failed_requires_inspection'}
    value=files.obj(operation,child)
    if (value.get('candidate_sha256')!=claim['prepared_sha256'] or value.get('plan_sha256')!=digest
            or claim['prepared_sha256']!=files.hashes[str(prepared_path)]):
        raise ValueError('HDR native result no longer binds the current candidates')
    state={'hdr_native_status':value['status'],'hdr_native_receipt_path':str(operation)}
    if value['status']!=NATIVE_READY:
        files.finish()
        return state
    journal=_directory(claim['journal_directory'])
    continuation=job/CONTINUATION
    if os.path.lexists(continuation):
        link=files.obj(continuation,job)
        if link['previous_journal']!=str(journal) or link['prepared_sha256']!=claim['prepared_sha256']:
            raise ValueError('HDR native continuation does not match its original claim')
        original=journal
        journal=_directory(link['journal_directory'])
        files.obj(journal/'retained-hdr-duplicate-failure.json',journal,link['retained_failure_sha256'])
        _closed_journal(files,original,job,digest)
    _closed_journal(files,journal,job,digest)
    closed=files.obj(journal/'business-result.json',journal)
    if (closed!={'status':NATIVE_READY,'receipt_path':str(operation),
                'receipt_sha256':files.hashes[str(operation)],'native_operations':value['native_operations']}
            or value.get('rendered_pixels_verified') is not False
            or value.get('visual_verified') is not False or value.get('grade_applied') is not True
            or len(value['applied'])!=len(prepared['cuts'])
            or any(row['cut_index']!=cut['cut_index'] or row['native_tool_bytes_verified'] is not True
                   for row,cut in zip(value['applied'],prepared['cuts'],strict=True))):
        raise ValueError('HDR native result cannot be read as a closed CST roundtrip')
    files.finish()
    return state


def _closed_journal(files,journal,job,digest):
    if journal.parent!=job or not journal.name.startswith('native-official-hdr-technical-'):
        raise ValueError('HDR native journal is outside the exact job')
    manifest=files.obj(journal/'binding.json',journal)
    retired=files.obj(journal/'retired-authority.json',journal)
    if (manifest.get('purpose')!='apply_hdr_technical_candidates' or manifest.get('job_id')!=job.name
            or manifest.get('plan_sha256')!=digest or retired.get('job_id')!=job.name
            or retired.get('plan_sha256')!=digest or retired.get('journal_directory')!=str(journal)
            or any(journal.glob('*.unknown.json'))):
        raise ValueError('HDR native authority or journal is unresolved')
    return manifest


class OfficialHDRTechnicalBackend(OfficialColorApplyBackend):
    def __init__(self,workspace,plan_path,digest,prepared_path,prepared,prepared_sha):
        OfficialGalleryBackend.__init__(self,workspace,plan_path,digest,prepared['source_inspection_path'])
        self._initialize_application()
        self.purpose='apply_hdr_technical_candidates'
        self.directory=self.job/('native-official-hdr-technical-'+uuid.uuid4().hex)
        self.prepared=prepared
        self.prepared_path=prepared_path
        self.prepared_sha=prepared_sha
        self.parent_id=self.work_id
        self.role_ids={'source':self.source_id,'parent':self.parent_id}
        self.role_states={}
        self.selection_intent=None
        self.backup_intent=None
        self.claimed_child=None
        self.claim_journal=self.directory
        self._bound_file(self.prepared_path,prepared_sha)
        if self._bound(self.job/POINTER)!={'receipt_path':str(prepared_path),'receipt_sha256':prepared_sha}:
            raise ValueError('HDR execution requires its current candidate receipt')
        for template in prepared['templates'].values():
            self._bound_file(template['path'],template['sha256'])

    def claim(self,child):
        path=self.job/CLAIM
        _event(path,{'child_path':str(child),'prepared_sha256':self.prepared_sha,
                     'journal_directory':str(self.directory)})
        child.mkdir(mode=0o700)
        self.claimed_child=child
        self._bound_file(path)

    def _check_claim(self,*,require_pristine=False):
        child=self.claimed_child
        if (child is None or child.parent!=self.job.parent or child==self.job
                or child.resolve(strict=True)!=child or not child.is_dir()
                or self._bound(self.job/CLAIM)!={'child_path':str(child),'prepared_sha256':self.prepared_sha,
                                                'journal_directory':str(self.claim_journal)}
                or require_pristine and ('child' in self.role_ids or self.versions or self.applied)):
            raise ValueError('HDR technical mutation has no fresh owned child claim')

    def _version_name(self):
        return 'Montage HDR Technical '+self.claimed_child.name[-12:]

    async def _duplicate(self):
        self._check_claim(require_pristine=True)
        self._need_exports('parent','original')
        for index,cut in enumerate(self.prepared['cuts']):
            template=self.prepared['templates'][cut['profile']]
            path=self.claimed_child/f'hdr-technical-{index+1:03d}.drx'
            with path.open('xb') as stream:
                stream.write(_read_regular(Path(template['path']),128*1024))
                stream.flush()
                os.fsync(stream.fileno())
            path.chmod(0o400)
            digest=self._pin_file(path,readonly=True)
            if digest!=template['sha256']:
                raise ValueError('HDR template changed before native application')
            self.templates[index]={'path':str(path),'sha256':digest,'nodes':1}
        self.duplicate_intent={'name':self._version_name(),'timeline_id':self.parent_id}
        return await self._write('timeline','duplicate_color_child',self.duplicate_intent)


async def _resume_ungraded_duplicate(backend):
    from scripts.resolve_color_recovery_publication import _create
    files=_Files()
    claim=files.obj(backend.job/CLAIM,backend.job)
    journal=_directory(claim['journal_directory'])
    child=_directory(claim['child_path'])
    operation=child/'hdr-technical-native-operation.json'
    failure=files.obj(operation,child)
    marker=backend.job/CONTINUATION
    if (journal.parent!=backend.job or not journal.name.startswith('native-official-hdr-technical-')
            or child.parent!=backend.job.parent or not JOB.fullmatch(child.name) or child==backend.job
            or os.path.lexists(marker) or claim['prepared_sha256']!=backend.prepared_sha
            or failure['candidate_sha256']!=backend.prepared_sha or failure['plan_sha256']!=backend.digest
            or failure['status']!='failed_requires_inspection' or failure['applied']
            or failure['grade_applied'] is not False
            or failure.get('error')!='child source clock export must remain fresh and exactly scoped'):
        raise ValueError('HDR native verification already attempted; inspect the retained copy and journal')
    manifest=_closed_journal(files,journal,backend.job,backend.digest)
    roles={'parent':backend.parent_id,'child':failure['working_timeline']['id']}
    if manifest.get('plan_path')!=str(backend.plan_path):
        raise ValueError('HDR duplicate lacks its closed native identity')
    records,states,snapshot=_operation_segment(files,journal,manifest,failure['native_operations'],
                                                roles,child,backend.owned_project_id)
    allowed={'export','export_recovery_project','open_page','seek_bound_frame','export_grade',
             'duplicate_color_child','select_owned_timeline'}
    duplicates=[r for r in records.values() if r['action']=='duplicate_color_child']
    backups=[r for r in records.values() if r['action']=='export_recovery_project']
    exports=[r for r in records.values() if r['action']=='export_grade']
    count=len(backend.prepared['cuts'])
    if ({record['action'] for record in records.values()}-allowed or len(duplicates)!=1
            or len(backups)!=1 or len(exports)!=count or snapshot!=states['child']
            or duplicates[0]['artifact']['timeline']!=failure['working_timeline']):
        raise ValueError('HDR duplicate did not stop at its ungraded native boundary')
    first=next(iter(records.values()))['preflight']
    if [await backend._snapshot(expected=snapshot['context']) for _ in range(2)]!=[snapshot,snapshot]:
        raise ValueError('Live Resolve does not match the retained ungraded HDR duplicate')
    files.finish()
    retained=backend.directory/'retained-hdr-duplicate-failure.json'
    _create(retained,_read_regular(operation,1024*1024))
    if _sha(retained)!=files.hashes[str(operation)]:
        raise ValueError('HDR failed receipt changed before archival')
    _event(marker,{'previous_journal':str(journal),'journal_directory':str(backend.directory),
                   'prepared_sha256':backend.prepared_sha,'retained_failure_sha256':_sha(retained)})
    backend._bound(marker)
    backend._bound_file(retained)
    backend.claimed_child=child
    backend.claim_journal=journal
    backend.work_id=roles['child']
    backend.role_ids={**roles,'source':backend.source_id}
    backend.role_states=states
    backend.metadata=snapshot
    backend.context=backend.expected_context=snapshot['context']
    backend.timeline_rows=snapshot['timelines']
    backend.original_view=first['view']
    backend.operation_offset=len(records)
    artifact=backups[0]['artifact']
    if backend._pin_file(artifact['path'])!=artifact['sha256']:
        raise ValueError('HDR recovered backup bytes changed')
    backend.backup_verified=True
    for index,record in enumerate(exports):
        if (record['params']['item_index']!=index
                or record['params']['folder_path']!=str(child/f'original-grade-{index+1}')
                or record['expected_context']['timeline_id']!=roles['parent']):
            raise ValueError('HDR recovery contains an unexpected original grade')
        entry={}
        for item in record['artifact']['artifacts']:
            if backend._pin_file(item['path'],image=item['format']=='png')!=item['sha256']:
                raise ValueError('HDR recovered original grade bytes changed')
            entry[item['format']]=item['path']
        backend.exports['parent','original',index]=entry
        template=child/f'hdr-technical-{index+1:03d}.drx'
        expected=backend.prepared['templates'][backend.prepared['cuts'][index]['profile']]['sha256']
        if backend._pin_file(template,readonly=True)!=expected:
            raise ValueError('HDR recovered template bytes changed')
        backend.templates[index]={'path':str(template),'sha256':expected,'nodes':1}
    return child,failure['working_timeline']


async def apply_hdr_technical_candidates(workspace,plan_path,digest):
    job,plan,receipt=load_job(workspace,plan_path,digest)
    state=hdr_technical_state(job,plan,receipt,digest)
    path=Path(state.get('hdr_technical_receipt_path',''))
    if not path.is_absolute():
        raise ValueError('HDR native verification needs the current prepared candidates')
    claimed=os.path.lexists(job/CLAIM)
    prepared,sha=read_object_with_sha(path)
    backend=OfficialHDRTechnicalBackend(workspace,plan_path,digest,path,prepared,sha)
    async with backend:
        if claimed:
            child,duplicate=await _resume_ungraded_duplicate(backend)
            parent,=[row for row in backend.timeline_rows if row['id']==backend.parent_id]
            await backend('timeline','set_current',{'index':parent['index']})
        else:
            await backend('resolve_control','launch')
        before=await inspect_live(backend,receipt)
        if (before[0]['id']!=prepared['working_timeline_id'] or
                [row['timeline_item_id'] for row in before[1]]!=[row['timeline_item_id'] for row in prepared['cuts']]):
            raise ValueError('HDR native cut selection changed after candidate preparation')
        if not claimed:
            child=job.parent/('openmontage-app-'+uuid.uuid4().hex)
            backend.claim(child)
        operation=child/'hdr-technical-native-operation.json'
        result={'status':'started','plan_sha256':digest,'candidate_sha256':sha,'applied':[],
                'rendered_pixels_verified':False,'visual_verified':False,'grade_applied':False}
        publish_json(operation,result)

        async def export(candidate,stage,index):
            return await export_clip_grade(backend,offline_drx,candidate,child/f'{stage}-grade-{index}',
                                           receipt['timeline_fps'])

        try:
            backup=child/'BeforeTechnicalColor.drp'
            if not claimed:
                await backend('project_manager','export_project',{'name':receipt['project']['name'],
                    'path':str(backup),'with_stills_and_luts':True})
            await backend('resolve_control','open_page',{'page':'color'})
            before_grades=[]
            for index,candidate in enumerate(before[1],1):
                if claimed:
                    parsed=await offline_drx('parse',{'drxPath':backend.exports['parent','original',index-1]['drx']})
                else:
                    _,parsed=await export(candidate,'original',index)
                before_grades.append(native_grade_content(parsed))
            if not claimed:
                duplicate=await backend._duplicate()
            parent,=[row for row in backend.timeline_rows if row['id']==backend.parent_id]
            working,=[row for row in backend.timeline_rows if row['id']==duplicate['id']]
            result['working_timeline']=working
            publish_json(operation,result)
            await backend('timeline','set_current',{'index':working['index']})
            variant=copy.deepcopy(receipt)
            variant.update(source_timeline=parent,working_timeline=working,project_export=str(backup),
                timeline_items=(await backend('timeline','get_items',{'track_type':'video','index':1}))['items'])
            live,candidates,geometry=await inspect_live(backend,variant)
            if geometry!=before[2] or len(candidates)!=len(before_grades):
                raise ValueError('HDR duplicate failed geometry or cut coverage check')
            for index,candidate in enumerate(candidates,1):
                _,parsed=await export(candidate,'duplicate',index)
                if native_grade_content(parsed)!=before_grades[index-1]:
                    raise ValueError('HDR duplicate changed the original grade before application')
            for index,candidate in enumerate(candidates):
                locator={'track_type':'video','track_index':1,'item_index':index}
                await backend('timeline_item_color','add_version',{**locator,'name':backend._version_name(),'type':0})
                await backend('timeline_item_color','safe_apply_drx',{**locator,
                    'path':backend.templates[index]['path'],'source':'item','grade_mode':0,'require_temp_path':False})
                result['grade_applied']=True
                result['applied'].append({'cut_index':index+1,'timeline_item_id':candidate['timeline_item_id'],
                                         'status':'applied_pending_native_tool_readback'})
                publish_json(operation,result)
                drx,parsed=await export(candidate,'applied',index+1)
                expected=backend.templates[index]['path']
                if native_grade_content(parsed)!=native_grade_content(await offline_drx('parse',{'drxPath':expected})):
                    raise ValueError('Native HDR grade did not roundtrip its parsed graph')
                proof=await offline_drx('verify_hdr_candidate',{'basePath':expected,'drxPath':str(drx)})
                result['applied'][-1].update(status='native_tool_verified',path=str(drx),sha256=_sha(drx),**proof)
                publish_json(operation,result)
            for index,candidate in enumerate(candidates,1):
                await export(candidate,'final',index)
            preview=child/('preview-'+uuid.uuid4().hex)
            preview.mkdir()
            result['after_frames']=await capture_frames(backend,candidates,live['id'],preview)
            for index,candidate in enumerate(candidates,1):
                drx,_=await export(candidate,'captured',index)
                await offline_drx('verify_hdr_candidate',{'basePath':backend.templates[index-1]['path'],
                                                          'drxPath':str(drx)})
            await backend('timeline','set_current',{'index':parent['index']})
            for index,candidate in enumerate(before[1],1):
                _,parsed=await export(candidate,'parent',index)
                if native_grade_content(parsed)!=before_grades[index-1]:
                    raise ValueError('HDR parent grade changed')
            await backend('timeline','set_current',{'index':working['index']})
            if (await inspect_live(backend,variant))!=(live,candidates,geometry):
                raise ValueError('HDR duplicate geometry or source binding changed')
            await backend('project_manager','save')
            await backend.restore_original_view()
            result.update(status=NATIVE_READY,native_operations=backend.sequence)
        except BaseException as exc:
            result.update(status='failed_requires_inspection',error=str(exc)[:500],native_operations=backend.sequence)
            publish_json(operation,result)
            raise
        publish_json(operation,result)
        _event(backend.directory/'business-result.json',{'status':result['status'],'receipt_path':str(operation),
            'receipt_sha256':_sha(operation),'native_operations':backend.sequence})
    return {'status':result['status'],'receipt_path':str(operation),'timeline_id':working['id'],
            'native_grade_count':len(result['applied']),'rendered_pixels_verified':False}
