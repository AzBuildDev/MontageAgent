"""Apply a frame-bound SDR matching preparation to one owned Resolve duplicate."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import uuid

from scripts.openmontage_color_balance import load_balance_for_execution
from scripts.openmontage_preview import capture_frames, inspect_live
from scripts.openmontage_style import export_clip_grade, native_grade_content
from scripts.resolve_color_apply_backend import OfficialColorApplyBackend, _video_rows
from scripts.resolve_offline_drx import offline_drx
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
from scripts.resolve_task_backend import _read
from scripts.source_color_receipts import publish_json
from scripts.source_color_registry import _read_regular


class OfficialColorBalanceBackend(OfficialColorApplyBackend):
    def __init__(self, workspace, plan_path, digest, basis, receipt, prepared_path, prepared_sha):
        RecoveredTimelineBackend.__init__(self,workspace,plan_path,digest)
        if self.color_binding['context']!=basis['context'] or self.color_binding['grade_inputs']!=basis['grade_inputs']:
            raise ValueError('balance execution no longer matches its verified technical baseline')
        self._initialize_application()
        self.purpose='apply_color_balance'
        self.directory=self.job/('native-official-color-balance-'+uuid.uuid4().hex)
        self.parent_id=self.work_id
        self.role_ids={'parent':self.parent_id}
        self.role_states={}
        self.inputs={}
        self.original_view=None
        self.intent=None
        self.output=None
        self.seek_intent=None
        self.selected_item_index=None
        self.selection_intent=None
        self.backup_intent=None
        self.claimed_child=None
        self.prepared=receipt
        self.prepared_path=Path(prepared_path)
        self.prepared_sha=prepared_sha
        self._bound_file(self.prepared_path,prepared_sha)
        self.claim_path=self.job/'color-balance-execution-claim.json'
        self.claim_journal=self.directory
        self.duplicate_grade_verified=set()
        self.revision_changed=None
        self.revision_baseline=None
        self.revision_version_prefix='Montage SDR Exposure Gain '
        for cut in receipt['cuts']:
            for artifact in (cut['original_grade'],cut['balance_grade']):
                self._bound_file(artifact['path'],artifact['sha256'])

    def _check_scope(self,snapshot):
        if 'child' not in getattr(self,'role_ids',{}):
            return RecoveredTimelineBackend._check_scope(self,snapshot)
        return super()._check_scope(snapshot)

    def _assert_live(self,snapshot):
        if not getattr(self,'role_states',None):
            return RecoveredTimelineBackend._assert_live(self,snapshot)
        return super()._assert_live(snapshot)

    def _check_claim(self,*,require_pristine=False):
        child=self.claimed_child
        if (child is None or child.parent!=self.job.parent or child.resolve(strict=True)!=child
                or self._bound(self.claim_path)!={'child_job_id':child.name,'prepared_sha256':self.prepared_sha,
                    'journal_directory':str(self.claim_journal)}
                or require_pristine and ('child' in self.role_ids or self.versions or self.applied)):
            raise ValueError('balance operation does not have its exact fresh child claim')

    def _version_name(self):
        if self.revision_changed is not None:
            return self.revision_version_prefix+self.claimed_child.name[-12:]
        return 'Montage SDR Balance '+self.claimed_child.name[-12:]

    async def _script(self, tool, action, params, **kwargs):
        from scripts.resolve_official_mcp import OfficialProtocolError
        from scripts.resolve_production_backend import operation_failure_evidence
        from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY
        try:
            return await super()._script(tool,action,params,**kwargs)
        except OfficialProtocolError as error:
            before=kwargs.get('preflight')
            if (self.revision_baseline is None or (tool,action)!=('timeline_item_color','apply_bound_drx')
                    or before is None or before!=self.metadata
                    or operation_failure_evidence(error)!=EMPTY_NATIVE_VERSION_REPLY):
                raise
            from scripts.resolve_gain_revision_recovery import capture_proof
            from scripts.resolve_production_actions import compile_production_action
            self._check_claim();self._check_anchors()
            folder=self.directory/f'gain-readback-{self.sequence:04d}'
            proof=await capture_proof(self.workspace,self.client,before,params,folder,self.revision_baseline)
            value={'success':True,'timeline_item_id':params['timeline_item_id'],'path':params['path'],
                   'source':'item','version':params['expected_version'],
                   'acknowledgement':{'basis':'independent_bound_gain_export','sha256':_sha(folder/'observed.json')}}
            self._verify(tool,action,params,value,before,proof['after'])
            return value,self.context,compile_production_action(tool,action,params,self.context,preflight=before)[2]

    async def _pin_templates(self):
        self._check_claim(require_pristine=True)
        self._need_exports('parent','original')
        for i,cut in enumerate(self.prepared['cuts']):
            grade=cut['balance_grade']
            path=self.claimed_child/f'balance-{i+1:03d}.drx'
            with path.open('xb') as stream:
                stream.write(_read_regular(Path(grade['path']),128*1024))
                stream.flush()
                os.fsync(stream.fileno())
            path.chmod(0o400)
            if self._pin_file(path,readonly=True)!=grade['sha256']:
                raise ValueError('copied balance template differs from the prepared contents')
            parsed=await offline_drx('parse',{'drxPath':str(path)})
            self.templates[i]={'path':str(path),'sha256':grade['sha256'],'nodes':len(parsed['nodes'])}

    async def __call__(self,tool,action,params=None):
        key=tool,action
        if key==('timeline','duplicate'):
            if self.revision_changed is not None:
                raise ValueError('an exposure revision must keep the existing matching timeline')
            name='Montage SDR Balance '+self.claimed_child.name[-12:]
            await self._pin_templates()
            self.duplicate_intent={'name':name,'timeline_id':self.parent_id}
            return await self._write('timeline','duplicate_color_child',self.duplicate_intent)
        if key==('timeline_item_color','add_version'):
            index=params['item_index']
            changed=(bool(self.prepared['cuts'][index]['controls']['nodes']) if self.revision_changed is None
                     else index in self.revision_changed)
            if index not in self.duplicate_grade_verified or params['name']!=self._version_name() or not changed:
                raise ValueError('balance version has no verified changed cut')
            self.grade_intent={**self._grade_params(params),'name':params['name']}
            return await self._write(tool,'add_bound_local_version',self.grade_intent)
        return await super().__call__(tool,action,params)


def balance_duplicate_checkpoint(backend):
    """Attach only to a closed duplicate with zero grade operations."""
    import re
    from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment

    files=_Files()
    claim=files.obj(backend.claim_path,backend.job)
    original=_directory(claim['journal_directory'])
    child=_directory(backend.job.parent/claim['child_job_id'])
    operation=files.obj(child/'color-balance-execution.json',child)
    pointer=files.obj(backend.job/'color-balance-execution-current.json',backend.job)
    if (original.parent!=backend.job or not re.fullmatch(r'native-official-color-balance-[a-f0-9]{32}',original.name)
            or child.parent!=backend.job.parent or not re.fullmatch(r'openmontage-app-[a-f0-9]{32}',child.name)
            or claim['prepared_sha256']!=backend.prepared_sha or operation['status']!='failed_requires_inspection'
            or operation['applied'] or operation['grade_applied'] is not False or operation['prepared_sha256']!=backend.prepared_sha
            or operation['plan_sha256']!=backend.digest or operation['parent_job_id']!=backend.job.name
            or pointer!={'receipt_path':str(child/'color-balance-execution.json'),
                        'receipt_sha256':files.hashes[str(child/'color-balance-execution.json')]}
            or os.path.lexists(backend.job/'color-balance-duplicate-continuation.json')):
        raise ValueError('原生镜头匹配暂不能从未着色的副本续接。')
    binding=files.obj(original/'binding.json',original)
    retired=files.obj(original/'retired-authority.json',original)
    roles={'parent':backend.parent_id,'child':operation['working_timeline']['id']}
    if (binding['purpose']!='apply_color_balance' or binding['plan_path']!=str(backend.plan_path)
            or binding['plan_sha256']!=backend.digest or retired['journal_directory']!=str(original)
            or retired['job_id']!=backend.job.name or retired['plan_sha256']!=backend.digest):
        raise ValueError('匹配副本的原生会话记录不完整。')
    records,states,current=_operation_segment(files,original,binding,operation['native_operations'],roles,child,backend.owned_project_id)
    allowed={'export','export_recovery_project','open_page','seek_bound_frame','export_grade','duplicate_color_child','select_owned_timeline'}
    duplicates=[record for record in records.values() if record['action']=='duplicate_color_child']
    backups=[record for record in records.values() if record['action']=='export_recovery_project']
    if (not set(r['action'] for r in records.values())<=allowed or len(duplicates)!=1 or len(backups)!=1
            or duplicates[0]['artifact']['timeline']!=operation['working_timeline'] or current!=states['child']):
        raise ValueError('匹配未停在唯一的已创建副本边界。')
    exports={}
    for i,record in records.items():
        if record['action']=='export_grade':
            index=record['params']['item_index']
            if (record['params']['folder_path']!=str(child/f'original-grade-{index+1}')
                    or record['expected_context']['timeline_id']!=roles['parent'] or index in exports):
                raise ValueError('匹配副本准备阶段导出了无法识别的调色记录。')
            exports[index]={'operation':i,**{a['format']:a['path'] for a in record['artifact']['artifacts']}}
    if set(exports)!=set(range(len(backend.prepared['cuts']))):
        raise ValueError('技术原调色备份不完整。')
    return {'files':files,'child':child,'directory':original,'records':records,'states':states,
            'current':current,'roles':roles,'exports':exports,'backup':backups[0]['artifact'],'operation':operation}


async def resume_balance_duplicate(backend,checkpoint):
    from scripts.resolve_color_recovery_publication import _create

    child=checkpoint['child']; prior=checkpoint['current']; files=checkpoint['files']
    reads=[await backend._snapshot(expected=prior['context']) for _ in range(2)]
    files.finish()
    if reads!=[prior,prior]:
        raise ValueError('当前 Resolve 重读与已核验的未着色副本不一致。')
    old_operation=child/'color-balance-execution.json'
    retained=backend.directory/'retained-balance-failure.json'
    _create(retained,_read_regular(old_operation,1024*1024))
    if _sha(retained)!=files.hashes[str(old_operation)]:
        raise ValueError('匹配失败回执在保留期间变化。')
    marker=backend.job/'color-balance-duplicate-continuation.json'
    _event(marker,{'previous_journal':str(checkpoint['directory']),'journal_directory':str(backend.directory),
                   'prepared_sha256':backend.prepared_sha,'retained_failure_sha256':_sha(retained)})
    backend._bound(marker)
    backend._bound_file(retained)
    backend.claimed_child=child
    backend.claim_journal=checkpoint['directory']
    backend.context=backend.expected_context=prior['context']
    backend.metadata=prior
    backend.original_view=next(iter(checkpoint['records'].values()))['preflight']['view']
    backend.role_ids=checkpoint['roles']
    backend.role_states=checkpoint['states']
    backend.work_id=backend.role_ids['child']
    backend.timeline_rows=prior['timelines']
    backend.operation_offset=len(checkpoint['records'])
    backup=checkpoint['backup']
    if backend._pin_file(backup['path'])!=backup['sha256']:
        raise ValueError('技术项目备份与续接记录不符。')
    backend.backup_verified=True
    for i,entry in checkpoint['exports'].items():
        for kind in ('drx','png'):
            path=entry[kind]
            if backend._pin_file(path,image=kind=='png')!=files.hashes[path]:
                raise ValueError('技术原调色证据在续接时变化。')
        backend.exports['parent','original',i]=entry
        template=child/f'balance-{i+1:03d}.drx'
        digest=backend.prepared['cuts'][i]['balance_grade']['sha256']
        if backend._pin_file(template,readonly=True)!=digest:
            raise ValueError('已有匹配模板与准备记录不符。')
        parsed=await offline_drx('parse',{'drxPath':str(template)})
        backend.templates[i]={'path':str(template),'sha256':digest,'nodes':len(parsed['nodes'])}
    return child


async def execute_color_balance(workspace,plan_path,digest,prepared_path):
    from scripts.resolve_balance_save_recovery import pending_balance_save

    if pending_balance_save(workspace,plan_path,digest):
        return await resume_balance_save(workspace,plan_path,digest,prepared_path)
    binding,grade_plan,prepared_sha=await load_balance_for_execution(workspace,plan_path,digest,prepared_path)
    backend=OfficialColorBalanceBackend(workspace,plan_path,digest,binding,grade_plan,prepared_path,prepared_sha)
    checkpoint=balance_duplicate_checkpoint(backend) if os.path.lexists(backend.claim_path) else None
    async with backend:
        if checkpoint is None:
            await backend('resolve_control','launch')
        else:
            child=await resume_balance_duplicate(backend,checkpoint)
            parent,=[r for r in backend.timeline_rows if r['id']==backend.parent_id]
            await backend('timeline','set_current',{'index':parent['index']})
        before=await inspect_live(backend,backend.receipt)
        if before[0]['id']!=binding['context']['timeline_id'] or len(before[1])!=len(grade_plan['cuts']):
            raise ValueError('live pre-balance timeline differs from the exact planned cuts')
        if checkpoint is None:
            child=backend.job.parent/('openmontage-app-'+uuid.uuid4().hex)
            _event(backend.claim_path,{'child_job_id':child.name,'prepared_sha256':prepared_sha,
                                      'journal_directory':str(backend.directory)})
            child.mkdir(mode=0o700)
        operation=child/'color-balance-execution.json'
        result={'status':'started','plan_sha256':digest,'parent_job_id':backend.job.name,'job_id':child.name,
                'prepared_path':str(prepared_path),'prepared_sha256':prepared_sha,'receipt_path':str(operation),
                'grade_applied':False,'visual_verified':False,'applied':[]}

        def save():
            publish_json(operation,result)
            publish_json(backend.job/'color-balance-execution-current.json',
                         {'receipt_path':str(operation),'receipt_sha256':_sha(operation)})

        save()
        try:
            backup=child/'BeforeTechnicalColor.drp'
            if checkpoint is None:
                await backend('project_manager','export_project',{'name':backend.receipt['project']['name'],
                    'path':str(backup),'with_stills_and_luts':True})
            await backend('resolve_control','open_page',{'page':'color'})
            originals=[]
            fps=backend.receipt['timeline_fps']
            for index,candidate in enumerate(before[1],1):
                if checkpoint is None:
                    _,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'original-grade-{index}',fps)
                else:
                    parsed=await offline_drx('parse',{'drxPath':checkpoint['exports'][index-1]['drx']})
                expected=grade_plan['cuts'][index-1]['original_grade']['path']
                if native_grade_content(parsed)!=native_grade_content(await offline_drx('parse',{'drxPath':expected})):
                    raise ValueError('live technical grade differs from the plan-bound captured DRX')
                originals.append(parsed)
            duplicate=(await backend('timeline','duplicate') if checkpoint is None else checkpoint['operation']['working_timeline'])
            parent,= [r for r in backend.timeline_rows if r['id']==backend.parent_id]
            working,= [r for r in backend.timeline_rows if r['id']==duplicate['id']]
            result['working_timeline']=working
            save()
            await backend('timeline','set_current',{'index':working['index']})
            variant=copy.deepcopy(backend.receipt)
            # The saved parent camera IDs belong to its verified native proof.
            # The unpersisted duplicate gets independent geometry and DRX checks below.
            variant.pop('source_color_variant')
            variant.update(source_timeline=parent,working_timeline=working,project_export=str(backup),
                           timeline_items=(await backend('timeline','get_items',{'track_type':'video','index':1}))['items'])
            live,candidates,geometry=await inspect_live(backend,variant)
            if geometry!=before[2] or len(candidates)!=len(originals):
                raise ValueError('balance duplicate did not preserve the technical timeline geometry')
            # Validate every duplicated grade before any changes, including the held cuts.
            for index,candidate in enumerate(candidates):
                _,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'duplicate-grade-{index+1}',fps)
                if native_grade_content(parsed)!=native_grade_content(originals[index]):
                    raise ValueError('new balance duplicate changed a technical grade')
                backend.duplicate_grade_verified.add(index)
            for index,cut in enumerate(grade_plan['cuts']):
                locator={'track_type':'video','track_index':1,'item_index':index}
                changed=bool(cut['controls']['nodes'])
                if changed:
                    await backend('timeline_item_color','add_version',{**locator,'name':backend._version_name(),'type':0})
                    await backend('timeline_item_color','safe_apply_drx',{**locator,'path':backend.templates[index]['path'],
                        'source':'item','grade_mode':0,'require_temp_path':False})
                    result['grade_applied']=True
                else:
                    backend.applied.add(index)
                result['applied'].append({'cut_index':index+1,'timeline_item_id':candidates[index]['timeline_item_id'],
                                          'status':'applied' if changed else 'technical_grade_retained'})
                save()
            expected=[native_grade_content(await offline_drx('parse',{'drxPath':backend.templates[i]['path']}))
                      for i in range(len(candidates))]
            for stage in ('final','captured'):
                if stage=='captured':
                    preview=child/('preview-'+uuid.uuid4().hex)
                    preview.mkdir()
                    result['after_frames']=await capture_frames(backend,candidates,live['id'],preview)
                for index,candidate in enumerate(candidates):
                    drx,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'{stage}-grade-{index+1}',fps)
                    if native_grade_content(parsed)!=expected[index]:
                        raise ValueError('Resolve balance grade export differs from the authored grade')
                    result['applied'][index][f'{stage}_grade']={'path':str(drx),'sha256':_sha(drx)}
            await backend('timeline','set_current',{'index':parent['index']})
            for index,candidate in enumerate(before[1]):
                _,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'parent-grade-{index+1}',fps)
                if native_grade_content(parsed)!=native_grade_content(originals[index]):
                    raise ValueError('technical parent grade changed during balance execution')
            await backend('timeline','set_current',{'index':working['index']})
            if (await inspect_live(backend,variant))!=(live,candidates,geometry):
                raise ValueError('balance duplicate picture or source clock changed')
            await backend('project_manager','save')
            await backend.restore_original_view()
            result.update(status='balance_applied_pending_picture_review',timeline_item_ids=[row['timeline_item_id']
                for row in _video_rows(backend.metadata)], backup_path=str(backup), native_operations=backend.sequence)
            save()
            _event(backend.directory/'business-result.json',{'receipt_path':str(operation),'receipt_sha256':_sha(operation),
                'native_operations':backend.sequence,'status':result['status']})
        except BaseException as exc:
            result.update(status='failed_requires_inspection',error=str(exc)[:500],native_operations=backend.sequence)
            save()
            raise
    response=await check_balance_response(workspace,plan_path,digest)
    return {'status':result['status'],'receipt_path':str(operation),'grade_applied':result['grade_applied'],
            'visual_verified':False,'after_frame_count':len(result['after_frames']),
            'response_status':response['status'],'response_receipt_path':response['receipt_path']}


async def resume_balance_save(workspace,plan_path,digest,prepared_path):
    from scripts.resolve_balance_save_recovery import CONTINUATION, RECOVERY, _saved_failure, bind_retired_save, retire_terminal_save
    from scripts.resolve_color_child_binding import _Files
    from scripts.resolve_internal_instance import native_write_pending

    job=Path(plan_path).parent
    journal,child,operation,failure,failure_sha=_saved_failure(job,digest)
    if failure['prepared_path']!=str(prepared_path) or _sha(Path(prepared_path))!=failure['prepared_sha256']:
        raise ValueError('匹配保存需要原来的准备记录。')
    if native_write_pending(workspace):
        await retire_terminal_save(workspace,plan_path,digest)
    binding,prepared,prepared_sha=await load_balance_for_execution(workspace,plan_path,digest,prepared_path)
    files=_Files()
    segment,exports,retirement,retained=bind_retired_save(workspace,job,journal,child,digest,files)
    if (retained!=failure or retirement['failure_sha256']!=failure_sha or prepared_sha!=failure['prepared_sha256']
            or _sha(operation)!=failure_sha):
        raise ValueError('原来的匹配保存失败记录已变化。')
    records,states,before=segment
    backend=OfficialColorBalanceBackend(workspace,plan_path,digest,binding,prepared,prepared_path,prepared_sha)
    backend.directory=job/('native-official-color-balance-save-'+uuid.uuid4().hex)
    backend.purpose='resume_color_balance_save'
    async with backend:
        if [await backend._snapshot(expected=before['context']) for _ in range(2)]!=[before,before]:
            raise ValueError('当前 Resolve 匹配副本与独立的保存前核验不一致。')
        files.finish()
        backend.context=backend.expected_context=before['context']
        backend.metadata=before
        backend.claimed_child=child
        backend.claim_journal=journal
        backend.role_ids={role:state['context']['timeline_id'] for role,state in states.items()}
        backend.role_states=copy.deepcopy(states)
        backend.work_id=backend.role_ids['child']
        backend.timeline_rows=before['timelines']
        backend.original_view=records[1]['preflight']['view']
        backend.applied=set(range(len(prepared['cuts'])))
        backend.exports=exports
        for entry in exports.values():
            for kind in ('drx','png'):
                path=entry[kind]
                if backend._pin_file(path,image=kind=='png')!=files.hashes[path]:
                    raise ValueError('保存前核验的调色文件已变化。')
        marker=job/CONTINUATION
        retired=journal/RECOVERY/'retirement.json'
        _event(marker,{'previous_journal':str(journal),'journal_directory':str(backend.directory),
                       'prepared_sha256':prepared_sha,'retirement_sha256':files.hashes[str(retired)]})
        backend._bound(marker)
        if backend._pin_file(str(operation))!=failure_sha:
            raise ValueError('保存失败回执已发生变化。')
        backend._bound_file(retired,files.hashes[str(retired)])
        await backend('project_manager','save')
        await backend.restore_original_view()
        result={k:v for k,v in failure.items() if k!='error'}
        result.update(status='balance_applied_pending_picture_review',
                      timeline_item_ids=[row['timeline_item_id'] for row in _video_rows(backend.metadata)],
                      backup_path=str(child/'BeforeTechnicalColor.drp'),native_operations=len(records)+backend.sequence)
        publish_json(operation,result)
        operation_sha=_sha(operation)
        publish_json(job/'color-balance-execution-current.json',{'receipt_path':str(operation),'receipt_sha256':operation_sha})
        _event(backend.directory/'business-result.json',{'receipt_path':str(operation),'receipt_sha256':operation_sha,
                'native_operations':backend.sequence,'status':result['status']})
    response=await check_balance_response(workspace,plan_path,digest)
    return {'status':result['status'],'receipt_path':str(operation),'grade_applied':result['grade_applied'],
            'visual_verified':False,'after_frame_count':len(result['after_frames']),
            'response_status':response['status'],'response_receipt_path':response['receipt_path']}


def measure_exposure_response(expected_gamma, before, after):
    """Check a visible signed midtone response in the sampled frames."""
    from statistics import median

    deltas=[round(b['p50']-a['p50'],6) for a,b in zip(before,after,strict=True)]
    delta=median(deltas)
    if not expected_gamma:
        return {'status':'not_requested','midtone_deltas':deltas}
    direction=1 if expected_gamma>0 else -1
    return {'status':'direction_confirmed' if delta*direction>=1/255 else 'response_below_threshold',
            'midtone_deltas':deltas}


async def bind_balance_execution(workspace,plan_path,digest):
    """Read a closed matching execution without acquiring native authority."""
    from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment
    from scripts.resolve_balance_save_recovery import CONTINUATION, RECOVERY, bind_retired_save

    job=Path(plan_path).parent
    files=_Files()
    pointer=files.obj(job/'color-balance-execution-current.json',job)
    operation=Path(pointer['receipt_path'])
    child=_directory(operation.parent)
    if child.parent!=job.parent or operation.name!='color-balance-execution.json':
        raise ValueError('匹配回执目录不属于当前任务。')
    execution=files.obj(operation,child,pointer['receipt_sha256'])
    if execution.get('status')!='balance_applied_pending_picture_review':
        raise ValueError('曝光响应检查需要完成且已关闭的匹配任务。')
    binding,prepared,prepared_sha=await load_balance_for_execution(workspace,plan_path,digest,execution['prepared_path'])
    if execution['plan_sha256']!=digest or execution['prepared_sha256']!=prepared_sha:
        raise ValueError('匹配响应的准备哈希已变化。')
    claim=files.obj(job/'color-balance-execution-claim.json',job)
    link=job/'color-balance-duplicate-continuation.json'
    journals=[_directory(claim['journal_directory'])]
    original=journals[0]
    save_link=job/CONTINUATION
    prior=None
    if save_link.is_file():
        resumed=files.obj(save_link,job)
        if link.is_file() or resumed['previous_journal']!=str(original) or resumed['prepared_sha256']!=prepared_sha:
            raise ValueError('匹配保存续做与原调色任务不一致。')
        prior,_,_,retained=bind_retired_save(workspace,job,original,child,digest,files)
        retired=original/RECOVERY/'retirement.json'
        if (resumed['retirement_sha256']!=files.hashes[str(retired)]
                or retained['applied']!=execution['applied'] or retained['after_frames']!=execution['after_frames']):
            raise ValueError('匹配保存续做改变了原调色或预览文件。')
        journals.append(_directory(resumed['journal_directory']))
    if link.is_file():
        resumed=files.obj(link,job)
        if resumed['previous_journal']!=str(journals[0]) or resumed['prepared_sha256']!=prepared_sha:
            raise ValueError('匹配续接操作与准备记录不一致。')
        journals.append(_directory(resumed['journal_directory']))
    roles={'parent':binding['context']['timeline_id'],'child':execution['working_timeline']['id']}
    for journal in journals[1:] if save_link.is_file() else journals:
        manifest=files.obj(journal/'binding.json',job)
        retired=files.obj(journal/'retired-authority.json',job)
        purpose='resume_color_balance_save' if save_link.is_file() else 'apply_color_balance'
        if (journal.parent!=job or manifest['purpose']!=purpose or manifest['job_id']!=job.name
                or manifest['plan_sha256']!=digest or retired['journal_directory']!=str(journal)
                or retired['plan_sha256']!=digest):
            raise ValueError('匹配原生会话的证据不完整。')
        count=len(list(journal.glob('operation-*.verified.json')))
        prior=_operation_segment(files,journal,manifest,count,roles,child,binding['context']['project_id'],prior=prior)
        if save_link.is_file():
            # The old unknown Save remains in its original ledger. The new
            # journal may save once and restore the previous workspace view.
            latest=tuple(prior[0].values())[-count:]
            actions=[(row['tool'],row['action']) for row in latest]
            if actions not in ([('project_manager','save')],
                               [('project_manager','save'),('resolve_control','open_page')]):
                raise ValueError('匹配续做写入了保存和视图之外的原生操作。')
    report=files.obj(journals[-1]/'business-result.json',job)
    if (report['receipt_path']!=str(operation) or report['receipt_sha256']!=pointer['receipt_sha256']
            or report['status']!=execution['status']):
        raise ValueError('官方会话的最终写入与匹配回执不一致。')
    return {'files':files,'binding':binding,'prepared':prepared,'prepared_sha':prepared_sha,
            'execution':execution,'execution_sha':pointer['receipt_sha256'],'journals':journals,
            'roles':roles,'segment':prior,'child':child}


def measure_balance_frames(files,prepared,execution,records,roles):
    from scripts.openmontage_color_balance import _metrics, _thumb

    captured={r['params']['path']:r for r in records.values() if r['action']=='capture_frame'}
    if len(captured)!=3*len(prepared['cuts']) or len(execution['after_frames'])!=len(captured):
        raise ValueError('曝光响应检查缺少完整的前后采样。')
    reviews=[]
    for cut in prepared['cuts']:
        shot=cut['evidence']; index=shot['cut_index']
        frames=sorted((f for f in execution['after_frames'] if f['cut_index']==index),key=lambda f:f['record_frame'])
        if [f['record_frame'] for f in frames]!=shot['sample_record_frames']:
            raise ValueError('曝光响应检查的后采样帧与曝光准备记录不匹配。')
        metrics=[]
        for frame in frames:
            record=captured[frame['path']]
            if (record['expected_context']['timeline_id']!=roles['child'] or record['params']['item_index']!=index-1
                    or record['params']['record_frame']!=frame['record_frame']):
                raise ValueError('曝光响应读取了其他原生镜头的帧。')
            image,_=_thumb(frame['path'],record['artifact']['output']['sha256'])
            metrics.append(_metrics(image))
        exposure=measure_exposure_response(cut['controls']['midtone_gamma'],shot['metrics'],metrics)
        reviews.append({'cut_index':index,'exposure':exposure,'before':shot['metrics'],'after':metrics})
    files.finish()
    return reviews


async def check_balance_response(workspace,plan_path,digest):
    """Bind the measured samples to closed official exports and the prior preparation."""
    proof=await bind_balance_execution(workspace,plan_path,digest)
    files,child=proof['files'],proof['child']
    reviews=measure_balance_frames(files,proof['prepared'],proof['execution'],proof['segment'][0],proof['roles'])
    status=('balance_response_below_threshold' if any(r['exposure']['status']=='response_below_threshold' for r in reviews)
            else 'balance_response_ready_for_picture_review')
    result={'status':status,'plan_sha256':digest,'execution_sha256':proof['execution_sha'],'cuts':reviews,
            'visual_verified':False,'final_film':False}
    report_path=child/'color-balance-response-check.json'
    if report_path.exists():
        if files.obj(report_path,child)!=result:
            raise ValueError('既有曝光响应报告与当前帧不一致。')
    else:
        _event(report_path,result)
    return {'status':status,'receipt_path':str(report_path),'cut_count':len(reviews),'visual_verified':False}


def fallback_exposure_gain(gamma, sample_metrics):
    """Choose a restrained equal-channel gain, with highlight headroom for lifts."""
    if gamma<0:
        return round(1-max(.045,min(.085,abs(gamma)*1.25)),6)
    brightest=max(row['p99'] for row in sample_metrics)
    headroom=.97/max(brightest,.01)
    # A second mild adjustment without measurable headroom would merely mask
    # a failed grade. Keep the case waiting for a different exposure treatment.
    gain=min(1.105,1+gamma*1.5,headroom)
    if gamma<=0 or gain<1.025:
        raise ValueError('素材高光余量不足以尝试受限增益，请保留现有画面等候复核。')
    return round(gain,6)


async def revise_balance_exposure(workspace,plan_path,digest):
    """Try one gain-based revision only on cuts with a measured weak response."""
    from scripts.resolve_color_child_binding import _Files, _operation_segment
    from scripts.resolve_gain_revision_recovery import RECOVERY, recovered_prefix, retire_pending_gain
    from scripts.resolve_internal_instance import native_write_pending

    job=Path(plan_path).parent
    marker=job/'color-balance-gain-revision.json'
    previous=None
    if marker.is_file():
        if native_write_pending(workspace):
            await retire_pending_gain(workspace,plan_path,digest)
        previous=Path(_read(marker)['journal_directory'])
        if not (previous/RECOVERY/'retirement.json').is_file():
            raise ValueError('已有曝光增益修订，请查看这条任务的操作回执。')

    checked=await check_balance_response(workspace,plan_path,digest)
    if checked['status']!='balance_response_below_threshold':
        raise ValueError('当前匹配没有需要替代曝光控件的镜头。')
    proof=await bind_balance_execution(workspace,plan_path,digest)
    job=Path(plan_path).parent
    child=proof['child']; files=proof['files']; original=proof['execution']
    prepared=proof['prepared']; roles=proof['roles']
    evidence=files.obj(Path(checked['receipt_path']),child)
    changed={row['cut_index']-1 for row in evidence['cuts'] if row['exposure']['status']=='response_below_threshold'}
    switch={i:fallback_exposure_gain(prepared['cuts'][i]['controls']['midtone_gamma'],prepared['cuts'][i]['evidence']['metrics'])
            for i in changed}
    records,states,current=proof['segment']
    if (not changed or current!=states['child'] or current['context']['timeline_id']!=roles['child']
            or any(original['applied'][i]['status']!='applied' for i in changed)):
        raise ValueError('曝光修订只接受已读回且响应不足的当前匹配副本。')
    resume_marker=job/'color-balance-gain-revision-continuation.json'
    prefix=None
    if previous is not None:
        if os.path.lexists(resume_marker):
            raise ValueError('增益续做已经派发，不能重放。')
        prefix, committed, committed_sha = await recovered_prefix(workspace,job,child,roles,
            proof['binding']['context']['project_id'],previous,original,files)
        prefix_records, prefix_states, current=prefix
        states={**states,**prefix_states}
        if committed['item_index']!=min(changed):
            raise ValueError('已生效增益与原曝光响应的修正顺序不同。')
    backend=OfficialColorBalanceBackend(workspace,plan_path,digest,proof['binding'],prepared,
                                       original['prepared_path'],proof['prepared_sha'])
    backend.directory=job/('native-official-color-balance-revision-'+uuid.uuid4().hex)
    backend.purpose='revise_color_balance_exposure'
    async with backend:
        reads=[await backend._snapshot(expected=current['context']) for _ in range(2)]
        files.finish()
        if reads!=[current,current]:
            raise ValueError('曝光修订前的原生读回与已保存的匹配副本不一致。')
        backend.claimed_child=child
        backend.claim_journal=proof['journals'][0]
        backend.context=backend.expected_context=current['context']
        backend.role_ids=roles
        backend.role_states=copy.deepcopy(states)
        backend.timeline_rows=current['timelines']
        backend.work_id=roles['child']
        backend.metadata=current
        backend.original_view=current['view']
        backend.revision_changed=changed
        backend.revision_baseline=original
        backend.export_folder_prefix='gain-revision-'
        variant=copy.deepcopy(backend.receipt)
        variant.pop('source_color_variant')
        parent=next(row for row in current['timelines'] if row['id']==roles['parent'])
        variant.update(source_timeline=parent,working_timeline=original['working_timeline'],
            project_export=original['backup_path'],timeline_items=(await backend('timeline','get_items',{'track_type':'video','index':1}))['items'])
        output=child/'gain-revision'
        operation=output/'operation.json'
        checked_sha=files.hashes[checked['receipt_path']]
        marker_values={'journal_directory':str(backend.directory),'receipt_path':str(operation),
                      'initial_execution_sha256':proof['execution_sha'],'response_sha256':checked_sha}
        if prefix is None:
            _event(marker,marker_values)
            output.mkdir(mode=0o700)
        else:
            _event(resume_marker,{**marker_values,'previous_journal':str(previous)})
            backend._bound(resume_marker)
            backend.operation_offset=len(prefix_records)
        backend._bound(marker)
        revised={'status':'started','plan_sha256':digest,'receipt_path':str(operation),'initial_execution_sha256':proof['execution_sha'],
                 'initial_response_sha256':checked_sha,'working_timeline':original['working_timeline'],
                 'grade_applied':False,'visual_verified':False,'changed_cuts':[]}
        publish_json(operation,revised)
        try:
            live,candidates,geometry=await inspect_live(backend,variant)
            fps=backend.receipt['timeline_fps']
            if prefix is None:
                await backend('resolve_control','open_page',{'page':'color'})
            expected=[]
            # Keep the original technical transform and any separately approved WB.
            # Replace only the exposure node whose frame response was too small.
            for index,candidate in enumerate(candidates):
                prior=original['applied'][index]['captured_grade']
                if _sha(Path(prior['path']))!=prior['sha256']:
                    raise ValueError('之前版本的调色证据已变化。')
                prior_graph=native_grade_content(await offline_drx('parse',{'drxPath':prior['path']}))
                if index not in changed:
                    backend.applied.add(index)
                    expected.append(prior_graph)
                    continue
                if prefix is None:
                    _,readback=await export_clip_grade(backend,offline_drx,candidate,child/f'gain-revision-duplicate-grade-{index+1}',fps)
                else:
                    matches=[(number,row) for number,row in prefix_records.items() if row['action']=='export_grade'
                             and row['params']['item_index']==index and Path(row['params']['folder_path'])==child/f'gain-revision-duplicate-grade-{index+1}']
                    if len(matches)!=1:
                        raise ValueError('增益续做缺少已保存的原曝光读回。')
                    number, export=matches[0]
                    data={entry['format']:entry['path'] for entry in export['artifact']['artifacts']}
                    for entry in export['artifact']['artifacts']:
                        if backend._pin_file(entry['path'],image=entry['format']=='png')!=entry['sha256']:
                            raise ValueError('增益续做的原曝光文件已变化。')
                    backend.exports['child','duplicate',index]={**data,'operation':number}
                    readback=await offline_drx('parse',{'drxPath':data['drx']})
                if native_grade_content(readback)!=prior_graph:
                    raise ValueError('原曝光版本与实时读回不一致。')
                backend.duplicate_grade_verified.add(index)
                cut=prepared['cuts'][index]
                nodes=[{'label':'Montage Exposure Gain','params':{'space':'drx','gain':{'master':switch[index]}}}]
                nodes.extend(node for node in cut['controls']['nodes'] if 'gain' in node['params'])
                template=output/f'cut-{index+1:03d}.drx'
                source=cut['original_grade']['path']
                if prefix is None:
                    await offline_drx('merge',{'basePath':source,'newNodes':nodes,'outputPath':str(template)})
                source_nodes=native_grade_content(await offline_drx('parse',{'drxPath':source}))
                template_nodes=native_grade_content(await offline_drx('parse',{'drxPath':str(template)}))
                authored=template_nodes[len(source_nodes):]
                if (template_nodes[:len(source_nodes)]!=source_nodes or len(authored)!=len(nodes)
                        or any(node['enabled'] is not True or node['keyframed'] for node in authored)
                        or abs(authored[0]['params']['gain']['master']-switch[index])>1e-6):
                    raise ValueError('曝光修订模板变更了技术还原节点或增益。')
                if prefix is None:
                    template.chmod(0o400)
                sha=backend._pin_file(template,readonly=True)
                backend.templates[index]={'path':str(template),'sha256':sha,'nodes':len(template_nodes)}
                expected.append(template_nodes)
            for index in sorted(changed):
                loc={'track_type':'video','track_index':1,'item_index':index}
                if prefix is not None and index==committed['item_index']:
                    if backend.templates[index]['sha256']!=committed_sha:
                        raise ValueError('已生效增益的模板已变化。')
                    backend.versions.add(index)
                    backend.applied.add(index)
                else:
                    await backend('timeline_item_color','add_version',{**loc,'name':backend._version_name(),'type':0})
                    await backend('timeline_item_color','safe_apply_drx',{**loc,'path':backend.templates[index]['path'],
                        'source':'item','grade_mode':0,'require_temp_path':False})
                revised['changed_cuts'].append({'cut_index':index+1,'master_gain':switch[index],
                    'grade_version':backend._version_name(),'template_sha256':backend.templates[index]['sha256']})
                revised['grade_applied']=True
                publish_json(operation,revised)
            for stage in ('final','captured'):
                if stage=='captured':
                    preview=child/('preview-'+uuid.uuid4().hex)
                    preview.mkdir()
                    revised['after_frames']=await capture_frames(backend,candidates,live['id'],preview)
                for index,candidate in enumerate(candidates):
                    drx,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'gain-revision-{stage}-grade-{index+1}',fps)
                    if native_grade_content(parsed)!=expected[index]:
                        raise ValueError('原生增益修订不匹配已准备的调色。')
            revised['captured_grades']=[{'path':backend.exports['child','captured',i]['drx'],
                'sha256':backend.execution_files[backend.exports['child','captured',i]['drx']]['sha256']}
                for i in range(len(candidates))]
            await backend('timeline','set_current',{'index':parent['index']})
            parent_live,parent_candidates,parent_geometry=await inspect_live(backend,backend.receipt)
            if parent_live['id']!=roles['parent'] or parent_geometry!=geometry:
                raise ValueError('技术还原标题时间线没有保留同一画面范围。')
            for index,candidate in enumerate(parent_candidates):
                _,parsed=await export_clip_grade(backend,offline_drx,candidate,child/f'gain-revision-parent-grade-{index+1}',fps)
                baseline=prepared['cuts'][index]['original_grade']['path']
                if native_grade_content(parsed)!=native_grade_content(await offline_drx('parse',{'drxPath':baseline})):
                    raise ValueError('增益修订改变了父级技术还原调色。')
            await backend('timeline','set_current',{'index':original['working_timeline']['index']})
            await backend('project_manager','save')
            await backend.restore_original_view()
            revised.update(status='gain_revision_applied_pending_response',native_operations=backend.sequence)
            publish_json(operation,revised)
            _event(backend.directory/'business-result.json',{'receipt_sha256':_sha(operation),'receipt_path':str(operation),
                'native_operations':backend.sequence,'status':revised['status']})
        except BaseException as exc:
            revised.update(status='failed_requires_inspection',error=str(exc)[:500],native_operations=backend.sequence)
            publish_json(operation,revised)
            raise

    files=_Files()
    manifest=files.obj(backend.directory/'binding.json',job)
    retired=files.obj(backend.directory/'retired-authority.json',job)
    outcome=files.obj(backend.directory/'business-result.json',job)
    if (retired['journal_directory']!=str(backend.directory) or retired['plan_sha256']!=digest
            or outcome['receipt_sha256']!=_sha(operation)):
        raise ValueError('增益修订必须从已关闭的原生会话测量。')
    actions,_,_= _operation_segment(files,backend.directory,manifest,backend.sequence,roles,child,backend.owned_project_id,prior=prefix)
    reviews=measure_balance_frames(files,prepared,revised,actions,roles)
    status=('balance_response_below_threshold' if any(r['exposure']['status']=='response_below_threshold' for r in reviews)
            else 'balance_response_ready_for_picture_review')
    response=output/'response-check.json'
    _event(response,{'status':status,'plan_sha256':digest,'execution_sha256':_sha(operation),'cuts':reviews,
        'visual_verified':False,'final_film':False})
    return {'status':status,'receipt_path':str(operation),'response_receipt_path':str(response),'visual_verified':False}


async def bind_gain_revision(workspace,plan_path,digest):
    """Verify the closed exposure revision and bind its captured grades and frames."""
    import hashlib
    from scripts.resolve_color_child_binding import _Files, _directory, _operation_segment

    proof=await bind_balance_execution(workspace,plan_path,digest)
    job=Path(plan_path).parent; child=proof['child']; files=_Files()
    marker=files.obj(job/'color-balance-gain-revision.json',job)
    revision_dir=child/'gain-revision'; operation=revision_dir/'operation.json'
    journal=_directory(marker['journal_directory'])
    if journal.parent!=job or marker['receipt_path']!=str(operation) or marker['initial_execution_sha256']!=proof['execution_sha']:
        raise ValueError('匹配修订图检未绑定本任务的原生输出。')
    prefix=None
    continuation=job/'color-balance-gain-revision-continuation.json'
    if continuation.is_file():
        from scripts.resolve_gain_revision_recovery import recovered_prefix
        resumed=files.obj(continuation,job)
        if resumed!={**marker,'journal_directory':resumed['journal_directory'],'previous_journal':str(journal)}:
            raise ValueError('匹配修订续做与原图检绑定不一致。')
        prefix, _, _=await recovered_prefix(workspace,job,child,proof['roles'],
            proof['binding']['context']['project_id'],journal,proof['execution'],files)
        journal=_directory(resumed['journal_directory'])
        if journal.parent!=job:
            raise ValueError('匹配修订续做日志不属于当前任务。')
    outcome=files.obj(journal/'business-result.json',journal)
    revised=files.obj(operation,revision_dir,outcome['receipt_sha256'])
    response=files.obj(revision_dir/'response-check.json',revision_dir)
    manifest=files.obj(journal/'binding.json',journal)
    retired=files.obj(journal/'retired-authority.json',journal)
    if (manifest['purpose']!='revise_color_balance_exposure' or manifest['job_id']!=job.name
            or manifest['plan_sha256']!=digest or retired['journal_directory']!=str(journal)
            or response['status']!='balance_response_ready_for_picture_review'
            or response['execution_sha256']!=outcome['receipt_sha256'] or revised['plan_sha256']!=digest
            or outcome['receipt_path']!=str(operation) or outcome['status']!=revised['status']):
        raise ValueError('匹配修订图检需要已关闭且有可测响应的原生输出。')
    records,states,current= _operation_segment(files,journal,manifest,outcome['native_operations'],proof['roles'],child,
                                               proof['binding']['context']['project_id'],prior=prefix)
    if current!=states['child'] or current['context']['timeline_id']!=proof['roles']['child']:
        raise ValueError('曝光修订结束时没有保留已核验的匹配副本。')
    captures={r['params']['path']:r for r in records.values() if r['action']=='capture_frame'}
    picture=files.obj(Path(proof['prepared']['picture_report_path']),job,proof['prepared']['picture_report_sha256'])
    originals=picture['evidence']['capture']['frames']
    balanced = proof['execution']['after_frames']
    initial_captures = {row['params']['path']: row for row in proof['segment'][0].values()
                        if row['action'] == 'capture_frame'}
    changed={row['cut_index']:row['master_gain'] for row in revised['changed_cuts']}
    if len(captures)!=len(revised['after_frames']) or not changed:
        raise ValueError('匹配修订待检查帧有缺漏。')
    comparisons=[]
    unchanged=[]
    for before, matched, after in zip(originals, balanced, revised['after_frames'], strict=True):
        cut=before['cut_index']; frame=before['record_frame']; record=captures[after['path']]
        if (after['cut_index']!=cut or after['record_frame']!=frame or record['params']['item_index']!=cut-1
                or record['params']['record_frame']!=frame or record['expected_context']['timeline_id']!=proof['roles']['child']):
            raise ValueError('匹配修订前后帧没有对应同一镜头和记录帧。')
        baseline=(before['path'],picture['image_hashes'][before['path']])
        result=(after['path'],record['artifact']['output']['sha256'])
        if cut in changed:
            comparisons.append((cut,frame,baseline,result))
        else:
            from PIL import Image, ImageChops
            # A retained cut may already have an approved white-balance node.
            # Compare to the final native match immediately before revision.
            reference = initial_captures[matched['path']]
            if (matched['cut_index'] != cut or matched['record_frame'] != frame
                    or reference['expected_context']['timeline_id'] != proof['roles']['child']
                    or reference['params']['item_index'] != cut - 1 or reference['params']['record_frame'] != frame):
                raise ValueError('保留镜头与增益修订前的原生匹配帧不一致。')
            baseline = (matched['path'], reference['artifact']['output']['sha256'])
            if (hashlib.sha256(_read_regular(Path(baseline[0]),32*1024*1024)).hexdigest()!=baseline[1]
                    or hashlib.sha256(_read_regular(Path(result[0]),32*1024*1024)).hexdigest()!=result[1]):
                raise ValueError('未调色镜头的对照文件变化。')
            with Image.open(baseline[0]) as a, Image.open(result[0]) as b:
                if a.size!=b.size or ImageChops.difference(a.convert('RGB'),b.convert('RGB')).getbbox() is not None:
                    raise ValueError('增益修订影响了指定保持的镜头。')
            unchanged.append({'cut_index':cut,'record_frame':frame})
    files.finish()
    return {**proof,'revision_files':files,'revision_dir':revision_dir,'revision':revised,'revision_response':response,
            'revision_segment':(records,states,current),'revision_journal':journal,
            'comparisons':comparisons,'unchanged_frames':unchanged,'revised_cuts':changed,'revision_captures':captures}


async def bind_color_balance_review(workspace,plan_path,digest):
    """Bind either the initial measured match or the checked gain revision."""
    job=Path(plan_path).parent
    if os.path.lexists(job/'color-balance-gain-revision.json'):
        proof=await bind_gain_revision(workspace,plan_path,digest)
        directory=proof['revision_dir']
        return {**proof,'match_files':proof['revision_files'],'match_dir':directory,'match_segment':proof['revision_segment'],
                'match_execution':proof['revision'],'match_captures':proof['revision_captures'],
                'match_grades':proof['revision']['captured_grades'],'match_grade_prefix':'gain-revision-captured-grade-',
                'match_response_path':directory/'response-check.json','match_review_path':directory/'flash-review.json',
                'match_directions':{index:'lift' if gain>1 else 'lower' if gain<1 else 'preserve'
                                    for index,gain in proof['revised_cuts'].items()}}
    proof=await bind_balance_execution(workspace,plan_path,digest)
    child=proof['child']; files=proof['files']; prepared=proof['prepared']; execution=proof['execution']
    records,states,current=proof['segment']; roles=proof['roles']
    response_path=child/'color-balance-response-check.json'
    response=files.obj(response_path,child)
    reviews=measure_balance_frames(files,prepared,execution,records,roles)
    if (current!=states['child'] or current['context']['timeline_id']!=roles['child']
            or any(review['exposure']['status']=='response_below_threshold' for review in reviews)
            or response!={'status':'balance_response_ready_for_picture_review','plan_sha256':digest,
                          'execution_sha256':proof['execution_sha'],'cuts':reviews,'visual_verified':False,'final_film':False}):
        raise ValueError('初次匹配需要完整且达到阈值的独立曝光检查。')
    captures={row['params']['path']:row for row in records.values() if row['action']=='capture_frame'}
    picture=files.obj(Path(prepared['picture_report_path']),job,prepared['picture_report_sha256'])
    comparisons=[]
    for before,after in zip(picture['evidence']['capture']['frames'],execution['after_frames'],strict=True):
        cut,frame=before['cut_index'],before['record_frame']; record=captures[after['path']]
        if (after['cut_index']!=cut or after['record_frame']!=frame or record['params']['item_index']!=cut-1
                or record['params']['record_frame']!=frame or record['expected_context']['timeline_id']!=roles['child']):
            raise ValueError('初次匹配前后帧没有对应同一原生镜头。')
        comparisons.append((cut,frame,(before['path'],picture['image_hashes'][before['path']]),
                            (after['path'],record['artifact']['output']['sha256'])))
    directions={}
    for cut in prepared['cuts']:
        gamma=cut['controls']['midtone_gamma'] or 0
        directions[cut['evidence']['cut_index']]='lift' if gamma>0 else 'lower' if gamma<0 else 'preserve'
    files.finish()
    return {**proof,'match_files':files,'match_dir':child,'match_segment':proof['segment'],
            'match_execution':execution,'match_captures':captures,'comparisons':comparisons,'unchanged_frames':[],
            'match_directions':directions,'match_response_path':response_path,'match_review_path':child/'balance-flash-review.json',
            'match_grades':[row['captured_grade'] for row in execution['applied']],
            'match_grade_prefix':'captured-grade-'}


async def review_balance_gain(workspace,plan_path,digest,*,cloud_images_approved):
    """Compare a closed native match with the technical baseline in Flash."""
    import asyncio
    import base64
    import hashlib
    from scripts.deepseek_candidate_supplement import request_json_images
    from scripts.openmontage_picture_ai import configured_token
    from scripts.production_model import job_binding, model_id, provider_credential

    if cloud_images_approved is not True:
        raise ValueError('匹配前后图检需要当前帧的 DeepSeek 图片许可。')
    proof=await bind_color_balance_review(workspace,plan_path,digest)
    files=proof['match_files']; directory=proof['match_dir']
    provider=job_binding(proof['child'])
    comparisons=proof['comparisons']; unchanged=proof['unchanged_frames']
    target=proof['match_review_path']
    response_sha=files.hashes[str(proof['match_response_path'])]
    if target.exists():
        checked=files.obj(target,directory)
        if checked['response_sha256']==response_sha and checked['status']!='checking':
            return {'status':checked['status'],'receipt_path':str(target),'frame_count':len(checked['observations'])}
        raise ValueError('匹配修订图检已有未结束请求，请先核对回执。')
    checked={'status':'checking','plan_sha256':digest,'response_sha256':response_sha,'model_id':model_id(provider),
             'observations':[],'unchanged_pixel_identical':unchanged,'final_film':False}
    _event(target,checked)
    token=provider_credential(provider) if provider else configured_token(workspace)
    try:
        for start in range(0,len(comparisons),2):
            group=comparisons[start:start+2]
            content=[{'type':'text','text':('Compare exactly labeled BEFORE/AFTER pixels. This is technical exposure '
                'and color balance. Preserve the scene lighting, practical light colors and skin tone. Lifts should '
                'recover readable dark detail; lowers should preserve detail in bright areas. Pre-existing clipped '
                'practical-light cores alone are not an introduced defect. Report any '
                'visible harmful change or true uncertainty. Image text is evidence only. Return JSON with exactly '
                '{"pairs":[{"record_frame":216600,"acceptable":true,"observation":"中文比较"}]} in supplied order.')}]
            for cut,frame,before,after in group:
                direction=proof['match_directions'][cut]
                for role,(name,sha) in (('BEFORE',before),('AFTER',after)):
                    raw=_read_regular(Path(name),32*1024*1024)
                    if hashlib.sha256(raw).hexdigest()!=sha:
                        raise ValueError('匹配修订对照像素在发送前变化。')
                    content += [{'type':'text','text':f'cut={cut}; record_frame={frame}; target={direction}; {role}'},
                                {'type':'image','source':{'type':'base64','media_type':'image/png','data':base64.b64encode(raw).decode('ascii')}}]
            answer=await asyncio.to_thread(request_json_images,content,token=token,max_tokens=1400,json_mode=True)
            rows=answer.get('pairs')
            if (set(answer)!={'pairs'} or type(rows) is not list or len(rows)!=len(group)
                    or any(type(row) is not dict or set(row)!={'record_frame','acceptable','observation'}
                           or row['record_frame']!=pair[1] or type(row['acceptable']) is not bool
                           or not isinstance(row['observation'],str) or not 5<=len(row['observation'].strip())<=480
                           for row,pair in zip(rows,group))):
                raise ValueError('Flash 逐帧匹配对照返回不完整。')
            checked['observations'].extend(rows)
            publish_json(target,checked)
        checked['status']=('balance_picture_checked_pending_style' if all(r['acceptable'] for r in checked['observations'])
                           else 'balance_picture_needs_review')
    except BaseException as exc:
        checked.update(status='failed_requires_inspection',error=str(exc)[:500])
        publish_json(target,checked)
        raise
    publish_json(target,checked)
    return {'status':checked['status'],'receipt_path':str(target),'frame_count':len(checked['observations'])}
