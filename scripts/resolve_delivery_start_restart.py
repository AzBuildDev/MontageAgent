"""Closed evidence for candidate83's sandbox import failure before StartRendering.

This module never retries a start or removes a queue job. A later publication
may select one different attempt only after an independently verified closure.
"""
from __future__ import annotations

import ast
import copy
import hashlib
from pathlib import Path
import re

from scripts.resolve_delivery_restart import (_same, _digest, _checked_close,
    AUDITED_BINARY, validate_delivery_restart_publication, _postflight_matches)
from scripts.resolve_production_actions import compile_production_action

AUDITED_CODE = '5bf6ca482b871fdc49bd93debc01e63ac76fe4cf5497de16f347eda6afeb77e6'
OLD_BODY_SHA = '9ee604f2bb7e9fc8f18c842571f6fe3be77929c01e937236910361bc31975912'
OLD_START_BODY = '\nif rendering():\n    raise ValueError("cannot start a delivery job while another render is active")\njobs = p.GetRenderJobList()\nif not isinstance(jobs, list) or len(jobs) > 1000 or sum(1 for row in jobs if isinstance(row, dict) and row.get("JobId") == data["job_id"]) != 1:\n    raise ValueError("bound delivery job is missing or ambiguous")\nrow = next(row for row in jobs if isinstance(row, dict) and row.get("JobId") == data["job_id"])\nif any(type(row.get(key)) is not type(value) or row.get(key) != value for key, value in data["bound_job"].items()):\n    raise ValueError("bound delivery job changed since creation")\nimport os\nfrom pathlib import Path\ndirectory = Path(data["bound_job"]["TargetDir"])\ntry:\n    st = directory.stat()\n    valid_path = (directory.resolve(strict=True) == directory and\n        {"device": st.st_dev, "inode": st.st_ino} == data["directory_identity"] and\n        not os.path.lexists(directory / "Film.mp4"))\nexcept OSError:\n    valid_path = False\nif not valid_path:\n    raise ValueError("delivery output directory changed or output already exists")\nif not p.StartRendering(data["job_id"]):\n    raise ValueError("bound delivery job start was rejected")\nvalue = {"success": True, "job_id": data["job_id"]}\n'


def historical_start_proof(params, context, preflight):
    """Reconstruct only digests and line positions, never expose a runnable write."""
    if hashlib.sha256(OLD_START_BODY.encode()).hexdigest() != OLD_BODY_SHA:
        raise ValueError('audited candidate83 start body changed')
    spec, script, _ = compile_production_action('render', 'delivery_start_job', params, context, preflight=preflight)
    needle='\n'+spec.body+'\nresult = {"value": value, "context": context()}\n'
    if script.count(needle)!=1:
        raise ValueError('historical start wrapper is ambiguous')
    script=script.replace(needle,'\n'+OLD_START_BODY+'\nresult = {"value": value, "context": context()}\n',1)
    lines=script.splitlines();imports=[i for i,line in enumerate(lines,1) if line=='import os']
    starts=[i for i,line in enumerate(lines,1) if 'p.StartRendering(' in line]
    if len(imports)!=1 or len(starts)!=1 or starts[0]<=imports[0]:
        raise ValueError('audited import failure is not before its sole start')
    trace=('Traceback (most recent call last):\n  File "<script>", line '+str(imports[0])+', in <module>\n'
        +'    import os\n  File "<string>", line 49, in _sandbox_hook\n'
        +"    raise PermissionError(f'import not allowed: {args[0]}')\nPermissionError: import not allowed: os\n")
    # The retained getter diagnostic is the exact script prefix, with the only
    # start call removed. Its clean error must match the historical error hash.
    suffix='if not p.StartRendering(data["job_id"]):'
    if script.count(suffix)!=1:raise ValueError('historical start call is ambiguous')
    probe=script[:script.index(suffix)]+'value = {"diagnostic_no_start": True}\nresult = {"value": value, "context": context()}\n'
    if any(isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute)
           and n.func.attr.startswith(('Set','Add','Delete','Append','Import','Export','Start','Stop','Save','Open'))
           for n in ast.walk(ast.parse(probe))):
        raise ValueError('historical getter diagnostic contains a native mutation')
    return {'template_sha256':hashlib.sha256(script.encode()).hexdigest(),
        'error_sha256':hashlib.sha256(trace.encode()).hexdigest(),
        'diagnostic_sha256':hashlib.sha256(probe.encode()).hexdigest(),
        'import_line':imports[0],'start_line':starts[0],'sandbox_hook_line':49}


class _FirstProof:
    """An internal fully reconstructed first selection, never a supplied dict."""
    def __init__(self, workspace, plan_path, digest):
        from scripts.resolve_music_reconciliation import Evidence
        self.workspace=Path(workspace);self.plan_path=Path(plan_path);self.digest=digest
        self.sink=[]
        self.value=validate_delivery_restart_publication(self.workspace,self.plan_path,digest,_scope_sink=self.sink)
        if self.value['mode']!='restart' or len(self.sink)!=1:
            raise ValueError('no-start recovery requires exactly the sealed first recovery')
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


