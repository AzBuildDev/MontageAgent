"""Independently reconcile a completed render whose original start stays unknown.

This route never creates, starts, deletes or retries a render job. The sole
native export is a separately journalled full-grade readback. Old histories
remain immutable; original authority is retained by exclusive rename.
"""
from __future__ import annotations
import asyncio,copy,fcntl,hashlib,json,math,os,re,stat,uuid
from pathlib import Path
from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import _event,_sha,MAX_EVENT
from scripts.resolve_task_backend import _read,OFFICIAL

AUDITED_CODE='8ce2eecb406cf21870a5573a3035f849b31d709f624d80d9c9550ade32046cdb'
AUDITED_FLASH45_CODE='fddf551f51fc20232d672f040afa235d63f4b4680dcc2e9e98fdbcce7a36b766'
AUDITED_SOURCE_RECOVERY_CODE='aff8e9ad71fc82e1bd23abcb2d4914b51814aa7f1fb6ca501e65593723ccb873'
AUDITED_PORTRAIT_RECOVERY_CODE='4cfd08315342e6fd1d25010f324ba275501f58105b373993a581966b487a4ded'
AUDITED_CREATIVE_DELIVERY_CODE='aa5cd9b4b962aa4db8e22b45ceb7920ab5ff644ba39c89c91bf887838870fe5d'
AUDITED_DJI_WORKBENCH_CODE='cd1e6735be3eb6689a27aed19702a907d6680917bbf377434f96f207a5ce880a'
GRAIN_ACCEPTANCE_CODE='87f5017db6bdd4e0d369391afadc973cf1bd81f704ce37ef7649444684c9d9f7'
GRAIN_ACCEPTANCE_PLAN='0fe2433a60dd4047b100db54d83b522ce9f54843562242dcc252db560ad2d279'
GRAIN_RETIRED_RECOVERY_CODE='4ee9dd968872ceb7898aaf0651b17f6276315d42ec24bd6c917a27329dfb1dd3'
GRAIN_RETIRED_SEAL='4efe037ca4197925185010fb6127f06e9c98293225698632a5d951630c823d00'
PORTRAIT_DIRECT_CODE='ecec0ac89a15211ceabcaed112c02060c12e350dcf7f5b4e4e0609c85cfec2aa'
PORTRAIT_DIRECT_PLAN='4fac8c11d5b070b32796b53f6cec1432d33c6163c493774dd60e0bf548aa747f'
PORTRAIT_RETIRED_RECOVERY_CODE='68abbcfed2952e7859283a3eafff5c33b1c1db0b75a3883f9587c34a138e6530'
PORTRAIT_RETIRED_SEAL='1d3f3df7ba9b35960b28089d7ad2b38c9914062c7cf35efc72d8172b90fbf7c9'
SICHUAN_RETIRED_CREATIVE_CODE='c7ca27abdf171471ed78c2def18c03cbb17979debff2b9583f855fb6a9ef1e57'
SICHUAN_RETIRED_PLAN='7e5194a28fb5dd6284b7d48485a64f1ef7c4a9cb8597d2630c1993a6241eacdb'
SICHUAN_RETIRED_SEAL='8427afc199daa1fd0d3509d58f992dbd0ba433a8bbb13219b8a0ea8b33f04418'
AUDITED_BINARY='f1fa87874bd3c8e50aa5b01369cce3dd3d79fe7be7ef9593fbd819f6e9616535'
AUDITED_FAILURE={'automatic_retry_allowed':False,'failure':{'diagnostic':{'error_sha256':'afa9bd57e7fc3190661ddaef14317c47b7ee4529c2033b6b02ecc604429312cb','exception_type':'ValueError','reason':'official_script_error','reported_fixed_assertion':None},'kind':'official_protocol_error'},'status':'unknown'}
AUDITED_RECOVERY_CODESETS=frozenset({'370c8346588652884699154342a6dcf9ce8a4c0a133e48d44801f7647b060fd5',
    '17b2f9b2dbb12140929923cea8bd7214b1d6a85063256beef3a54387ce55c7fe',
    # Signed candidate that reconciled the accepted Air3s film.
    'b54ec3febdb0f76c0920ce7e3bdf13d72b2fd608a59af459251823f862f287c4',
    # Signed candidate that verified the recovered Mavic 4p render.
    'e83b887c288a40cac7e7ff22eae4da5854e36d1986e09edd4e02897f81570a4d',
    # Recovery producer that verified the creative snow-night delivery.
    'e23518665446fabc13199715369bac5fa95c1e29c121aeae02ef95f7a85aae5e', AUDITED_DJI_WORKBENCH_CODE})
