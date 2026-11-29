"""Historical prefix of candidate84's failed native render, never retry authority.

A later producer must obtain two fresh terminal/idle observations before any
failure publication. This pure module cannot retire a marker or select a retry.
"""
from __future__ import annotations
import copy
import hashlib
from pathlib import Path
import re
from scripts.resolve_delivery_restart import _same,_digest,_checked_close,AUDITED_BINARY,_postflight_matches
from scripts.resolve_delivery_start_restart import validate_delivery_start_restart_publication,_copy_evidence
from scripts.resolve_production_actions import compile_production_action
AUDITED_CODE='eb72d00e04b568196232cec2de0dfbc2479626b0985455a129e6ea22b366c5cc'
AUDITED_ERROR='e920d64e72e6f5bf20eb084901c37a79bcc08ae5ac0feaa02496b9e396e73a43'
AUDITED_START_BODY='9d93a9676a73a03b537f4124ad00e45df87a369bb59a34b43c3b309dd681cc93'

class _PriorProof:
    """The independently reconstructed prior selection, never a supplied dict."""
    def __init__(self, workspace, plan_path, digest):
        from scripts.resolve_music_reconciliation import Evidence
        self.workspace=Path(workspace);self.plan_path=Path(plan_path);self.digest=digest
        self.sink=[]
        self.value=validate_delivery_start_restart_publication(self.workspace,self.plan_path,digest,_scope_sink=self.sink)
        if self.value['mode']!='restart_after_no_start' or len(self.sink)!=1:
            raise ValueError('failed-render proof requires the sealed candidate84 no-start recovery')
        self.evidence=Evidence()
        for name,sha in self.value['anchors'].items():
            self.evidence.pin(Path(name),json_file=False,limit=128*1024*1024)
            if self.evidence.anchors[name]!=sha:raise ValueError('first delivery recovery changed')
        _copy_evidence(self.evidence,self.sink[0][2])
        self.check()

    def check(self):
        from scripts.resolve_music_reconciliation import _inventory,_journal_stamp
        evidence,watched,retired=self.sink[0]
        # No cache success is trusted: every bound byte and identity is re-read.
        evidence.check();retired.check();self.evidence.check()
        if any(_inventory(Path(name))!=inventory for name,inventory in watched.items()):
            raise ValueError('first delivery recovery inventory changed')
        evidence.check_identities();retired.check_identities();self.evidence.check_identities()
        if any(_journal_stamp(Path(name))!=inv[1] for name,inv in watched.items()):
            raise ValueError('first delivery recovery directory changed after final inventory')