def verify_failed_delivery_start(workspace,plan_path,digest,*,authority_directory=None,_first=None):
    """Pure historical proof. Ready/0% alone never establishes no-start."""
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    from scripts.resolve_delivery_backend import DeliveryJobState
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or job.parent!=workspace/'work'):
        raise ValueError('no-start recovery requires its exact canonical task')
    first=_FirstProof(workspace,plan_path,digest) if _first is None else _first
    if (type(first) is not _FirstProof or first.workspace!=workspace or first.plan_path!=plan_path or first.digest!=digest):
        raise ValueError('no-start recovery cannot accept a foreign first proof')
    first.check();evidence=first.evidence;evidence.directory(job)
    if authority_directory is None:
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
    else:
        archive=Path(authority_directory)
        if (archive.name!='authority' or archive.parent.parent!=job
                or not re.fullmatch(r'native-official-delivery-start-preflight-recovery-[0-9a-f]{32}',archive.parent.name)):
            raise ValueError('no-start authority archive is outside its task')
        evidence.directory(archive.parent);evidence.directory(archive)
        active_path=archive/'original-active-authority.json';session_path=archive/'original-session-authority.json'
    active=evidence.pin(active_path);session=evidence.pin(session_path)
    journal=Path(active.get('journal_directory',''))
    if journal.parent!=job or not re.fullmatch(r'native-official-recovered-delivery-[0-9a-f]{32}',journal.name):
        raise ValueError('no-start journal is outside its task')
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
        raise ValueError('no-start journal task or code set is unaudited')
    wanted_active={'format':'montage-active-native-write-1','backend':binding['backend'],'job_id':job.name,
        'plan_sha256':digest,'operation_id':'operation-0004','journal_directory':str(journal),'expected_context':context}
    wanted_session={'format':'montage-official-native-session-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'owner_pid':session.get('owner_pid')}
    if (not _same(active,wanted_active) or not _same(session,wanted_session)
            or type(session.get('owner_pid')) is not int or session['owner_pid']<=0):
        raise ValueError('no-start original authority pair differs')
    clocks=list(journal.glob('source-clock-proof-*.json'))
    if len(clocks)!=1:raise ValueError('no-start history requires one source-clock proof')
    names={'binding.json','initial-native-context.json','CurrentGradeReadback.drp','checkpoint-proof.json',
        'delivery-track-readback.json','unknown-client-close.json',clocks[0].name}
    for i in (1,2,3):names.update(f'operation-{i:04d}.{suffix}.json' for suffix in ('prepared','dispatched','observed','verified','authority'))
    names.update(f'operation-0004.{suffix}.json' for suffix in ('prepared','dispatched','unknown'))
    if inventory[0]!=names:raise ValueError('no-start journal has missing, extra or later operations')
    initial=evidence.pin(journal/'initial-native-context.json')
    if not _same(initial,{'database_type':'Disk','identity':{**context,'project_name':receipt['project']['name'],
            'timeline_name':receipt['working_timeline']['name']},'resolve_version':'21.1.0.14'}):
        raise ValueError('no-start local native context differs')
    attempt=Path(first.value['attempt_path']);output=Path(first.value['output_path'])
    evidence.directory(attempt);evidence.directory(output.parent)
    attempt_inventory=_inventory(attempt);output_inventory=_inventory(output.parent)
    if attempt_inventory[0]!={'binding.json','create-dispatched.json','create-verified.json','start-dispatched.json'} or output_inventory[0]:
        raise ValueError('no-start attempt has an ACK, output, status or extra work')
    old_binding=evidence.pin(attempt/'binding.json')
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
            raise ValueError('no-start native operation binding or sequence differs')
        if i==4:
            trace=historical_start_proof(p['params'],context,p['preflight']);template=trace['template_sha256']
        else:_,_,template=compile_production_action(p['tool'],p['action'],p['params'],context,preflight=p['preflight'])
        if p['template_sha256']!=template:raise ValueError('no-start operation template is unaudited')
        if i<4:
            o=evidence.pin(journal/(stem+'.observed.json'));v=evidence.pin(journal/(stem+'.verified.json'))
            a=evidence.pin(journal/(stem+'.authority.json'))
            wanted={**wanted_active,'operation_id':stem}
            if (set(o)!={'value','snapshot'} or any(v.get(k)!=value for k,value in p.items())
                    or v.get('status')!='verified' or not _same(v.get('value'),o.get('value'))
                    or not _same(v.get('readback'),o.get('snapshot')) or not _same(o['snapshot'],p['preflight'])
                    or type(v.get('verified_at')) not in (int,float) or not 0<v['verified_at']<10**12
                    or not _same(a,wanted)):
                raise ValueError('no-start historical native ACK or authority differs')
            previous=o['snapshot'];artifact=v.get('artifact')
            if i==1:
                if (p['params']!={'name':receipt['project']['name'],'path':str(journal/'CurrentGradeReadback.drp'),
                        'expected_project_id':context['project_id']}
                        or not _same(o['value'],{'success':True,'project_id':context['project_id'],'with_stills_and_luts':True})
                        or type(artifact) is not dict or artifact.get('path')!=p['params']['path']):
                    raise ValueError('no-start grade export target or ACK differs')
                evidence.pin(journal/'CurrentGradeReadback.drp',json_file=False,limit=128*1024*1024)
                evidence.pin(journal/'checkpoint-proof.json')
                if (artifact.get('sha256')!=evidence.anchors[str(journal/'CurrentGradeReadback.drp')]
                        or artifact.get('grade_proof_sha256')!=evidence.anchors[str(journal/'checkpoint-proof.json')]):
                    raise ValueError('no-start grade export bytes changed')
            elif i==2:
                target=Path(p['params'].get('path',''));xml=target/'Info.fcpxml'
                if (set(p['params'])!={'path','format'} or p['params']['format']!='fcpxml'
                        or target.parent!=job/'live-source-clock-evidence'
                        or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',target.name)
                        or not _same(o['value'],{'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'})
                        or type(artifact) is not dict or artifact.get('path')!=str(xml)):
                    raise ValueError('no-start clock export target or ACK differs')
                evidence.pin(xml,json_file=False,limit=128*1024*1024);clock=evidence.pin(clocks[0])
                if (artifact.get('sha256')!=evidence.anchors[str(xml)] or clock.get('clock',{}).get('xml_path')!=str(xml)
                        or clock['clock'].get('xml_sha256')!=artifact['sha256'] or clock.get('job_id')!=job.name
                        or clock.get('plan_sha256')!=digest or clock.get('timeline_id')!=context['timeline_id']
                        or clock.get('format')!='montage-recovered-source-clock-1' or clock.get('picture_approved') is not False
                        or clock.get('grade_checkpoint_sha256')!=evidence.anchors[str(journal/'CurrentGradeReadback.drp')]
                        or type(clock.get('ranges')) is not list or len(clock['ranges'])!=len(receipt['shots'])
                        or [r.get('timeline_item_id') for r in clock['ranges']]!=[r['id'] for r in receipt['timeline_items']]):
                    raise ValueError('no-start source-clock receipt differs')
            else:
                if artifact is not None:raise ValueError('no-start create has an unrelated artifact')
                if (not _same(evidence.pin(attempt/'create-dispatched.json'),{'intent':p['params'],'automatic_retry_allowed':False})
                        or not _same(evidence.pin(attempt/'create-verified.json'),{'value':o['value']})
                        or p['params']!={'output_directory':str(output.parent),'fps':receipt['timeline_fps'],'with_audio':True}):
                    raise ValueError('no-start create dispatch or durable ACK differs')
                structure=p['preflight']['structure'];identity=first.value['selection_binding']['output_directory_identity']
                wanted_binding={'format':'montage-official-delivery-attempt-1','plan_sha256':digest,'job_path':str(job),
                    'output_path':str(output),'directory_identity':identity,'timeline_id':context['timeline_id'],
                    'timeline_name':receipt['working_timeline']['name'],'start_frame':structure['start_frame'],
                    'end_frame':structure['end_frame'],'fps':receipt['timeline_fps'],'with_audio':True,
                    'attempt_selection':first.value['selection_binding']}
                if not _same(old_binding,wanted_binding):raise ValueError('no-start create is not the sealed first attempt')
                # Detached pure value validation never restores write authority.
                state=object.__new__(DeliveryJobState)
                for key,value in {'job':job,'output':output,'timeline_name':wanted_binding['timeline_name'],
                        'start_frame':wanted_binding['start_frame'],'end_frame':wanted_binding['end_frame'],
                        'fps':wanted_binding['fps'],'with_audio':True,'phase':'create','pending':'create'}.items():setattr(state,key,value)
                try:state.accept_created(o['value']);create=copy.deepcopy(o['value'])
                finally:state.phase='unknown';state.pending=None
                if not _same(create['before_job_ids'],[]):raise ValueError('no-start historical create began with unrelated queued work')
        else:
            if create is None:raise ValueError('no-start history has no bound created job')
            expected_params={'job_id':create['job_id'],'bound_job':create['job'],
                'directory_identity':first.value['selection_binding']['output_directory_identity']}
            if (not _same(p['params'],expected_params) or not _same(evidence.pin(attempt/'start-dispatched.json'),
                    {'intent':expected_params,'automatic_retry_allowed':False})):
                raise ValueError('no-start unknown start differs from its known created job')
            unknown=evidence.pin(journal/(stem+'.unknown.json'))
            if not _same(unknown,{'status':'unknown','automatic_retry_allowed':False,
                    'failure':{'kind':'official_protocol_error','diagnostic':{'reason':'official_script_error',
                        'exception_type':'PermissionError','error_sha256':trace['error_sha256'],'reported_fixed_assertion':None}}}):
                raise ValueError('no-start unknown is not the exact synchronous blocked import')
        records.append(p);snapshots.append(p['preflight'])
    close=evidence.pin(journal/'unknown-client-close.json');_checked_close(close.get('client'))
    expected_close={'format':'montage-official-unknown-client-close-1','job_id':job.name,'plan_sha256':digest,
        'journal_directory':str(journal),'operation_outcome':'unknown','automatic_retry_allowed':False,
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'client':close['client']}
    if not _same(close,expected_close):raise ValueError('no-start original client closure differs')
    track=evidence.pin(journal/'delivery-track-readback.json')
    if (track.get('job_id')!=job.name or track.get('plan_sha256')!=digest or track.get('context')!=context
            or track.get('snapshot_sha256')!=_digest(snapshots[0])):
        raise ValueError('no-start retained track proof differs from the historical snapshot')
    diagnostic,diagnostic_inventory=_verify_import_diagnostic(job,journal,trace,context,create['job'],{
        '.resolve-active-native-write.json':evidence.anchors[str(active_path)],
        '.resolve-official-native-session.json':evidence.anchors[str(session_path)]},evidence)
    watched={**first.sink[0][1],str(journal):inventory,str(attempt):attempt_inventory,str(output.parent):output_inventory,
        str(diagnostic):diagnostic_inventory}
    first.check();evidence.check()
    if any(_inventory(Path(name))!=inv for name,inv in watched.items()):raise ValueError('no-start original inventory changed')
    evidence.check_identities()
    if any(_journal_stamp(Path(name))!=inv[1] for name,inv in watched.items()):
        raise ValueError('no-start original directory changed after final inventory')
    return {'format':'montage-delivery-no-start-prefix-1','job_id':job.name,'plan_sha256':digest,'context':context,
        'original_journal':str(journal),'original_attempt':str(attempt),'original_output':str(output),
        'original_session':session,'authority_paths':{'active':str(active_path),'session':str(session_path)},
        'active_authority_sha256':evidence.anchors[str(active_path)],'session_authority_sha256':evidence.anchors[str(session_path)],
        'first_selection':copy.deepcopy(first.value['selection_binding']),'created_job':create['job'],
        'preflight':snapshots[-1],'trace':trace,'diagnostic':str(diagnostic),'anchors':dict(evidence.anchors),
        'inventories':{name:{'names':sorted(inv[0]),'stamp':list(inv[1])} for name,inv in watched.items()},
        'old_start_not_reached':True,'original_outcome':'unknown','original_retry_allowed':False,
        'current_grade_verified':False,'new_render_authorized':False,'final_film':False}


def _verify_import_diagnostic(job,journal,trace,context,job_row,authority_sha,evidence):
    """Bind the actual getter-only reproduction, never a success flag alone."""
    from scripts.resolve_music_reconciliation import _inventory
    claim=evidence.pin(job/'delivery-start-import-diagnostic-claim.json')
    directory=Path(claim.get('directory',''))
    if (directory.parent!=job or not re.fullmatch(r'native-official-delivery-start-import-diagnostic-[0-9]{19}',directory.name)
            or not _same(claim,{'format':'montage-delivery-start-getter-diagnostic-1','directory':str(directory),
                'original_journal':str(journal),'script_sha256':trace['diagnostic_sha256'],'new_job_creates':0,'new_starts':0})):
        raise ValueError('no-start getter diagnostic claim differs')
    evidence.directory(directory);inventory=_inventory(directory)
    if inventory[0]!={'binding.json','status-before.json','status-after.json','import-result.json','client-close.json','business-result.json'}:
        raise ValueError('no-start getter diagnostic has incomplete or extra records')
    binding=evidence.pin(directory/'binding.json')
    if not _same(binding,{'format':'montage-delivery-start-getter-diagnostic-1','client_code_sha256':AUDITED_CODE,
            'original_journal':str(journal),'original_template_sha256':trace['template_sha256'],
            'script_sha256':trace['diagnostic_sha256'],'authority_sha256':authority_sha,'new_job_creates':0,'new_starts':0}):
        raise ValueError('no-start getter diagnostic runtime or original authority differs')
    result={'error_sha256':trace['error_sha256'],'original_error_digest_matches':True,'known_os_import_denied':True,
        'safe_frames':[['<script>',str(trace['import_line']),'<module>'],['<string>','49','_sandbox_hook']],
        'no_start_call_in_probe':True,'old_start_not_reached':True,'new_job_creates':0,'new_starts':0}
    if not _same(evidence.pin(directory/'import-result.json'),result):
        raise ValueError('no-start getter diagnostic is not the exact blocked import')
    params={'job_id':job_row['JobId'],'bound_job':job_row}
    spec,_,template=compile_production_action('render','delivery_job_status',params,context)
    if spec.writes:raise ValueError('no-start diagnostic status getter unexpectedly writes')
    status={'value':{'job_id':job_row['JobId'],'status':{'JobStatus':'Ready','CompletionPercentage':0},'rendering':False},'context':context}
    for name in ('status-before.json','status-after.json'):
        if not _same(evidence.pin(directory/name),{'template_sha256':template,'response':status}):
            raise ValueError('no-start diagnostic did not retain the same Ready/0 job')
    _checked_close(evidence.pin(directory/'client-close.json'))
    if not _same(evidence.pin(directory/'business-result.json'),{'status':'getter_only_start_diagnostic_completed',
            'result':result,'status_unchanged':True,'new_job_creates':0,'new_starts':0,'final_film':False}):
        raise ValueError('no-start diagnostic has no complete closed outcome')
    return directory,inventory


PUBLICATION='delivery-no-start-recovery.json'
INTENT='delivery-no-start-restart-intent.json'
RESTART_DIRECTORY=r'native-official-delivery-start-preflight-recovery-[0-9a-f]{32}'
# Candidate84's closed getter-only publication was independently reconstructed.
# This admits its immutable proof after an update, never its failed render.
AUDITED_RESTART_CODESETS=frozenset({'eb72d00e04b568196232cec2de0dfbc2479626b0985455a129e6ea22b366c5cc'})
from scripts.resolve_delivery_restart import (_ensure,_pair_state,_marker_matches,_rename_exclusive,
    _blocker_value,_retire_blocker,_normalized_prefix)

def _intent(workspace,plan_path,digest,evidence):
    import os,re
    from scripts.resolve_internal_transport import client_code_sha256
    job=plan_path.parent;value=evidence.pin(job/INTENT);directory=Path(value.get('journal_directory',''))
    if (set(value)!={'format','job_id','plan_path','plan_sha256','journal_directory','new_attempt_directory',
            'new_output_directory','prefix_sha256','authority_sha256','authority_stamps','client_code_sha256',
            'official_binary_sha256','original_outcome','original_retry_allowed','new_job_creates','new_starts'}
            or value['format']!='montage-delivery-no-start-recovery-intent-1'
            or value['job_id']!=job.name or value['plan_path']!=str(plan_path) or value['plan_sha256']!=digest
            or directory.parent!=job or not re.fullmatch(RESTART_DIRECTORY,directory.name)
            or value['client_code_sha256'] not in AUDITED_RESTART_CODESETS|{client_code_sha256()}
            or value['official_binary_sha256']!=AUDITED_BINARY or value['original_outcome']!='unknown'
            or value['original_retry_allowed'] is not False or type(value['new_job_creates']) is not int
            or value['new_job_creates']!=0 or type(value['new_starts']) is not int or value['new_starts']!=0
            or set(value['authority_sha256'])!={'active','session'} or set(value['authority_stamps'])!={'active','session'}):
        raise ValueError('delivery restart transaction task, runtime or identity differs')
    for key in ('active','session'):
        if (not re.fullmatch('[0-9a-f]{64}',str(value['authority_sha256'][key]))
                or type(value['authority_stamps'][key]) is not list or len(value['authority_stamps'][key])!=8
                or any(type(n) is not int for n in value['authority_stamps'][key])):
            raise ValueError('delivery restart original authority stamp differs')
    attempt=Path(value['new_attempt_directory']);output=Path(value['new_output_directory'])
    if (attempt.parent!=job or not re.fullmatch(r'native-official-delivery-start-restart-[0-9a-f]{32}',attempt.name)
            or output.parent!=job or not re.fullmatch(r'final-[0-9a-f]{32}',output.name)
            or attempt.resolve()!=attempt or output.resolve()!=output):
        raise ValueError('delivery restart selected paths escape the exact task')
    evidence.directory(directory)
    roots=list(job.glob('native-official-delivery-start-preflight-recovery-*'))
    if len(roots)!=1 or roots[0]!=directory:
        raise ValueError('no-start recovery has an unbound or duplicate transaction directory')
    return value,directory,attempt,output


def _unclaimed_directory(job):
    """Only an empty pre-intent directory can be reused after a local crash."""
    import os
    from scripts.resolve_music_reconciliation import Evidence,_inventory
    if os.path.lexists(job/PUBLICATION) or any(job.glob('native-official-delivery-start-restart-*')):
        raise ValueError('no-start recovery has unclaimed publication or attempt data')
    roots=list(job.glob('native-official-delivery-start-preflight-recovery-*'))
    if len(roots)>1:raise ValueError('no-start recovery has duplicate unclaimed directories')
    if not roots:return None
    path=roots[0]
    if not re.fullmatch(RESTART_DIRECTORY,path.name):raise ValueError('unclaimed recovery directory name differs')
    Evidence().directory(path)
    if _inventory(path)[0]:raise ValueError('unclaimed no-start recovery evidence cannot be discarded')
    return path


def has_recovery_artifacts(job):
    import os
    job=Path(job)
    return (any(os.path.lexists(job/name) for name in (INTENT,PUBLICATION))
        or any(job.glob('native-official-delivery-start-preflight-recovery-*'))
        or any(job.glob('native-official-delivery-start-restart-*')))


def _read_requests(prefix):
    status={'job_id':prefix['created_job']['JobId'],'bound_job':prefix['created_job']}
    snapshot={'full':True,'inspection':True,'view':True,'source_color':True,'grades':True,'gallery':True}
    return [('connection','capability_context','connection','context',{}),
        ('before','production','production','snapshot',snapshot),
        ('queue_before','capability','capability','render_jobs',prefix['context']),
        ('status_before','production','render','delivery_job_status',status),
        ('after','production','production','snapshot',snapshot),
        ('queue_after','capability','capability','render_jobs',prefix['context']),
        ('status_after','production','render','delivery_job_status',status)]


def _check_observation(value,prefix):
    from scripts.resolve_official_actions import compile_action
    from scripts.resolve_delivery_backend import DELIVERY_JOB_FIELDS
    from scripts.resolve_production_actions import validate_retained_jobs
    if (type(value) is not dict or set(value)!={'format','job_id','plan_sha256','readbacks','client_close',
            'new_job_creates','new_starts','original_outcome','current_grade_verified','render_globals_unchanged'}
            or value['format']!='montage-delivery-no-start-readback-1' or value['job_id']!=prefix['job_id']
            or value['plan_sha256']!=prefix['plan_sha256'] or type(value['new_job_creates']) is not int
            or value['new_job_creates']!=0 or type(value['new_starts']) is not int or value['new_starts']!=0
            or value['original_outcome']!='unknown' or value['current_grade_verified'] is not False
            or value['render_globals_unchanged'] is not False or type(value['readbacks']) is not dict
            or set(value['readbacks'])!={r[0] for r in _read_requests(prefix)}):
        raise ValueError('no-start recovery native observation differs')
    snapshots=[];queues=[]
    for name,kind,tool,action,params in _read_requests(prefix):
        if kind=='production':_,_,template=compile_production_action(tool,action,params,prefix['context'])
        else:_,_,template=compile_action(tool,action,params)
        row=value['readbacks'][name]
        if type(row) is not dict or set(row)!={'template_sha256','response'} or row['template_sha256']!=template:
            raise ValueError('no-start recovery fixed getter template differs')
        response=row['response']
        if name.startswith('status'):
            wanted={'value':{'job_id':prefix['created_job']['JobId'],'status':{'JobStatus':'Ready','CompletionPercentage':0},
                'rendering':False},'context':prefix['context']}
            if not _same(response,wanted):raise ValueError('old queued job is not the same idle Ready/0 task')
        elif name.startswith('queue'):
            if (type(response) is not dict or set(response)!={'jobs'} or type(response['jobs']) is not list
                    or len(response['jobs'])!=1 or type(response['jobs'][0]) is not dict
                    or not DELIVERY_JOB_FIELDS<=set(response['jobs'][0]) or len(response['jobs'][0])>64
                    or not _same({key:response['jobs'][0][key] for key in DELIVERY_JOB_FIELDS},prefix['created_job'])):
                raise ValueError('no-start recovery queue is not exactly its one created job')
            validate_retained_jobs([{'row':response['jobs'][0],'status':{'JobStatus':'Ready','CompletionPercentage':0}}],prefix['context'])
            queues.append(response)
        elif kind=='production':
            if (type(response) is not dict or set(response)!={'value','context'}
                    or not _same(response['context'],prefix['context']) or not _postflight_matches(response['value'],prefix['preflight'])):
                raise ValueError('no-start recovery native snapshot changed unrelated task state')
            snapshots.append(response['value'])
        else:
            if (type(response) is not dict or set(response)!={'identity','database_type','resolve_version'}
                    or response['database_type']!='Disk' or response['resolve_version']!='21.1.0.14'
                    or response.get('identity',{}).get('project_id')!=prefix['context']['project_id']
                    or response['identity'].get('timeline_id')!=prefix['context']['timeline_id']):
                raise ValueError('no-start recovery local connection changed')
    if not _same(snapshots[0],snapshots[1]) or not _same(queues[0],queues[1]):
        raise ValueError('no-start recovery changed during its getter-only observation')
    _checked_close(value['client_close'])


def _publication(intent,prefix,observation,output_record):
    return {'format':'montage-delivery-no-start-recovery-publication-1','job_id':prefix['job_id'],
        'plan_sha256':prefix['plan_sha256'],'journal_directory':intent['journal_directory'],
        'intent_sha256':_digest(intent),'prefix_sha256':intent['prefix_sha256'],
        'original_journal':prefix['original_journal'],'original_attempt':prefix['original_attempt'],
        'first_selection':prefix['first_selection'],'authority_sha256':intent['authority_sha256'],
        'observation_sha256':_digest(observation),'new_attempt_directory':intent['new_attempt_directory'],
        'new_output_directory':intent['new_output_directory'],'new_output_identity':output_record['identity'],
        'retained_job':observation['readbacks']['queue_before']['response']['jobs'][0],
        'retained_status':{'JobStatus':'Ready','CompletionPercentage':0},
        'original_outcome':'unknown','original_retry_allowed':False,'old_start_not_reached':True,
        'old_job_removed':False,'new_job_creates':0,'new_starts':0,'current_grade_verified':False,
        'render_globals_unchanged':False,'new_render_authorized':False,'audio_review':'audio_not_reviewed','final_film':False}


def _seal(publication):
    return {'format':'montage-delivery-no-start-recovery-seal-1','publication_sha256':_digest(publication),
        'original_authority_retired':True,'original_outcome':'unknown','original_retry_allowed':False,
        'old_start_not_reached':True,'old_job_removed':False,'new_job_creates':0,'new_starts':0,'final_film':False}


def _copy_evidence(target,source):
    for name,sha in source.anchors.items():
        target.pin(Path(name),json_file=False,limit=128*1024*1024)
        if target.anchors[name]!=sha or target.stamps[name]!=source.stamps[name]:
            raise ValueError('no-start recovery inherited evidence changed')
    for name in source.directories:
        target.directory(Path(name),native_artifact=name in source.native_directories)
        if target.directories[name]!=source.directories[name]:raise ValueError('inherited evidence directory changed')


def validate_delivery_start_restart_publication(workspace,plan_path,digest,*,_pending=False,_retiring_blocker=False,_scope_sink=None):
    """Select the second and final restart from two distinct sealed histories."""
    import os
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path or job.parent!=workspace/'work':
        raise ValueError('no-start recovery publication requires its canonical task')
    evidence=Evidence();evidence.directory(workspace);evidence.directory(job)
    intent,directory,attempt,output=_intent(workspace,plan_path,digest,evidence)
    archive=evidence.directory(directory/'authority');retired=evidence.directory(directory/'retired-authority')
    inventory=_inventory(directory);archive_inventory=_inventory(archive);retired_inventory=_inventory(retired)
    names={'authority','retired-authority','retired-blocker.json','prefix.json','current-readback.json','new-output.json','publication-ready.json','publication-seal.json'}
    if _pending:names-={'publication-seal.json','retired-blocker.json'}
    elif _retiring_blocker:names.remove('retired-blocker.json')
    if inventory[0]!=names or archive_inventory[0]!={'original-active-authority.json','original-session-authority.json'}:
        raise ValueError('no-start recovery has incomplete or extra publication evidence')
    retired_evidence=Evidence()
    if not _pending:
        if retired_inventory[0]!={'active.json','session.json'}:raise ValueError('no-start recovery lacks both retired original authorities')
        for key in ('active','session'):
            retired_evidence.pin(retired/(key+'.json'))
            if not _marker_matches(retired/(key+'.json'),intent,key,moved=True):raise ValueError('no-start retired authority differs')
        blocker=evidence.pin(workspace/'work'/DELIVERY_RETIREMENT_BLOCKER if _retiring_blocker else directory/'retired-blocker.json')
        if not _same(blocker,_blocker_value(intent)):raise ValueError('no-start retirement blocker differs')
    elif not retired_inventory[0].issubset({'active.json','session.json'}):
        raise ValueError('no-start retirement staging has extra files')
    first=_FirstProof(workspace,plan_path,digest)
    prefix=verify_failed_delivery_start(workspace,plan_path,digest,authority_directory=archive,_first=first)
    normalized=_normalized_prefix(workspace,prefix)
    if not _same(evidence.pin(directory/'prefix.json'),normalized) or _digest(normalized)!=intent['prefix_sha256']:
        raise ValueError('no-start recovery original prefix changed')
    if any(prefix[key+'_authority_sha256']!=intent['authority_sha256'][key] for key in ('active','session')):
        raise ValueError('no-start recovery archived authority changed')
    _copy_evidence(evidence,first.evidence)
    base_evidence,base_watched,base_retired=first.sink[0]
    _copy_evidence(evidence,base_evidence);_copy_evidence(retired_evidence,base_retired)
    evidence.directory(output)
    identity={'device':output.stat().st_dev,'inode':output.stat().st_ino};old_identity=prefix['first_selection']['output_directory_identity']
    if (str(output)==str(Path(prefix['original_output']).parent) or identity==old_identity
            or attempt==Path(prefix['original_attempt'])):
        raise ValueError('no-start recovery must select different output and attempt identities')
    record=evidence.pin(directory/'new-output.json')
    if not _same(record,{'format':'montage-delivery-start-restart-output-1','path':str(output),'identity':identity}):
        raise ValueError('no-start recovery reserved output was replaced')
    observation=evidence.pin(directory/'current-readback.json');_check_observation(observation,prefix)
    publication=_publication(intent,prefix,observation,record)
    for path in (directory/'publication-ready.json',job/PUBLICATION):
        if not _same(evidence.pin(path),publication):raise ValueError('no-start recovery publication pointer differs')
    if not _pending and not _same(evidence.pin(directory/'publication-seal.json'),_seal(publication)):
        raise ValueError('no-start recovery authority retirement seal differs')
    if os.path.lexists(attempt):
        if _pending:raise ValueError('second restart attempt appeared before recovery was sealed')
        evidence.directory(attempt)
    orphans=list(job.glob('native-official-delivery-start-restart-*'))
    if len(orphans)>1 or any(p!=attempt for p in orphans):raise ValueError('no-start recovery has a duplicate or foreign second attempt')
    first.check();evidence.check();retired_evidence.check()
    watched={**base_watched,str(directory):inventory,str(archive):archive_inventory,str(retired):retired_inventory}
    watched.update({name:(set(inv['names']),tuple(inv['stamp'])) for name,inv in prefix['inventories'].items()})
    if any(_inventory(Path(name))!=inv for name,inv in watched.items()):raise ValueError('no-start recovery bound inventory changed')
    evidence.check_identities();retired_evidence.check_identities()
    if any(_journal_stamp(Path(name))!=inv[1] for name,inv in watched.items()):
        raise ValueError('no-start recovery directory changed after final inventory')
    if _scope_sink is not None:
        if _pending or _retiring_blocker or type(_scope_sink) is not list or _scope_sink:
            raise ValueError('no-start selection scope requires one complete fresh proof')
        _scope_sink.append((evidence,watched,retired_evidence))
    retained=[{'row':copy.deepcopy(publication['retained_job']),'status':copy.deepcopy(publication['retained_status'])}]
    retained_output={'path':prefix['original_output'],'directory_identity':old_identity}
    selection={'format':'montage-delivery-start-attempt-selection-1','publication_path':str(job/PUBLICATION),
        'publication_sha256':evidence.anchors[str(job/PUBLICATION)],'first_selection':prefix['first_selection'],
        'attempt_path':str(attempt),'output_path':str(output/'Film.mp4'),'output_directory_identity':identity,
        'retained_jobs_sha256':_digest(retained),'retained_output':retained_output}
    return {'status':'old_delivery_no_start_recovery_verified','mode':'restart_after_no_start','attempt_path':str(attempt),
        'output_path':str(output/'Film.mp4'),'selection_binding':selection,'anchors':dict(evidence.anchors),
        'retained_jobs':retained,'retained_output':retained_output,'retained_attempt_path':prefix['original_attempt'],
        'original_outcome':'unknown','original_retry_allowed':False,'new_render_authorized':False,'final_film':False}


async def recover_delivery_start(workspace,plan_path,digest):
    """Seal the precise stopped-before-start incident; retain its queued job."""
    import fcntl,os,re,stat,uuid
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_music_reconciliation import Evidence,_inventory,_journal_stamp
    from scripts.resolve_pending_quarantine import _file_stamp,_preserve_bytes,_sync
    from scripts.resolve_production_backend import _event,_sha
    from scripts.resolve_official_actions import compile_action
    from scripts.resolve_official_mcp import OfficialMCP,OFFICIAL_BINARY
    workspace,plan_path=Path(workspace),Path(plan_path);job=plan_path.parent
    if workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path or job.parent!=workspace/'work':
        raise ValueError('delivery settings recovery requires its exact canonical task')
    lock=workspace/'work/.resolve-internal-host.lock';fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        original=os.fstat(fd);identity=lambda s:(s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_nlink)
        if not stat.S_ISREG(original.st_mode) or original.st_uid!=os.getuid() or original.st_nlink!=1 or original.st_mode&0o077:
            raise ValueError('unsafe delivery settings recovery host lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        def lease():
            if lock.resolve(strict=True)!=lock or identity(lock.lstat())!=identity(original) or identity(os.fstat(fd))!=identity(original):
                raise ValueError('delivery settings recovery host lease changed')
        lease()
        if not os.path.lexists(job/INTENT):
            prefix=verify_failed_delivery_start(workspace,plan_path,digest)
            directory=_unclaimed_directory(job)
            if directory is None:
                directory=job/('native-official-delivery-start-preflight-recovery-'+uuid.uuid4().hex);directory.mkdir(mode=0o700);_sync(job)
            intent={'format':'montage-delivery-no-start-recovery-intent-1','job_id':job.name,'plan_path':str(plan_path),
                'plan_sha256':digest,'journal_directory':str(directory),
                'new_attempt_directory':str(job/('native-official-delivery-start-restart-'+uuid.uuid4().hex)),
                'new_output_directory':str(job/('final-'+uuid.uuid4().hex)),
                'prefix_sha256':_digest(_normalized_prefix(workspace,prefix)),
                'authority_sha256':{k:prefix[k+'_authority_sha256'] for k in ('active','session')},
                'authority_stamps':{k:list(_file_stamp(workspace/'work'/name)) for k,name in
                    (('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION))},
                'client_code_sha256':client_code_sha256(),'official_binary_sha256':AUDITED_BINARY,
                'original_outcome':'unknown','original_retry_allowed':False,'new_job_creates':0,'new_starts':0}
            _event(job/INTENT,intent)
        evidence=Evidence();intent,directory,attempt,output=_intent(workspace,plan_path,digest,evidence)
        if os.path.lexists(directory/'publication-seal.json'):
            validate_delivery_start_restart_publication(workspace,plan_path,digest,
                _retiring_blocker=not os.path.lexists(directory/'retired-blocker.json'))
            _retire_blocker(workspace,directory,intent)
            result=validate_delivery_start_restart_publication(workspace,plan_path,digest);lease();return result
        if intent['client_code_sha256']!=client_code_sha256() or _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:
            raise ValueError('delivery settings recovery runtime changed')
        blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
        _ensure(blocker,_blocker_value(intent))
        stage=directory/'retired-authority'
        if not os.path.lexists(stage):stage.mkdir(mode=0o700);_sync(directory)
        evidence.directory(stage)
        present=_pair_state(workspace,intent)
        if os.path.lexists(attempt):raise ValueError('delivery restart attempt exists before retirement was sealed')
        archive=directory/'authority'
        if not os.path.lexists(archive):archive.mkdir(mode=0o700);_sync(directory)
        evidence.directory(archive)
        for key,name,saved in (('active',ACTIVE_NATIVE_WRITE,'original-active-authority.json'),
                               ('session',OFFICIAL_NATIVE_SESSION,'original-session-authority.json')):
            target=archive/saved
            if os.path.lexists(target):
                evidence.pin(target)
                if evidence.anchors[str(target)]!=intent['authority_sha256'][key]:raise ValueError('delivery restart archive changed')
            else:
                if not all(present.values()):raise ValueError('delivery restart partial retirement lacks its archive')
                _preserve_bytes(workspace/'work'/name,target,intent['authority_sha256'][key])
        prefix=verify_failed_delivery_start(workspace,plan_path,digest,authority_directory=archive)
        normalized=_normalized_prefix(workspace,prefix)
        if _digest(normalized)!=intent['prefix_sha256']:raise ValueError('delivery restart prefix changed after preservation')
        for path,sha in prefix['anchors'].items():
            evidence.pin(Path(path),json_file=False,limit=128*1024*1024)
            if evidence.anchors[path]!=sha:raise ValueError('delivery restart archive input changed')
        try:os.kill(prefix['original_session']['owner_pid'],0)
        except ProcessLookupError:pass
        else:raise ValueError('original stopped delivery owner is still alive')
        if not os.path.lexists(output):output.mkdir(mode=0o700);_sync(job)
        evidence.directory(output)
        if list(output.iterdir()):raise ValueError('delivery restart fresh output directory is not empty')
        output_record={'format':'montage-delivery-start-restart-output-1','path':str(output),
            'identity':{'device':output.stat().st_dev,'inode':output.stat().st_ino}}
        _ensure(directory/'new-output.json',output_record);_ensure(directory/'prefix.json',normalized)
        def check():
            lease();evidence.check_identities()
            if client_code_sha256()!=intent['client_code_sha256'] or _sha(OFFICIAL_BINARY)!=AUDITED_BINARY:
                raise ValueError('delivery settings recovery runtime changed before retirement')
            for path,inv in prefix['inventories'].items():
                if _inventory(Path(path))!=(set(inv['names']),tuple(inv['stamp'])):
                    raise ValueError('delivery settings recovery original inventory changed')
            if list(output.iterdir()):raise ValueError('delivery settings recovery output is no longer empty')
            if os.path.lexists(attempt):raise ValueError('delivery restart attempt appeared before its recovery was sealed')
            evidence.check_identities()
            if any(_journal_stamp(Path(path))!=tuple(inv['stamp']) for path,inv in prefix['inventories'].items()):
                raise ValueError('delivery settings recovery original directory changed')
            lease();_pair_state(workspace,intent)
            if not _same(Evidence().pin(blocker),_blocker_value(intent)):
                raise ValueError('delivery retirement blocker changed')
        if not all(present.values()) and not os.path.lexists(directory/'publication-ready.json'):
            raise ValueError('delivery restart partial retirement has no durable readiness')
        reads={}
        async with OfficialMCP() as client:
            for name,kind,tool,action,params in _read_requests(prefix):
                check()
                if kind=='production':spec,script,template=compile_production_action(tool,action,params,prefix['context'])
                else:spec,script,template=compile_action(tool,action,params)
                if spec.writes:raise ValueError('delivery recovery observer cannot mutate Resolve')
                response=await client._fixed_script(script);check()
                reads[name]={'template_sha256':template,'response':response}
        check()
        observation={'format':'montage-delivery-no-start-readback-1','job_id':job.name,'plan_sha256':digest,
            'readbacks':reads,'client_close':client.close_evidence(),'new_job_creates':0,'new_starts':0,
            'original_outcome':'unknown','current_grade_verified':False,'render_globals_unchanged':False}
        _check_observation(observation,prefix);_ensure(directory/'current-readback.json',observation)
        publication=_publication(intent,prefix,observation,output_record)
        _ensure(directory/'publication-ready.json',publication);_ensure(job/PUBLICATION,publication)
        verified=validate_delivery_start_restart_publication(workspace,plan_path,digest,_pending=True)
        for path,sha in verified['anchors'].items():
            evidence.pin(Path(path),json_file=False,limit=128*1024*1024)
            if evidence.anchors[path]!=sha:raise ValueError('delivery recovery publication changed before retirement')
        check();evidence.check();present=_pair_state(workspace,intent)
        for key,name in (('session',OFFICIAL_NATIVE_SESSION),('active',ACTIVE_NATIVE_WRITE)):
            check()
            if present[key]:
                source=workspace/'work'/name;target=stage/(key+'.json')
                _rename_exclusive(source,target);_sync(source.parent);_sync(stage)
                if not _marker_matches(target,intent,key,moved=True):
                    if not os.path.lexists(source):
                        _rename_exclusive(target,source);_sync(source.parent);_sync(stage)
                    raise ValueError('foreign global authority moved during retirement; preserved without deletion')
        check();_ensure(directory/'publication-seal.json',_seal(publication))
        validate_delivery_start_restart_publication(workspace,plan_path,digest,_retiring_blocker=True)
        _retire_blocker(workspace,directory,intent)
        result=validate_delivery_start_restart_publication(workspace,plan_path,digest);lease();return result
    finally:os.close(fd)


def delivery_start_recovery_state(job,digest,*,_read_scope=None):
    """Advisory phase only; every action must revalidate under its host lease."""
    import os
    from scripts.resolve_music_reconciliation import Evidence
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
    job=Path(job);workspace=job.parent.parent
    try:
        if has_recovery_artifacts(job) and not os.path.lexists(job/INTENT):
            _unclaimed_directory(job)
            verify_failed_delivery_start(workspace,job/'assembly-plan.json',digest)
            return 'delivery_start_recovery_required'
        if has_recovery_artifacts(job):
            evidence=Evidence();intent,directory,attempt,output=_intent(workspace,job/'assembly-plan.json',digest,evidence)
            if os.path.lexists(directory/'publication-seal.json') and os.path.lexists(directory/'retired-blocker.json'):
                if _read_scope is None:
                    validate_delivery_start_restart_publication(workspace,job/'assembly-plan.json',digest)
                else:
                    from scripts.resolve_delivery_restart import _selection_from_final_read
                    if _selection_from_final_read(_read_scope,job,digest)['mode']!='restart_after_no_start':
                        raise ValueError('closed no-start recovery has no verified second selection')
                return None
            if os.path.lexists(attempt) or os.path.lexists(job/'final-current.json'):
                return 'publication_recovery_blocked'
            archive=directory/'authority'
            prefix=verify_failed_delivery_start(workspace,job/'assembly-plan.json',digest,
                authority_directory=archive if os.path.lexists(archive/'original-session-authority.json') else None)
            if _digest(_normalized_prefix(workspace,prefix))!=intent['prefix_sha256']:
                return 'publication_recovery_blocked'
            _pair_state(workspace,intent)
            blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
            if os.path.lexists(blocker) and not _same(evidence.pin(blocker),_blocker_value(intent)):
                return 'publication_recovery_blocked'
            evidence.check()
            return 'delivery_start_recovery_required'
        first_path=job/'delivery-preenqueue-recovery.json'
        if not os.path.lexists(first_path):return None
        publication=Evidence().pin(first_path);attempt=Path(publication.get('new_attempt_directory',''))
        if attempt.parent!=job or not re.fullmatch(r'native-official-delivery-restart-[0-9a-f]{32}',attempt.name):
            return 'publication_recovery_blocked'
        if not os.path.lexists(attempt/'start-dispatched.json') or os.path.lexists(attempt/'start-verified.json'):
            return None
        verify_failed_delivery_start(workspace,job/'assembly-plan.json',digest)
        return 'delivery_start_recovery_required'
    except (OSError,ValueError,TypeError,KeyError,IndexError):
        return 'publication_recovery_blocked'