OBSERVED_FLASH45_RECOVERY_CODE='17b2f9b2dbb12140929923cea8bd7214b1d6a85063256beef3a54387ce55c7fe'
INTENT='completed-delivery-reconciliation-intent.json'
SNAPSHOT={'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}

def need(ok,message):
    if not ok:raise ValueError('completed delivery: '+message)


class _RetiredDeviceRead:
    """A sealed completed output across a mount-number change, file reads only.

    Every stable identity field and the original output SHA must still match.
    Historical device numbers remain in original ACK/dispatch comparisons;
    current identities are pinned separately and confer no native authority.
    """
    def __init__(self,job,proof,output):
        self.job=Path(job);self.output=Path(output);self.workspace=self.job.parent.parent
        expected=proof['technical']['identity'];actual=list(_file_identity(self.output))
        need(isinstance(expected,list) and len(expected)==8 and all(type(x) is int for x in expected)
             and expected[0]!=actual[0] and expected[1:]==actual[1:],'completed output stable identity changed')
        self.old_device=expected[0];self.new_device=actual[0];self.identity=tuple(actual)
        parent=self.output.parent;info=parent.lstat()
        need(self.output.resolve(strict=True)==self.output and parent.resolve(strict=True)==parent
             and stat.S_ISREG(actual[5]) and actual[6]==os.getuid() and actual[7]==1
             and 0<actual[2]<=2*1024**3
             and stat.S_ISDIR(info.st_mode) and info.st_uid==os.getuid() and not info.st_mode&0o022
             and info.st_dev==self.new_device and self.job.stat().st_dev==self.new_device,
             'completed output mount observation is unsafe')
        self.directory=(info.st_dev,info.st_ino)
        self.check()
        from scripts.resolve_color_child_binding import _Files
        _Files().read(self.output,root=self.job,expected=proof['technical']['sha256'],source=True)
        self.check()

    def check(self):
        from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
        need(not any(os.path.lexists(self.workspace/'work'/name) for name in
                     (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER)),
             'archived mount observation cannot borrow active native authority')
        info=self.output.parent.lstat()
        need(self.output.resolve(strict=True)==self.output and self.output.parent.resolve(strict=True)==self.output.parent
             and _file_identity(self.output)==self.identity and (info.st_dev,info.st_ino)==self.directory,
             'completed output changed during mount observation')

    def matches(self,expected,actual):
        self.check()
        return (len(expected)==len(actual) and len(actual) in (2,8)
                and all(type(x) is int for x in expected)
                and expected[0]==self.old_device and actual[0]==self.new_device
                and list(expected[1:])==list(actual[1:]))

    def state(self,job,digest_value,output,**kwargs):
        from scripts.resolve_delivery_backend import DeliveryJobState,_binding,_recover_delivery_state_for_read_only
        need(Path(job)==self.job and Path(output)==self.output,'foreign archived output observation')
        self.check();state=DeliveryJobState(job,digest_value,output,**kwargs,_recovery=True)
        saved=_read(state.attempt_directory/'binding.json');actual=_binding(state)
        old=saved.get('directory_identity',{});now=actual['directory_identity']
        need(set(old)=={'device','inode'} and self.matches([old['device'],old['inode']],[now['device'],now['inode']])
             and state.attempt_selection is None and not state.retained_jobs and state.retained_output is None,
             'archived directory identity or attempt selection changed')
        actual['directory_identity']=old
        need(actual==saved,'archived delivery binding changed beyond device number')
        state.directory_identity=copy.deepcopy(old)
        result=_recover_delivery_state_for_read_only(state);self.check()
        need(result.phase=='unknown' and result.pending is None,'archive observation restored delivery authority')
        return result

    def grade(self,current,saved,*,lineage=None):
        """Project only verified checkpoint input device stamps, never grade data."""
        self.check();normalized=copy.deepcopy(current)
        stamps=current.get('input_stamps',{});old=saved.get('input_stamps',{})
        need(set(stamps)==set(old)==set(current.get('input_sha256',{}))
             and current.get('input_sha256')==saved.get('input_sha256'),
             'checkpoint input set or hashes changed across mount')
        from scripts.resolve_color_checkpoint import _Inputs
        lineage = lineage or {}
        lineage_inputs = {row['path']:row['sha256'] for row in
                          (lineage.get('original_backup'), *lineage.get('grade_exports', ())) if row is not None}
        work = self.job.parent
        for name,stamp in stamps.items():
            path=Path(name)
            relative = path.relative_to(work).parts if path.is_relative_to(work) else ()
            bound_sibling=(len(relative)>1 and re.fullmatch(r'openmontage-app-[0-9a-f]{32}',relative[0])
                           and lineage_inputs.get(name)==current['input_sha256'][name])
            need((path.is_relative_to(self.job) or bound_sibling) and path.resolve(strict=True)==path
                 and list(_Inputs.stamp(path.stat()))==stamp,
                 'checkpoint input changed during mount observation')
            if stamp==old[name]:continue
            need(self.matches(old[name],stamp),'checkpoint stable identity changed')
            normalized['input_stamps'][name][0]=self.old_device
        need(normalized==saved,'checkpoint changed beyond mount number')
        self.check();return normalized

    def marker(self,path,intent,key):
        from scripts.resolve_delivery_restart import _marker_matches
        from scripts.resolve_pending_quarantine import _file_stamp
        self.check();current=list(_file_stamp(path));expected=intent['authority_stamps'][key]
        need(isinstance(expected,list) and len(expected)==8 and all(type(x) is int for x in expected)
             and expected[0]==self.old_device and current[0]==self.new_device,'retired marker moved to another device')
        normalized=copy.deepcopy(intent);normalized['authority_stamps'][key][0]=self.new_device
        result=_marker_matches(path,normalized,key,moved=True);self.check();return result


def _output_identity_matches(expected,actual,relocation):
    return list(expected)==list(actual) if relocation is None else relocation.matches(expected,actual)


def _sealed_archive_device_read(workspace,job,digest_value,directory):
    """Select device projection only from a closed immutable publication."""
    from scripts.resolve_internal_instance import native_write_pending
    seal_path=directory/'publication-seal.json'
    if native_write_pending(workspace) or not os.path.lexists(seal_path):return None
    proof=_read(directory/'proof.json',MAX_EVENT);candidate=_read(job/'final-current.json');output=Path(candidate.get('output_path',''))
    if proof['technical']['identity'][0]==_file_identity(output)[0]:return None
    seal=_read(seal_path,MAX_EVENT);receipt_path=output.parent/'completion-reconciled.json'
    need(output.parent.parent==job and re.fullmatch(r'final-[0-9a-f]{32}',output.parent.name)
         and output.name=='Film.mp4' and candidate.get('job_id')==job.name
         and candidate.get('plan_sha256')==digest_value
         and candidate.get('receipt_path')==str(receipt_path)
         and candidate.get('completion_reconciliation',{}).get('directory')==str(directory)
         and candidate==seal.get('candidate')==_read(receipt_path)
         and seal.get('format')=='montage-completed-delivery-seal-1'
         and seal.get('intent_sha256')==_sha(job/INTENT)
         and seal.get('proof_sha256')==_sha(directory/'proof.json')
         and seal.get('receipt_sha256')==_sha(receipt_path)
         and seal.get('pointer_sha256')==_sha(job/'final-current.json'),
         'mount observation requires the exact sealed publication')
    return _RetiredDeviceRead(job,proof,output)

def digest(value):return hashlib.sha256(canonical(value)).hexdigest()

def _sealed_creative_archive(archive,plan_digest,code_digest):
    """Earlier signed producers can only read their exact existing seal."""
    history={(SICHUAN_RETIRED_PLAN,SICHUAN_RETIRED_CREATIVE_CODE):SICHUAN_RETIRED_SEAL,
             (GRAIN_ACCEPTANCE_PLAN,GRAIN_RETIRED_RECOVERY_CODE):GRAIN_RETIRED_SEAL,
             (PORTRAIT_DIRECT_PLAN,PORTRAIT_RETIRED_RECOVERY_CODE):PORTRAIT_RETIRED_SEAL}
    seal=history.get((plan_digest,code_digest))
    if archive is None or seal is None:
        return False
    from scripts.source_color_registry import _read_regular
    try:
        content=_read_regular(Path(archive).parent/'publication-seal.json',MAX_EVENT)
    except (OSError,ValueError):
        return False
    return hashlib.sha256(content).hexdigest()==seal

def prefix(workspace,plan,digest_value,*,archive=None,_relocation=None):
    """Exact audited prefix, including still-unknown start; grants no SDK authority."""
    from scripts.resolve_music_reconciliation import Evidence,_inventory
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    from scripts.resolve_task_backend import _plan,task_backend,PIN
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_delivery_backend import _create_view_matches, recover_delivery_for_read_only
    workspace,plan=Path(workspace),Path(plan);job=plan.parent
    need(workspace.resolve(strict=True)==workspace and job.parent==workspace/'work' and plan.name=='assembly-plan.json','noncanonical task')
    _plan(workspace,str(plan),digest_value);need(task_backend(workspace,str(plan),digest_value)['backend']==OFFICIAL,'nonofficial task')
    e=Evidence();e.directory(workspace);e.directory(job)
    receipt=e.pin(job/'resolve-receipt.json');e.pin(plan);e.pin(job/PIN)
    where=Path(archive) if archive is not None else workspace/'work'
    if archive is not None:
        need(where.name=='authority' and where.parent.parent==job and re.fullmatch(r'native-official-completed-delivery-[0-9a-f]{32}',where.parent.name),'foreign authority archive')
        e.directory(where.parent);e.directory(where)
        if _relocation is None:
            _relocation=_sealed_archive_device_read(workspace,job,digest_value,where.parent)
    paths={key:where/(saved if archive is not None else name) for key,name,saved in
        [('active',ACTIVE_NATIVE_WRITE,'original-active-authority.json'),('session',OFFICIAL_NATIVE_SESSION,'original-session-authority.json')]}
    active=e.pin(paths['active']);session=e.pin(paths['session']);journal=Path(active.get('journal_directory',''))
    need(journal.parent==job and re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name),'foreign original journal')
    e.directory(journal);names=_inventory(journal)
    binding=e.pin(journal/'binding.json');context={'project_id':receipt['project']['id'],'timeline_id':receipt['working_timeline']['id']}
    need(active=={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,'plan_sha256':digest_value,'operation_id':'operation-0004','journal_directory':str(journal),'expected_context':context},'foreign active authority')
    need(session=={'format':'montage-official-native-session-1','job_id':job.name,'plan_sha256':digest_value,'journal_directory':str(journal),'owner_pid':session.get('owner_pid')}
         and type(session['owner_pid']) is int and session['owner_pid']>0,'foreign original session')
    original_code=binding.get('client_code_sha256')
    creative_runtime=False
    allow_context_retry=False
    if receipt.get('source_color_variant',{}).get('publication_kind')=='creative_finishing':
        from scripts.resolve_internal_transport import client_code_sha256
        allow_context_retry=(original_code==client_code_sha256()
                             or original_code==PORTRAIT_DIRECT_CODE and digest_value==PORTRAIT_DIRECT_PLAN)
        creative_runtime=allow_context_retry or original_code in (AUDITED_CREATIVE_DELIVERY_CODE, AUDITED_DJI_WORKBENCH_CODE)
        creative_runtime |= _sealed_creative_archive(archive,digest_value,original_code)
        creative_runtime |= original_code==GRAIN_ACCEPTANCE_CODE and digest_value==GRAIN_ACCEPTANCE_PLAN
    need(binding.get('backend')==OFFICIAL and binding.get('purpose')=='deliver_recovered_music'
         and binding.get('job_id')==job.name and binding.get('plan_path')==str(plan) and binding.get('plan_sha256')==digest_value
         and (creative_runtime or original_code in (AUDITED_CODE,AUDITED_FLASH45_CODE,
                                                    AUDITED_SOURCE_RECOVERY_CODE,AUDITED_PORTRAIT_RECOVERY_CODE))
         and binding.get('official_binary_sha256')==AUDITED_BINARY,'unaudited original runtime')
    clock_paths=list(journal.glob('source-clock-proof-*.json'));need(len(clock_paths)==1,'ambiguous clock proof')
    expected={'binding.json','initial-native-context.json','CurrentGradeReadback.drp','checkpoint-proof.json','delivery-track-readback.json',clock_paths[0].name,'unknown-client-close.json'}
    expected|={f'operation-{i:04d}.{s}.json' for i in range(1,4) for s in ['prepared','dispatched','observed','verified','authority']}
    expected|={f'operation-0004.{s}.json' for s in ['prepared','dispatched','unknown']}
    context_retry_files={'readonly-retry-0001.failed.json','readonly-retry-0001.result.json'}
    had_context_retry=original_code==AUDITED_CODE or allow_context_retry and bool(context_retry_files & names[0])
    if had_context_retry:
        expected|=context_retry_files
    need(names[0]==expected,'missing, extra or later original operation')
    records=[];previous=None
    for i in range(1,5):
        stem=f'operation-{i:04d}';p=e.pin(journal/(stem+'.prepared.json'));sent=e.pin(journal/(stem+'.dispatched.json'))
        key=[('project_manager','export_recovery_project'),('timeline','export'),('render','delivery_create_job'),('render','delivery_start_job')][i-1]
        need((p.get('tool'),p.get('action'))==key and p.get('operation_id')==stem and p.get('expected_context')==context
             and all(p.get(k)==v for k,v in binding.items()) and {k:v for k,v in sent.items() if k!='dispatched_at'}==p
             and type(sent.get('dispatched_at')) in (int,float) and math.isfinite(sent['dispatched_at']) and sent['dispatched_at']>0,'original dispatch changed')
        _,_,template=compile_production_action(*key,p['params'],context,preflight=p['preflight']);need(p.get('template_sha256')==template,'original action template changed')
        need(p['preflight'].get('context')==context and p['preflight'].get('rendering') is False
             and (previous is None or p['preflight']==previous),'original native chain is discontinuous')
        if i==4:
            need(canonical(e.pin(journal/(stem+'.unknown.json')))==canonical(AUDITED_FAILURE),'unaudited unknown start')
        else:
            seen=e.pin(journal/(stem+'.observed.json'));verified=e.pin(journal/(stem+'.verified.json'));authority=e.pin(journal/(stem+'.authority.json'))
            need(all(verified.get(k)==v for k,v in p.items()) and verified.get('status')=='verified'
                 and verified.get('value')==seen.get('value') and verified.get('readback')==seen.get('snapshot')
                 and authority=={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,'plan_sha256':digest_value,'operation_id':stem,'journal_directory':str(journal),'expected_context':context},'original ACK changed')
            need(seen['snapshot']==p['preflight'] or key==('render','delivery_create_job')
                 and _create_view_matches(seen['snapshot'],p['preflight'],p['params'].get('restore_timecode')),
                 'export/create changed unrelated native state')
            artifact=verified.get('artifact',{})
            if i<3:
                artifact_path=Path(artifact.get('path',''));need(artifact_path.is_relative_to(job),'export outside task')
                e.pin(artifact_path,json_file=False,limit=128*1024*1024);need(e.anchors[str(artifact_path)]==artifact.get('sha256'),'export bytes changed')
            p={**p,'ack':verified['value']};previous=seen['snapshot']
        records.append(p)
    initial=e.pin(journal/'initial-native-context.json')
    if had_context_retry:
        from scripts.resolve_official_actions import compile_action
        _,_,context_template=compile_action('connection','context',{})
        retry=e.pin(journal/'readonly-retry-0001.failed.json')
        result=e.pin(journal/'readonly-retry-0001.result.json')
        need(retry=={'action':'context','automatic_write_retry_allowed':False,'failure':{'diagnostic':{'error_sha256':hashlib.sha256(b'').hexdigest(),'exception_type':None,'reason':'official_script_error','reported_fixed_assertion':None},'kind':'official_protocol_error'},'maximum_read_attempts':2,'template_sha256':context_template,'tool':'connection'}
             and result=={'automatic_write_retry_allowed':False,'response_sha256':digest(initial),'status':'read_response_returned_requires_caller_validation'},'original context retry changed')
    need(initial=={'database_type':'Disk','identity':{**context,'project_name':receipt['project']['name'],'timeline_name':receipt['working_timeline']['name']},'resolve_version':'21.1.0.14'},'initial context changed')
    closed=e.pin(journal/'unknown-client-close.json')
    from scripts.resolve_delivery_restart import _checked_close
    _checked_close(closed.get('client'))
    need(closed.get('job_id')==job.name and closed.get('plan_sha256')==digest_value and closed.get('journal_directory')==str(journal)
         and closed.get('operation_outcome')=='unknown' and closed.get('automatic_retry_allowed') is False
         and closed.get('active_authority_sha256')==e.anchors[str(paths['active'])] and closed.get('session_authority_sha256')==e.anchors[str(paths['session'])]
         and closed.get('client',{}).get('client_close_completed') is True and closed.get('client',{}).get('parent_exit_observed') is True,'original client closure changed')
    state=records[3]['preflight'];structure=state['structure'];output=Path(records[2]['params']['output_directory'])/'Film.mp4'
    recover=recover_delivery_for_read_only if _relocation is None else _relocation.state
    need(_relocation is None or archive is not None,'mount observation requires a retired archive')
    recovered=recover(job,digest_value,output,timeline_id=receipt['working_timeline']['id'],timeline_name=receipt['working_timeline']['name'],start_frame=structure['start_frame'],end_frame=structure['end_frame'],fps=float(state['inspection']['timeline_frame_rate']),with_audio=True)
    need(records[2]['ack']==_read(job/'native-official-delivery/create-verified.json')['value'] and records[3]['params']==recovered._start_parameters(),'attempt differs from original native ACK/dispatch')
    attempt=job/'native-official-delivery';e.directory(attempt)
    need(_inventory(attempt)[0]=={'binding.json','create-dispatched.json','create-verified.json','start-dispatched.json'},'attempt has extra or later operations')
    for q in attempt.iterdir():e.pin(q)
    e.pin(clock_paths[0]);e.pin(journal/'checkpoint-proof.json');e.pin(journal/'delivery-track-readback.json')
    e.check();need(_inventory(journal)==names,'original inventory changed during read')
    return {'evidence':e,'job':job,'journal':journal,'context':context,'receipt':receipt,'session':session,'authority':paths,'snapshot':state,'state':recovered,'records':records,'clock_path':clock_paths[0],'inventory':names,'retired_device_read':_relocation}