def verify_failed_delivery_render(workspace,plan_path,digest,*,authority_directory=None,_first=None):
    """Rebuild the historical prefix; a fresh terminal proof remains separate."""
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    from scripts.resolve_delivery_backend import DeliveryJobState
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or job.parent!=workspace/'work'):
        raise ValueError('failed-render recovery requires its exact canonical task')
    first=_PriorProof(workspace,plan_path,digest) if _first is None else _first
    if (type(first) is not _PriorProof or first.workspace!=workspace or first.plan_path!=plan_path or first.digest!=digest):
        raise ValueError('failed-render recovery cannot accept a foreign first proof')
    first.check();evidence=first.evidence;evidence.directory(job)
    if authority_directory is None:
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
    else:
        archive=Path(authority_directory)
        if (archive.name!='authority' or archive.parent.parent!=job
                or not re.fullmatch(r'native-official-delivery-failure-recovery-[0-9a-f]{32}',archive.parent.name)):
            raise ValueError('failed-render authority archive is outside its task')
        evidence.directory(archive.parent);evidence.directory(archive)
        active_path=archive/'original-active-authority.json';session_path=archive/'original-session-authority.json'
    active=evidence.pin(active_path);session=evidence.pin(session_path)
    journal=Path(active.get('journal_directory',''))
    if journal.parent!=job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name):
        raise ValueError('failed-render journal is outside its task')
    evidence.directory(journal);inventory=_inventory(journal)
    receipt=evidence.pin(job/'resolve-receipt.json')
    context={'project_id':receipt['project']['id'],'timeline_id':receipt['working_timeline']['id']}
    binding=evidence.pin(journal/'binding.json')
    first_intent=evidence.pin(job/'delivery-restart-intent.json')
    first_prefix=evidence.pin(Path(first_intent['journal_directory'])/'prefix.json')
    first_binding=evidence.pin(Path(first_prefix['original_journal'])/'binding.json')
    expected={**first_binding,'client_code_sha256':AUDITED_CODE}
    if (not _same(binding,expected) or binding.get('official_binary_sha256')!=AUDITED_BINARY
            or binding.get('job_id')!=job.name or binding.get('plan_sha256')!=digest
            or binding.get('purpose')!='deliver_recovered_music'):
        raise ValueError('failed-render journal task or code set is unaudited')
    wanted_active={'format':'montage-active-native-write-1','backend':binding['backend'],'job_id':job.name,
        'plan_sha256':digest,'operation_id':'operation-0004','journal_directory':str(journal),'expected_context':context}
    wanted_session={'format':'montage-official-native-session-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'owner_pid':session.get('owner_pid')}
    if (not _same(active,wanted_active) or not _same(session,wanted_session)
            or type(session.get('owner_pid')) is not int or session['owner_pid']<=0):
        raise ValueError('failed-render original authority pair differs')
    clocks=list(journal.glob('source-clock-proof-*.json'))
    if len(clocks)!=1:raise ValueError('failed-render history requires one source-clock proof')
    names={'binding.json','initial-native-context.json','CurrentGradeReadback.drp','checkpoint-proof.json',
        'delivery-track-readback.json','unknown-client-close.json',clocks[0].name}
    for i in (1,2,3):names.update(f'operation-{i:04d}.{suffix}.json' for suffix in ('prepared','dispatched','observed','verified','authority'))
    names.update(f'operation-0004.{suffix}.json' for suffix in ('prepared','dispatched','unknown'))
    if inventory[0]!=names:raise ValueError('failed-render journal has missing, extra or later operations')
    initial=evidence.pin(journal/'initial-native-context.json')
    if not _same(initial,{'database_type':'Disk','identity':{**context,'project_name':receipt['project']['name'],
            'timeline_name':receipt['working_timeline']['name']},'resolve_version':'21.1.0.14'}):
        raise ValueError('failed-render local native context differs')
    attempt=Path(first.value['attempt_path']);output=Path(first.value['output_path'])
    evidence.directory(attempt);evidence.directory(output.parent)
    attempt_inventory=_inventory(attempt);output_inventory=_inventory(output.parent)
    if attempt_inventory[0]!={'binding.json','create-dispatched.json','create-verified.json','start-dispatched.json'} or output_inventory[0]!={'Film.mp4'}:
        raise ValueError('failed-render attempt requires only its known dispatches and one partial file')
    old_binding=evidence.pin(attempt/'binding.json')
    evidence.pin(output,json_file=False,limit=2*1024*1024*1024)
    partial={'path':str(output),'sha256':evidence.anchors[str(output)],'size_bytes':output.stat().st_size}
    if not 0<partial['size_bytes']<=2*1024*1024*1024:raise ValueError('failed render output is not a bounded partial file')
    snapshots=[];records=[];previous=None;create=None;trace=None
    for i in (1,2,3,4):
        stem=f'operation-{i:04d}';p=evidence.pin(journal/(stem+'.prepared.json'));dispatched=evidence.pin(journal/(stem+'.dispatched.json'))
        wanted_key=(('project_manager','export_recovery_project'),('timeline','export'),
                    ('render','delivery_create_job'),('render','delivery_start_job'))[i-1]
        if (set(p)!=set(binding)|{'operation_id','tool','action','params','expected_context','template_sha256','preflight','source_clock_gate'}
                or any(p.get(k)!=v for k,v in binding.items()) or p['operation_id']!=stem
                or (p['tool'],p['action'])!=wanted_key or p['expected_context']!=context
                or p['source_clock_gate']!=evidence.pin(plan_path).get('source_clock_validation')
                or type(p['preflight']) is not dict or p['preflight'].get('context')!=context
                or p['preflight'].get('rendering') is not False
                or not _postflight_matches(p['preflight'],first_prefix['preflight'])
                or previous is not None and not _same(p['preflight'],previous)
                or set(dispatched)!=set(p)|{'dispatched_at'} or any(dispatched.get(k)!=v for k,v in p.items())
                or type(dispatched['dispatched_at']) not in (int,float) or not 0<dispatched['dispatched_at']<10**12):
            raise ValueError('failed-render native operation binding or sequence differs')
        if i==4:
            spec,_,template=compile_production_action(p['tool'],p['action'],p['params'],context,preflight=p['preflight'])
            if hashlib.sha256(spec.body.encode()).hexdigest()!=AUDITED_START_BODY:
                raise ValueError('failed-render historical start body changed')
            trace={'template_sha256':template,'error_sha256':AUDITED_ERROR}
        else:_,_,template=compile_production_action(p['tool'],p['action'],p['params'],context,preflight=p['preflight'])
        if p['template_sha256']!=template:raise ValueError('failed-render operation template is unaudited')
        if i<4:
            o=evidence.pin(journal/(stem+'.observed.json'));v=evidence.pin(journal/(stem+'.verified.json'))
            a=evidence.pin(journal/(stem+'.authority.json'))
            wanted={**wanted_active,'operation_id':stem}
            if (set(o)!={'value','snapshot'} or any(v.get(k)!=value for k,value in p.items())
                    or v.get('status')!='verified' or not _same(v.get('value'),o.get('value'))
                    or not _same(v.get('readback'),o.get('snapshot')) or not _same(o['snapshot'],p['preflight'])
                    or type(v.get('verified_at')) not in (int,float)
                    or not dispatched['dispatched_at']<=v['verified_at']<10**12
                    or not _same(a,wanted)):
                raise ValueError('failed-render historical native ACK or authority differs')
            previous=o['snapshot'];artifact=v.get('artifact')
            if i==1:
                if (p['params']!={'name':receipt['project']['name'],'path':str(journal/'CurrentGradeReadback.drp'),
                        'expected_project_id':context['project_id']}
                        or not _same(o['value'],{'success':True,'project_id':context['project_id'],'with_stills_and_luts':True})
                        or type(artifact) is not dict or artifact.get('path')!=p['params']['path']):
                    raise ValueError('failed-render grade export target or ACK differs')
                evidence.pin(journal/'CurrentGradeReadback.drp',json_file=False,limit=128*1024*1024)
                evidence.pin(journal/'checkpoint-proof.json')
                if (artifact.get('sha256')!=evidence.anchors[str(journal/'CurrentGradeReadback.drp')]
                        or artifact.get('grade_proof_sha256')!=evidence.anchors[str(journal/'checkpoint-proof.json')]):
                    raise ValueError('failed-render grade export bytes changed')
            elif i==2:
                target=Path(p['params'].get('path',''));xml=target/'Info.fcpxml'
                if (set(p['params'])!={'path','format'} or p['params']['format']!='fcpxml'
                        or target.parent!=job/'live-source-clock-evidence'
                        or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',target.name)
                        or not _same(o['value'],{'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'})
                        or type(artifact) is not dict or artifact.get('path')!=str(xml)):
                    raise ValueError('failed-render clock export target or ACK differs')
                evidence.pin(xml,json_file=False,limit=128*1024*1024);clock=evidence.pin(clocks[0])
                if (artifact.get('sha256')!=evidence.anchors[str(xml)] or clock.get('clock',{}).get('xml_path')!=str(xml)
                        or clock['clock'].get('xml_sha256')!=artifact['sha256'] or clock.get('job_id')!=job.name
                        or clock.get('plan_sha256')!=digest or clock.get('timeline_id')!=context['timeline_id']
                        or clock.get('format')!='montage-recovered-source-clock-1' or clock.get('picture_approved') is not False
                        or clock.get('grade_checkpoint_sha256')!=evidence.anchors[str(journal/'CurrentGradeReadback.drp')]
                        or type(clock.get('ranges')) is not list or len(clock['ranges'])!=len(receipt['shots'])
                        or [r.get('timeline_item_id') for r in clock['ranges']]!=[r['id'] for r in receipt['timeline_items']]):
                    raise ValueError('failed-render source-clock receipt differs')
            else:
                if artifact is not None:raise ValueError('failed-render create has an unrelated artifact')
                if (not _same(evidence.pin(attempt/'create-dispatched.json'),{'intent':p['params'],'automatic_retry_allowed':False})
                        or not _same(evidence.pin(attempt/'create-verified.json'),{'value':o['value']})
                        or p['params']!={'output_directory':str(output.parent),'fps':receipt['timeline_fps'],'with_audio':True,'retained_jobs':first.value['retained_jobs']}):
                    raise ValueError('failed-render create dispatch or durable ACK differs')
                structure=p['preflight']['structure'];identity=first.value['selection_binding']['output_directory_identity']
                wanted_binding={'format':'montage-official-delivery-attempt-1','plan_sha256':digest,'job_path':str(job),
                    'output_path':str(output),'directory_identity':identity,'timeline_id':context['timeline_id'],
                    'timeline_name':receipt['working_timeline']['name'],'start_frame':structure['start_frame'],
                    'end_frame':structure['end_frame'],'fps':receipt['timeline_fps'],'with_audio':True,
                    'attempt_selection':first.value['selection_binding']}
                if not _same(old_binding,wanted_binding):raise ValueError('failed-render create is not the sealed first attempt')
                # Detached pure value validation never restores write authority.
                state=object.__new__(DeliveryJobState)
                for key,value in {'job':job,'output':output,'timeline_name':wanted_binding['timeline_name'],
                        'start_frame':wanted_binding['start_frame'],'end_frame':wanted_binding['end_frame'],
                        'fps':wanted_binding['fps'],'with_audio':True,'phase':'create','pending':'create','retained_jobs':first.value['retained_jobs']}.items():setattr(state,key,value)
                try:state.accept_created(o['value']);create=copy.deepcopy(o['value'])
                finally:state.phase='unknown';state.pending=None
                if not _same(create['before_job_ids'],[r['row']['JobId'] for r in first.value['retained_jobs']]):raise ValueError('failed-render historical create began with unrelated queued work')
        else:
            if create is None:raise ValueError('failed-render history has no bound created job')
            expected_params={'job_id':create['job_id'],'bound_job':create['job'],
                'directory_identity':first.value['selection_binding']['output_directory_identity'],'retained_jobs':first.value['retained_jobs']}
            if (not _same(p['params'],expected_params) or not _same(evidence.pin(attempt/'start-dispatched.json'),
                    {'intent':expected_params,'automatic_retry_allowed':False})):
                raise ValueError('failed-render unknown start differs from its known created job')
            unknown=evidence.pin(journal/(stem+'.unknown.json'))
            if not _same(unknown,{'status':'unknown','automatic_retry_allowed':False,
                    'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error',
                        'exception_type':'ValueError','error_sha256':trace['error_sha256'],'reported_fixed_assertion':None}}}):
                raise ValueError('failed-render unknown differs from the audited candidate84 failure')
        records.append(p);snapshots.append(p['preflight'])
    close=evidence.pin(journal/'unknown-client-close.json');_checked_close(close.get('client'))
    expected_close={'format':'montage-official-unknown-client-close-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'client':close['client']}
    if not _same(close,expected_close):raise ValueError('failed-render original client closure differs')
    track=evidence.pin(journal/'delivery-track-readback.json')
    if (track.get('job_id')!=job.name or track.get('plan_sha256')!=digest or track.get('context')!=context
            or track.get('snapshot_sha256')!=_digest(snapshots[0])):
        raise ValueError('failed-render retained track proof differs from the historical snapshot')
    watched={**first.sink[0][1],str(journal):inventory,str(attempt):attempt_inventory,str(output.parent):output_inventory}
    first.check();evidence.check()
    if any(_inventory(Path(name))!=inv for name,inv in watched.items()):raise ValueError('failed-render original inventory changed')
    evidence.check_identities()
    if any(_journal_stamp(Path(name))!=inv[1] for name,inv in watched.items()):
        raise ValueError('failed-render original directory changed after final inventory')
    return {'format':'montage-delivery-failed-render-prefix-1','job_id':job.name,'plan_sha256':digest,'context':context,
        'original_journal':str(journal),'original_attempt':str(attempt),'original_output':str(output),
        'original_session':session,'authority_paths':{'active':str(active_path),'session':str(session_path)},
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'first_selection':copy.deepcopy(first.value['selection_binding']),'created_job':create['job'],
        'preflight':snapshots[-1],'trace':trace,'partial_output':partial,'prior_retained_jobs':copy.deepcopy(first.value['retained_jobs']),'anchors':dict(evidence.anchors),
        'inventories':{name:{'names':sorted(inv[0]),'stamp':list(inv[1])} for name,inv in watched.items()},
        'old_start_not_reached':False,'terminal_failure_verified':False,'original_outcome':'unknown','original_retry_allowed':False,
        'current_grade_verified':False,'new_render_authorized':False,'final_film':False}