def verified_basis(workspace,plan,value,token):
    """Rebuild closed color/music, full DRP grades and exact video/PCM clocks."""
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    from scripts.resolve_music_publication import validated_music_publication
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.openmontage_source_clock import verify_source_clock
    from scripts.resolve_recovered_delivery_backend import verify_delivery_audio_sample_clock
    from scripts.resolve_production_actions import compile_production_action
    backend=RecoveredGradeCheckpointBackend(workspace,str(plan),value['state'].digest,_lease=token)
    backend._bind_environment();job=value['job'];journal=value['journal'];snapshot=value['snapshot'];e=value['evidence']
    binding=_read(journal/'binding.json');need(binding['assembly_evidence_sha256']==digest(backend.anchors)
        and binding['source_bindings_sha256']==digest(backend.sources),'original delivery binding changed')
    candidate=_read(job/'music-apply-attempt.json')
    music=validated_music_publication(workspace,job,value['state'].digest,candidate,_lease=token)
    need({k:v for k,v in music['final_snapshot'].items() if k!='view'}=={k:v for k,v in snapshot.items() if k!='view'},'delivery picture/audio differs from published music')
    grade=verify_color_checkpoint(workspace,checkpoint={'path':str(journal/'CurrentGradeReadback.drp'),'sha256':_sha(journal/'CurrentGradeReadback.drp')},**backend.grade_inputs)
    saved_grade=_read(journal/'checkpoint-proof.json')
    if value.get('retired_device_read') is not None:
        grade=value['retired_device_read'].grade(grade,saved_grade,lineage=backend.grade_inputs)
    need(grade==saved_grade and grade['all_grade_bodies_match'] is True,'initial grade proof changed')
    clock=_read(value['clock_path']);data=clock.get('clock',{});xml=Path(data.get('xml_path',''));artifact=value['records'][1]
    native_artifact=_read(journal/'operation-0002.verified.json')['artifact']
    need(clock.get('format')=='montage-recovered-source-clock-1' and clock.get('job_id')==job.name
        and clock.get('plan_sha256')==value['state'].digest and clock.get('timeline_id')==value['context']['timeline_id']
        and clock.get('picture_approved') is False and clock.get('grade_checkpoint_sha256')==grade['checkpoint_sha256']
        and xml.is_relative_to(job/'live-source-clock-evidence') and xml.resolve(strict=True)==xml
        and native_artifact.get('path')==str(xml) and native_artifact.get('sha256')==data.get('xml_sha256')==_sha(xml),'source clock proof changed')
    track=e.pin(journal/'delivery-track-readback.json');context=value['context']
    _,_,track_hash=compile_production_action('timeline','music_track_state',{'index':candidate['track_index']},context)
    _,_,time_hash=compile_production_action('timeline_item','music_get_source_times',{'track_index':candidate['track_index'],'clip_id':candidate['media_pool_item_id'],'timeline_item_id':candidate['timeline_item']['id']},context)
    need(track.get('format')=='montage-delivery-track-readback-1' and track.get('job_id')==job.name
        and track.get('plan_sha256')==value['state'].digest and track.get('context')==context
        and track.get('snapshot_sha256')==digest(value['records'][0]['preflight'])
        and track.get('track_template_sha256')==track_hash and track['track']==music['track_value']
        and track.get('track_params')=={'index':candidate['track_index']}
        and track.get('source_template_sha256')==time_hash and track['source_time']==music['source_time_value']
        and track.get('source_params')=={'track_index':candidate['track_index'],'clip_id':candidate['media_pool_item_id'],'timeline_item_id':candidate['timeline_item']['id']}
        and track.get('published_readback_path')==music['readback_path'] and track.get('published_readback_sha256')==music['readback_sha256'],'fresh delivery audio readback changed')
    inputs=music['input_binding'];audio_path=inputs['soundtrack_path'];audio_id=candidate['media_pool_item_id']
    rows=[r for r in snapshot['inventory']['clips'] if r.get('file_path')==audio_path and r.get('id')==audio_id]
    need(len(rows)==1 and sum(r.get('file_path')==audio_path for r in snapshot['inventory']['clips'])==1,'ambiguous soundtrack inventory')
    structure=copy.deepcopy(snapshot['structure']);audio_items=[r for t in structure['tracks']['audio']['tracks'] for r in t['items']]
    need(len(audio_items)==1 and audio_items[0].get('timeline_item_id')==candidate['timeline_item']['id'] and audio_items[0].get('media_pool_item_id')==audio_id and audio_items[0].get('file_path')==audio_path,'foreign soundtrack item')
    audio_items[0]['file_exists']=True
    pcm=verify_delivery_audio_sample_clock(audio_path,audio_id,candidate['timeline_item']['id'],data.get('audio_sample_clocks'),track['source_time'])
    native=[{'timeline_item_id':r['timeline_item_id'],'source_start':r['source_start'],'source_end':r['native_source_end'],'right_offset':r['right_offset']} for t in structure['tracks']['video']['tracks'] for r in t['items']]
    ranges=verify_source_clock(xml,backend.receipt['shots'],{**backend.media,audio_path:rows[0]},structure,float(snapshot['inspection']['timeline_frame_rate']),native,audio_clock_evidence=data['audio_sample_clocks'])
    need(ranges==clock['ranges'],'source clock ranges changed')
    for p,sha in backend.sources.items():need(_sha(Path(p))==sha,'source media changed')
    backend._check_anchors();e.check()
    return backend,music,{'initial_grade':grade,'clock_ranges':ranges,'audio_sample_clock':pcm}

def _compile_reads(value):
    from scripts.resolve_official_actions import compile_action
    from scripts.resolve_production_actions import compile_production_action
    s=value['state'];rows=[]
    for label,prod,tool,action,params in [
        ('context',False,'connection','context',{}),('snapshot',True,'production','snapshot',SNAPSHOT),
        ('queue',True,'render','delivery_jobs',{}),('status',True,'render','delivery_job_status',s.status_intent())]:
        spec,script,sha=(compile_production_action(tool,action,params,value['context']) if prod else compile_action(tool,action,params))
        need(not spec.writes,'completion observer cannot mutate');rows.append((label,script,sha))
    return rows


def check_observation(value,observation):
    need(isinstance(observation,dict) and set(observation)=={'context','snapshot','queue','status'},'incomplete observation')
    for label,script,sha in _compile_reads(value):need(observation[label].get('template_sha256')==sha,'observer template changed')
    context=observation['context']['result'];expected=value['context'];receipt=value['receipt']
    need(canonical(context)==canonical({'database_type':'Disk','identity':{**expected,'project_name':receipt['project']['name'],'timeline_name':receipt['working_timeline']['name']},'resolve_version':'21.1.0.14'}),'completion native context changed')
    for label in ['snapshot','queue','status']:need(observation[label]['result'].get('context')==expected,'observer returned foreign context')
    now=observation['snapshot']['result']['value'];old=value['snapshot']
    need(canonical({k:v for k,v in now.items() if k!='view'})==canonical({k:v for k,v in old.items() if k!='view'}),'completion changed picture, audio, grades or project')
    need(now['view'] in [old['view'],{'page':'deliver','timecode':old['structure']['start_timecode']}],'unexplained completion view change')
    s=value['state'];need(canonical(observation['queue']['result']['value'])==canonical({'job_ids':[s.job_id],'rendering':False}),'completion queue is not the exact idle job')
    need(canonical(observation['status']['result']['value'])==canonical({'job_id':s.job_id,'status':{'JobStatus':'Complete','CompletionPercentage':100},'rendering':False}),'render is not Complete100 and idle')
    return now


async def _observe(client,value,check,*,audit=None):
    out={}
    for label,script,sha in _compile_reads(value):
        check()
        try:response=await client._fixed_script(script)
        except BaseException as error:
            from scripts.resolve_official_mcp import operation_failure_evidence
            empty={'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}}
            if label!='context' or audit is None or operation_failure_evidence(error)!=empty:raise
            failed=Path(str(audit)+'.failed.json');result=Path(str(audit)+'.result.json')
            _event(failed,{'template_sha256':sha,'failure':empty,'maximum_read_attempts':2,'automatic_write_retry_allowed':False})
            check()
            try:response=await client._fixed_script(script)
            except BaseException as second:
                _event(result,{'status':'read_retry_failed','failure':operation_failure_evidence(second),'automatic_write_retry_allowed':False});raise
            _event(result,{'status':'read_response_returned_requires_caller_validation','response_sha256':digest(response),'automatic_write_retry_allowed':False})
        out[label]={'template_sha256':sha,'result':response};check()
    check_observation(value,out);return out


def _delivery_loudness(movie,music):
    from scripts.openmontage_audio import measure_loudness
    binding=music['input_binding']
    soundtrack=Path(binding['soundtrack_path'])
    need(music['anchors'].get(str(soundtrack))==_sha(soundtrack),'prepared soundtrack changed')
    prepared=measure_loudness(soundtrack,-18)
    loudness=measure_loudness(movie,-18)
    need(abs(loudness['integrated_lufs']-prepared['integrated_lufs'])<=1
         and loudness['true_peak_dbfs']<=-1,'output loudness differs from prepared soundtrack')
    return loudness


def _technical(value,music,*,verify_picture_pixels=False):
    from scripts.openmontage_audio import run_command
    from scripts.openmontage_preview import validate_delivery_streams
    movie=value['state'].output;s=movie.lstat()
    before_identity=(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)
    need(movie.resolve(strict=True)==movie and stat.S_ISREG(s.st_mode) and s.st_uid==os.getuid() and s.st_nlink==1 and 0<s.st_size<=2*1024**3,'unsafe completed movie')
    raw=json.loads(run_command(['ffprobe','-v','error','-show_streams','-of','json',str(movie)],timeout=30).stdout)
    streams=validate_delivery_streams(raw,value['receipt'],value['snapshot']['structure'],True)
    run_command(['ffmpeg','-v','error','-xerror','-i',str(movie),'-map','0:v:0','-map','0:a:0','-f','null','-'],timeout=300)
    loudness=_delivery_loudness(movie,music)
    need(_file_identity(movie)==before_identity,'output identity changed during decode')
    pixel_proof = {}
    if verify_picture_pixels:
        from scripts.openmontage_dji_color import verify_task_sdr_delivery_pixels
        video, = [stream for stream in raw['streams'] if stream.get('codec_type') == 'video']
        pixel_proof['sdr_output_pixels'] = verify_task_sdr_delivery_pixels(value['state'], value['receipt'], video)
        need(_file_identity(movie)==before_identity,'output identity changed during color verification')
    movie_sha=_sha(movie);need(_file_identity(movie)==before_identity,'output changed while hashing')
    return {'output_path':str(movie),'sha256':movie_sha,'size_bytes':s.st_size,'mtime_ns':s.st_mtime_ns,
        'identity':list(before_identity),'streams':streams,'loudness':loudness,'decode_status':'passed','audio_review':'audio_not_reviewed','final_film':False,
        **pixel_proof}


def _file_identity(path):
    s=Path(path).lstat();return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)


def _normalized(value):
    return {'context':value['context'],'journal':str(value['journal']),'snapshot':value['snapshot'],
        'original_session':value['session'],'record_templates':[r['template_sha256'] for r in value['records']],
        'prefix_anchors':{k:v for k,v in value['evidence'].anchors.items() if k not in {str(p) for p in value['authority'].values()}},
        'original_inventory':sorted(value['inventory'][0]),'job_id':value['state'].job_id,'output_path':str(value['state'].output)}


def _intent(workspace,plan,digest_value):
    job=Path(plan).parent;intent=_read(job/INTENT);directory=Path(intent.get('journal_directory',''))
    need(intent.get('format')=='montage-completed-delivery-intent-1' and intent.get('job_id')==job.name and intent.get('plan_path')==str(plan)
         and intent.get('plan_sha256')==digest_value and directory.parent==job and re.fullmatch(r'native-official-completed-delivery-[0-9a-f]{32}',directory.name)
         and directory.resolve(strict=True)==directory and intent.get('old_start_outcome')=='unknown'
         and intent.get('new_render_starts')==0 and intent.get('new_render_creates')==0,'invalid completed delivery intent')
    return intent,directory


def _check_core(workspace,plan,digest_value,*,retired=False,repeat_decode=True,_relocation=None):
    """Independent consumer; no call to Resolve and no write authority."""
    from scripts.resolve_color_file_read import retained_delivery_read
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_official_mcp import OFFICIAL_BINARY
    from scripts.resolve_delivery_restart import _marker_matches,_checked_close
    from scripts.resolve_internal_transport import client_code_sha256
    intent,directory=_intent(workspace,plan,digest_value)
    code=intent['client_code_sha256']
    audited_writer=(code in ({client_code_sha256()}|AUDITED_RECOVERY_CODESETS)
                    or (retired and _sealed_creative_archive(directory/'authority',digest_value,code)))
    need(_sha(OFFICIAL_BINARY)==AUDITED_BINARY and audited_writer,'completion proof runtime is unaudited')
    need(_relocation is None or retired,'mount observation is limited to retired proof reads')
    value=prefix(workspace,plan,digest_value,archive=directory/'authority',_relocation=_relocation)
    need(digest(_normalized(value))==intent['prefix_sha256'],'retained prefix changed')
    proof=_read(directory/'proof.json',MAX_EVENT)
    reader_code=client_code_sha256()
    _checked_close(proof.get('observer_close'))
    allowed={'authority','authority/original-active-authority.json','authority/original-session-authority.json',
        'retired-authority','retired-authority/active.json','retired-authority/session.json','AfterCompletionGradeReadback.drp',
        'grade-export.prepared.json','grade-export.authority.json','grade-export.dispatched.json','grade-export.observed.json',
        'proof.json','publication-seal.json','retired-blocker.json',
        'observer-1-context.failed.json','observer-1-context.result.json','observer-2-context.failed.json','observer-2-context.result.json'}
    entries=list(directory.rglob('*'))
    need(len(entries)<=len(allowed) and all(not p.is_symlink() and p.resolve(strict=True)==p and str(p.relative_to(directory)) in allowed for p in entries),'completion proof inventory changed')
    from scripts.resolve_music_reconciliation import Evidence
    local=Evidence();local.directory(directory)
    need(local.pin(Path(plan).parent/INTENT)==intent,'completion intent changed while opening')
    for item in entries:
        if item.is_dir():local.directory(item)
        else:local.pin(item,json_file=item.suffix.lower()!='.drp',limit=128*1024**2 if item.suffix.lower()=='.drp' else MAX_EVENT)
    need(local.pin(directory/'proof.json')==proof,'completion proof changed while opening')
    with retained_delivery_read(workspace,Path(plan).parent,digest_value,directory/'authority') as token:
        backend,music,basis=verified_basis(workspace,plan,value,token)
        need(proof.get('format')=='montage-completed-delivery-proof-1' and proof.get('basis')==basis
             and proof.get('original_start_outcome')=='unknown' and proof.get('start_retry_allowed') is False,'completion basis changed')
        before=check_observation(value,proof['before']);after=check_observation(value,proof['after'])
        for index,name in [(1,'before'),(2,'after')]:
            failed=directory/f'observer-{index}-context.failed.json';result=directory/f'observer-{index}-context.result.json'
            need(os.path.lexists(failed)==os.path.lexists(result),'incomplete observer read retry')
            if os.path.lexists(failed):
                need(_read(failed)=={'template_sha256':proof[name]['context']['template_sha256'],'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error','exception_type':None,'error_sha256':hashlib.sha256(b'').hexdigest(),'reported_fixed_assertion':None}},'maximum_read_attempts':2,'automatic_write_retry_allowed':False}
                    and _read(result)=={'status':'read_response_returned_requires_caller_validation','response_sha256':digest(proof[name]['context']['result']),'automatic_write_retry_allowed':False},'observer getter retry changed')
        need(before==after and proof['before']==proof['after'],'completion was not stable across observer rounds')
        params={'name':backend.receipt['project']['name'],'path':str(directory/'AfterCompletionGradeReadback.drp'),'expected_project_id':value['context']['project_id']}
        spec,script,sha=compile_production_action('project_manager','export_recovery_project',params,value['context'],preflight=before)
        prepared=_read(directory/'grade-export.prepared.json');dispatched=_read(directory/'grade-export.dispatched.json');observed=_read(directory/'grade-export.observed.json')
        need(prepared=={'params':params,'expected_context':value['context'],'preflight':before,'template_sha256':sha,'operation':'completion_grade_export','render_retry_allowed':False}
             and {k:v for k,v in dispatched.items() if k!='dispatched_at'}==prepared
             and type(dispatched.get('dispatched_at')) in (int,float) and math.isfinite(dispatched['dispatched_at']) and dispatched['dispatched_at']>0
             and observed=={'value':{'success':True,'project_id':value['context']['project_id'],'with_stills_and_luts':True},'context':value['context'],'before':before,'after':after},'completion grade export lacks its exact journal')
        need(_read(directory/'grade-export.authority.json')=={'intent_sha256':_sha(Path(plan).parent/INTENT),'original_authority_sha256':intent['authority_sha256'],'template_sha256':sha,'client_code_sha256':intent['client_code_sha256'],'official_binary_sha256':AUDITED_BINARY},'completion export authority changed')
        need(not (directory/'grade-export.unknown.json').exists(),'completion grade export is unknown')
        artifact=Path(params['path']);grade=verify_color_checkpoint(workspace,checkpoint={'path':str(artifact),'sha256':_sha(artifact)},**backend.grade_inputs)
        if _relocation is not None:
            grade=_relocation.grade(grade,proof['grade'],lineage=backend.grade_inputs)
        need(proof['grade']==grade and grade['all_grade_bodies_match'] is True,'post-completion grade bodies changed')
        technical=proof['technical'];output=value['state'].output
        from scripts.resolve_music_reconciliation import Evidence
        output_pin=Evidence();output_pin.pin(output,json_file=False,limit=2*1024**3)
        need(_output_identity_matches(technical['identity'],_file_identity(output),_relocation) and technical['sha256']==_sha(output)
             and technical['size_bytes']==output.stat().st_size and technical['mtime_ns']==output.stat().st_mtime_ns
             and technical['output_path']==str(output) and technical['decode_status']=='passed' and technical['final_film'] is False,'completed output changed')
        # Independently rederive stream layout and loudness; immutable bytes retain
        # the producer's full-decode proof only after the closed publication below.
        from scripts.openmontage_audio import run_command
        from scripts.openmontage_preview import validate_delivery_streams
        raw=json.loads(run_command(['ffprobe','-v','error','-show_streams','-of','json',str(output)],timeout=30).stdout)
        if repeat_decode:run_command(['ffmpeg','-v','error','-xerror','-i',str(output),'-map','0:v:0','-map','0:a:0','-f','null','-'],timeout=300)
        if repeat_decode and 'sdr_output_pixels' in technical:
            from scripts.openmontage_dji_color import verify_task_sdr_delivery_pixels
            video, = [stream for stream in raw['streams'] if stream.get('codec_type') == 'video']
            need(verify_task_sdr_delivery_pixels(value['state'], value['receipt'], video) == technical['sdr_output_pixels'],
                 'independent output color readback changed')
        need(validate_delivery_streams(raw,value['receipt'],before['structure'],True)==technical['streams']
             and _delivery_loudness(output,music)==technical['loudness'],'independent technical readback changed')
        needed={**backend.anchors,**music['anchors'],**value['evidence'].anchors}
        need(canonical(needed)==canonical(proof['input_anchors']),'completion proof lost or added lineage inputs')
        for p,sha in needed.items():need(_sha(Path(p))==sha,'completion input anchor changed')
        value['evidence'].check();backend._check_anchors();output_pin.check()
        need(_output_identity_matches(technical['identity'],_file_identity(output),_relocation) and technical['sha256']==_sha(output),'output changed at final completion boundary')
        output_pin.check_identities()
    for key in ['active','session']:
        need(intent['authority_sha256'][key]==_sha(value['authority'][key]),'authority archive differs')
        if retired:
            path=directory/'retired-authority'/(key+'.json')
            matches=(_marker_matches(path,intent,key,moved=True) if _relocation is None else _relocation.marker(path,intent,key))
            need(matches,'retired original authority identity changed')
    local.check()
    need(sorted(str(p) for p in directory.rglob('*'))==sorted(str(p) for p in entries),'completion proof inventory changed during validation')
    need(_output_identity_matches(proof['technical']['identity'],_file_identity(value['state'].output),_relocation),'output changed at final proof boundary')
    need(client_code_sha256()==reader_code,'completion reader runtime changed')
    return intent,directory,value,proof

def _observed_checkpoint_resume(workspace,plan,digest_value):
    from scripts.resolve_music_reconciliation import _inventory
    intent,directory=_intent(workspace,plan,digest_value)
    need(intent.get('client_code_sha256')==OBSERVED_FLASH45_RECOVERY_CODE
         and intent.get('official_binary_sha256')==AUDITED_BINARY,'unrecognized observed checkpoint producer')
    names,_=_inventory(directory)
    need(names=={'authority','retired-authority','AfterCompletionGradeReadback.drp',
           'grade-export.prepared.json','grade-export.dispatched.json','grade-export.authority.json',
           'grade-export.observed.json'}
         and not any((Path(plan).parent/name).exists() for name in ('final-current.json','final-review-current.json'))
         and not any((directory/'retired-authority').iterdir()),'observed checkpoint is incomplete or already published')
    return intent,directory


async def reconcile_completed_delivery(workspace,plan,digest_value):
    """One separately authorized reconciliation. Never retry the original start."""
    import time
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_official_mcp import OfficialMCP,OFFICIAL_BINARY,operation_failure_evidence
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_color_file_read import retained_delivery_read,validate_file_read
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.resolve_delivery_restart import _rename_exclusive,_marker_matches,_blocker_value,_retire_blocker
    from scripts.resolve_pending_quarantine import _file_stamp,_preserve_bytes,_sync
    workspace,plan=Path(workspace),Path(plan);job=plan.parent
    lock=workspace/'work/.resolve-internal-host.lock';fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        original=os.fstat(fd)
        need(stat.S_ISREG(original.st_mode) and original.st_uid==os.getuid() and original.st_nlink==1 and not original.st_mode&0o077,'unsafe host lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        def lease():
            need(lock.resolve(strict=True)==lock and _file_identity(lock)==_file_identity_fd(fd),'host lock identity changed')
            need(os.fstat(fd)==original,'held lock changed')
        lease()
        resumed=os.path.lexists(job/INTENT)
        if resumed:
            try:
                intent,directory=_observed_checkpoint_resume(workspace,plan,digest_value)
            except (ValueError,OSError,KeyError,TypeError) as error:
                raise ValueError('completed delivery: reconciliation already claimed; no observed checkpoint can resume') from error
        value=prefix(workspace,plan,digest_value)
        try:os.kill(value['session']['owner_pid'],0)
        except ProcessLookupError:pass
        else:raise ValueError('completed delivery: original client owner is still alive')
        need(_sha(OFFICIAL_BINARY)==AUDITED_BINARY,'official binary changed')
        runtime=client_code_sha256()
        if resumed:
            need(digest(_normalized(value))==intent['prefix_sha256']
                 and all(_marker_matches(path,intent,key) for key,path in value['authority'].items()),
                 'resumed checkpoint has different original authority')
        else:
            directory=job/('native-official-completed-delivery-'+uuid.uuid4().hex);directory.mkdir(mode=0o700)
            (directory/'authority').mkdir(mode=0o700);(directory/'retired-authority').mkdir(mode=0o700)
            intent={'format':'montage-completed-delivery-intent-1','job_id':job.name,'plan_path':str(plan),'plan_sha256':digest_value,
                'journal_directory':str(directory),'prefix_sha256':digest(_normalized(value)),
                'authority_sha256':{key:_sha(path) for key,path in value['authority'].items()},
                'authority_stamps':{key:list(_file_stamp(path)) for key,path in value['authority'].items()},
                'client_code_sha256':runtime,'official_binary_sha256':AUDITED_BINARY,
                'old_start_outcome':'unknown','new_render_starts':0,'new_render_creates':0}
            _event(job/INTENT,intent)
            for key,name in [('active','original-active-authority.json'),('session','original-session-authority.json')]:
                _preserve_bytes(value['authority'][key],directory/'authority'/name,intent['authority_sha256'][key])
        with retained_delivery_read(workspace,job,digest_value) as token:
            backend,music,basis=verified_basis(workspace,plan,value,token)
            def check():
                need(client_code_sha256()==runtime and _sha(OFFICIAL_BINARY)==AUDITED_BINARY,'completion runtime changed during authorization')
                lease();validate_file_read(token,workspace,job.name,digest_value);value['evidence'].check()
            async with OfficialMCP() as client:
                if resumed:
                    artifact=directory/'AfterCompletionGradeReadback.drp'
                    observed=_read(directory/'grade-export.observed.json',MAX_EVENT)
                    before=await _observe(client,value,check)
                    after=await _observe(client,value,check)
                    need(before==after and observed['before']==observed['after']==check_observation(value,after),
                         'retained grade observation does not match the two live readbacks')
                else:
                    before=await _observe(client,value,check,audit=directory/'observer-1-context');snapshot=check_observation(value,before)
                    params={'name':value['receipt']['project']['name'],'path':str(directory/'AfterCompletionGradeReadback.drp'),'expected_project_id':value['context']['project_id']}
                    spec,script,template=compile_production_action('project_manager','export_recovery_project',params,value['context'],preflight=snapshot)
                    need(spec.writes and not os.path.lexists(Path(params['path'])),'grade readback target already exists')
                    prepared={'params':params,'expected_context':value['context'],'preflight':snapshot,'template_sha256':template,'operation':'completion_grade_export','render_retry_allowed':False}
                    _event(directory/'grade-export.prepared.json',prepared)
                    _event(directory/'grade-export.authority.json',{'intent_sha256':_sha(job/INTENT),'original_authority_sha256':intent['authority_sha256'],'template_sha256':template,'client_code_sha256':intent['client_code_sha256'],'official_binary_sha256':AUDITED_BINARY})
                    check();_event(directory/'grade-export.dispatched.json',{**prepared,'dispatched_at':time.time()})
                    try:
                        ack=await client._fixed_script(script);check()
                        need(ack=={'value':{'success':True,'project_id':value['context']['project_id'],'with_stills_and_luts':True},'context':value['context']},'grade export ACK differs')
                        artifact=Path(params['path']);previous=None;stable=0
                        for _ in range(50):
                            current=_file_identity(artifact) if artifact.is_file() else None
                            stable=stable+1 if current is not None and current==previous else 0
                            if stable>=2:break
                            previous=current;await asyncio.sleep(.1)
                        else:raise ValueError('grade readback did not settle')
                        after=await _observe(client,value,check,audit=directory/'observer-2-context');need(before==after,'native state changed during completion proof')
                        _event(directory/'grade-export.observed.json',{**ack,'before':snapshot,'after':check_observation(value,after)})
                    except BaseException as error:
                        _event(directory/'grade-export.unknown.json',{'status':'unknown','automatic_retry_allowed':False,'failure':operation_failure_evidence(error)});raise
            need(client.close_evidence()['client_close_completed'] and client.close_evidence()['parent_exit_observed'],'completion observer did not close')
            grade=verify_color_checkpoint(workspace,checkpoint={'path':str(artifact),'sha256':_sha(artifact)},**backend.grade_inputs)
            need(grade['all_grade_bodies_match'] is True,'post-completion grade differs')
            technical=_technical(value,music,verify_picture_pixels=True);check();backend._check_anchors()
            anchors={**backend.anchors,**music['anchors'],**value['evidence'].anchors}
            for key,path in value['authority'].items():
                anchors.pop(str(path),None);anchors[str(directory/'authority'/('original-'+key+'-authority.json'))]=intent['authority_sha256'][key]
            proof={'format':'montage-completed-delivery-proof-1','basis':basis,'before':before,'after':after,'grade':grade,'technical':technical,
                'input_anchors':anchors,'original_start_outcome':'unknown','start_retry_allowed':False,'observer_close':client.close_evidence()}
            _event(directory/'proof.json',proof)
        # Independent reread before touching the retained authority pair.
        _check_core(workspace,plan,digest_value)
        lease();value['evidence'].check()
        need(client_code_sha256()==runtime and _sha(OFFICIAL_BINARY)==AUDITED_BINARY,'completion runtime changed before retirement')
        blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
        _event(blocker,_blocker_value(intent))
        # Original inodes are retained. The blocker protects every intermediate
        # state, including process death after the first exclusive rename.
        for key in ['session','active']:
            need(client_code_sha256()==runtime and _sha(OFFICIAL_BINARY)==AUDITED_BINARY,'completion runtime changed before retirement')
            source=value['authority'][key];target=directory/'retired-authority'/(key+'.json')
            need(_marker_matches(source,intent,key),'original authority changed before retirement')
            _rename_exclusive(source,target);_sync(source.parent);_sync(target.parent)
            if not _marker_matches(target,intent,key,moved=True):
                if not os.path.lexists(source):_rename_exclusive(target,source)
                raise ValueError('completed delivery: displaced authority changed; retained without publication')
        _check_core(workspace,plan,digest_value,retired=True);lease()
        need(client_code_sha256()==runtime,'completion runtime changed before publication')
        output=value['state'].output;candidate_path=output.parent/'completion-reconciled.json'
        candidate=candidate_for(value,proof,directory)
        _event(candidate_path,candidate);_event(job/'final-current.json',candidate)
        _event(directory/'publication-seal.json',{'format':'montage-completed-delivery-seal-1','intent_sha256':_sha(job/INTENT),'proof_sha256':_sha(directory/'proof.json'),
            'receipt_sha256':_sha(candidate_path),'pointer_sha256':_sha(job/'final-current.json'),'candidate':candidate})
        validate_publication(workspace,job,digest_value,candidate,_retiring=True)
        _retire_blocker(workspace,directory,intent)
        validate_publication(workspace,job,digest_value,candidate);lease()
        return candidate
    finally:
        fcntl.flock(fd,fcntl.LOCK_UN);os.close(fd)


def _file_identity_fd(fd):
    s=os.fstat(fd);return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)



def candidate_for(value,proof,directory):
    output=value["state"].output;technical=proof["technical"]
    return {'job_id':value['job'].name,'plan_sha256':value['state'].digest,'status':'rendered_pending_review','receipt_path':str(output.parent/'completion-reconciled.json'),
            'output_path':str(output),'output_size':technical['size_bytes'],'output_mtime_ns':technical['mtime_ns'],
            'audio_mode':'prepared_music','decode_status':'passed','technical_probe':technical['streams'],'output_loudness':technical['loudness'],
            'original_unchanged':True,'audio_review':'audio_not_reviewed','final_film':False,
            'completion_reconciliation':{'format':'montage-completed-delivery-publication-1','directory':str(directory),'proof_sha256':_sha(directory/'proof.json'),'original_start_outcome':'unknown'}}

def validate_publication(workspace,job,digest_value,candidate,*,_retiring=False):
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_delivery_restart import _blocker_value
    workspace,job=Path(workspace),Path(job)
    intent,directory=_intent(workspace,job/'assembly-plan.json',digest_value)
    seal=_read(directory/'publication-seal.json',MAX_EVENT)
    output=Path(candidate.get('output_path',''));path=output.parent/'completion-reconciled.json'
    need(output.parent.parent==job and re.fullmatch(r'final-[0-9a-f]{32}',output.parent.name) and output.name=='Film.mp4'
         and candidate==_read(path)==_read(job/'final-current.json')==seal.get('candidate')
         and seal.get('intent_sha256')==_sha(job/INTENT) and seal.get('proof_sha256')==_sha(directory/'proof.json')
         and seal.get('receipt_sha256')==_sha(path) and seal.get('pointer_sha256')==_sha(job/'final-current.json'),'completion seal does not bind immutable receipts')
    saved_proof=_read(directory/'proof.json',MAX_EVENT);relocation=None
    if not _retiring and saved_proof['technical']['identity'][0]!=_file_identity(output)[0]:
        relocation=_RetiredDeviceRead(job,saved_proof,output)
    intent,directory,value,proof=_check_core(workspace,job/'assembly-plan.json',digest_value,retired=True,repeat_decode=False,_relocation=relocation)
    need(not any(os.path.lexists(workspace/'work'/n) for n in [ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION]),'new or retained global authority remains')
    blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
    saved=blocker if _retiring else directory/'retired-blocker.json'
    need(_read(saved)==_blocker_value(intent) and (_retiring or not os.path.lexists(blocker)),'retirement blocker changed')
    output=value['state'].output;path=output.parent/'completion-reconciled.json';seal=_read(directory/'publication-seal.json',MAX_EVENT)
    need(candidate==_read(path)==_read(job/'final-current.json')==seal.get('candidate')
        and seal.get('format')=='montage-completed-delivery-seal-1' and seal.get('intent_sha256')==_sha(job/INTENT)
        and seal.get('proof_sha256')==_sha(directory/'proof.json') and seal.get('receipt_sha256')==_sha(path) and seal.get('pointer_sha256')==_sha(job/'final-current.json'),'completion publication changed')
    need(canonical(candidate)==canonical(candidate_for(value,proof,directory)),'completion candidate does not match independent evidence')
    need(candidate.get('completion_reconciliation')=={'format':'montage-completed-delivery-publication-1','directory':str(directory),'proof_sha256':_sha(directory/'proof.json'),'original_start_outcome':'unknown'}
        and candidate.get('job_id')==job.name and candidate.get('plan_sha256')==digest_value and candidate.get('status')=='rendered_pending_review'
        and candidate.get('receipt_path')==str(path) and candidate.get('output_path')==str(output)
        and candidate.get('output_size')==proof['technical']['size_bytes'] and candidate.get('output_mtime_ns')==proof['technical']['mtime_ns']
        and candidate.get('audio_mode')=='prepared_music' and candidate.get('final_film') is False,'completion candidate changed')
    need(_output_identity_matches(proof['technical']['identity'],_file_identity(output),relocation),'output changed at final publication boundary')
    return proof


def completed_final_state(job,digest_value,*,_verified_receipt_sink=None):
    from scripts.openmontage_preview import validate_final_review
    job=Path(job);candidate=_read(job/'final-current.json');current_identity=_file_identity(Path(candidate['output_path']))
    proof=validate_publication(job.parent.parent,job,digest_value,candidate)
    state={'final_status':'rendered_pending_review','final_output':candidate['output_path'],'final_receipt_path':candidate['receipt_path'],'final_audio_mode':'prepared_music','final_can_reinspect':False}
    path=job/'final-review-current.json'
    if os.path.lexists(path):
        review=_read(path);validate_final_review(review.get('review'),'prepared_music')
        need(review=={'job_id':job.name,'plan_sha256':digest_value,'status':'completed','render_receipt_path':candidate['receipt_path'],'output_path':candidate['output_path'],'review':review['review'],'review_method':'explicit_playback_observation','final_film':True},'final human review belongs to another output')
        state.update(final_status='completed',final_receipt_path=str(path),final_review=review['review'])
    need(current_identity==_file_identity(Path(candidate['output_path'])),'output changed at final review boundary')
    if _verified_receipt_sink is not None:_verified_receipt_sink.append(copy.deepcopy(candidate))
    return state


def recovery_advice(workspace, plan, digest_value):
    """File-only eligibility, never a claim that the native render completed."""
    job = Path(plan).parent
    if os.path.lexists(job / INTENT):
        try:
            intent = _read(job / INTENT)
            directory = Path(intent.get('journal_directory', ''))
            if (directory.parent == job and re.fullmatch(r'native-official-completed-delivery-[0-9a-f]{32}', directory.name)
                    and os.path.lexists(directory / 'publication-seal.json')):
                # Another pending task cannot reclassify this sealed recovery.
                # Ordinary readback independently validates its publication.
                return None
        except (ValueError, OSError, KeyError, TypeError):
            pass
        try:
            intent,directory=_observed_checkpoint_resume(workspace,plan,digest_value)
            value=prefix(workspace,plan,digest_value)
            if digest(_normalized(value))==intent['prefix_sha256']:
                return {'final_status':'completed_delivery_recovery_required',
                        'final_receipt_path':str(directory/'grade-export.observed.json'),
                        'final_can_reinspect':False}
        except (ValueError, OSError, KeyError, TypeError):
            pass
        return {'final_status': 'completed_delivery_recovery_blocked',
                'final_receipt_path': str(job / INTENT), 'final_can_reinspect': False}
    try:
        value = prefix(workspace, plan, digest_value)
        try:
            os.kill(value['session']['owner_pid'], 0)
        except ProcessLookupError:
            pass
        else:
            return None
        value['evidence'].check()
        return {'final_status': 'completed_delivery_recovery_required',
                'final_receipt_path': str(value['journal'] / 'operation-0004.unknown.json'),
                'final_can_reinspect': False}
    except (ValueError, OSError, KeyError, TypeError):
        return None
