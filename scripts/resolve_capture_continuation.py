"""Independent capture continuation from a sealed, quarantined recovery.

This publishes local task records only. It never replays the old capture,
copies its approvals, or changes Resolve. A new native session must establish
its own fresh grade/source-clock proofs before exporting any review frame.
"""
from __future__ import annotations
import copy
import hashlib
import os
from pathlib import Path
import re
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import host_instance
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_pending_recovery_verify import _names
from scripts.resolve_pending_quarantine import (PUBLICATION, validate_environment_publication,
    _directory_stamp, _file_stamp, _sync)
from scripts.resolve_production_backend import _event, _sha
from scripts.resolve_color_recovery_publication import (JOB, SEAL as RECOVERY_SEAL,
    validate_checkpoint_recovery, _recovery_record_matches, _publish_checkpoint_recovery_locked)

PENDING='capture-continuation-pending.json'
INHERITED='inherited-recovery-environment.json'
SEAL='capture-continuation-publication.json'
CLAIM='capture-continuation-claim.json'
CURRENT='capture-continuation-current.json'


def _digest(value):return hashlib.sha256(canonical(value)).hexdigest()


def _task(workspace,plan_path):
    workspace,plan_path=Path(workspace),Path(plan_path)
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.name!='assembly-plan.json' or plan_path.parent.parent!=workspace/'work'
            or not JOB.fullmatch(plan_path.parent.name)):
        raise ValueError('continuation requires a canonical recovered task')
    return workspace,plan_path.parent


def _sealed(workspace,job,digest):
    plan,plan_sha=_stable_read(job/'assembly-plan.json',4*1024*1024)
    receipt,_=_stable_read(job/'resolve-receipt.json',4*1024*1024)
    binding=validate_checkpoint_recovery(workspace,job,plan,digest,receipt)
    recovery,_=_stable_read(job/'source-color-recovery.json')
    seal,seal_sha=_stable_read(job/RECOVERY_SEAL)
    return {'plan':plan,'plan_sha':plan_sha,'receipt':receipt,'binding':binding,
            'recovery':recovery,'seal_sha':seal_sha}


def _same_basis(source,target):
    if source['plan_sha']!=target['plan_sha'] or source['plan']!=target['plan']:
        raise ValueError('continuation must preserve exact approved plan bytes')
    for key in ('baseline','context','source_baseline','registered_timeline_ids','sources'):
        if source['binding'][key]!=target['binding'][key]:
            raise ValueError('continuation sealed native basis differs: '+key)
    normalized=copy.deepcopy(target['recovery'])
    for key in ('job_id','plan_path','receipt_path'):normalized[key]=source['recovery'][key]
    if not _recovery_record_matches(source['recovery'],normalized):
        raise ValueError('continuation origin or checkpoint differs')
    a=copy.deepcopy(source['receipt']['source_color_variant'])
    b=copy.deepcopy(target['receipt']['source_color_variant'])
    for row in (a,b):
        for key in ('recovery_receipt_path','recovery_receipt_sha256'):row.pop(key,None)
    if a!=b:raise ValueError('continuation style policy or clip grades differ')


def _pins(anchors):
    stamps={}
    for path,sha in anchors.items():
        p=Path(path);stamp=_file_stamp(p)
        if _sha(p)!=sha or _file_stamp(p)!=stamp:raise ValueError('continuation evidence changed')
        stamps[path]=stamp
    return stamps


def _unchanged(stamps,directories):
    if (any(_file_stamp(Path(p))!=stamp for p,stamp in stamps.items())
            or any(_directory_stamp(Path(p))!=stamp for p,stamp in directories.items())):
        raise ValueError('continuation evidence identity changed')


def _source(workspace,job,digest):
    if any(os.path.lexists(job/n) for n in (PENDING,INHERITED,SEAL)):
        raise ValueError('continuation inheritance requires one original environment root')
    publication,pub_sha=_stable_read(job/PUBLICATION)
    if publication.get('format')!='montage-recovery-environment-publication-1':
        raise ValueError('continuation source is not a quarantined original environment')
    inventory,unknowns,capture_dirs=_capture_inventory(job)
    original=Path(publication.get('original_journal_directory',''))
    if (original.parent!=job or not re.fullmatch('native-official-capture-[0-9a-f]{32}',original.name)
            or unknowns!={original.name:['operation-0005.unknown.json']}
            or os.path.lexists(job/'recovered-capture-failure.json')):
        raise ValueError('source has unresolved capture records outside its verified quarantine')
    source=_sealed(workspace,job,digest)
    media_stamps={path:_file_stamp(Path(path)) for path in source['binding']['sources']}
    environment=validate_environment_publication(workspace,job/'assembly-plan.json',digest)
    _unchanged(media_stamps,{})
    # The source quarantine proof independently fixes its own unknown capture;
    # a same-named file or advisory UI state cannot authorize this publication.
    source.update(environment=environment,publication_sha=pub_sha,media_stamps=media_stamps,
        capture_inventory=inventory,capture_directories=capture_dirs,unknown_scope_sha256=_digest(unknowns))
    return source


def _capture_inventory(job):
    inventory={};unknowns={};directories={}
    for number,path in enumerate(job.glob('native-official-capture-*')):
        if number>=64:raise ValueError('capture journal inventory exceeds bound')
        directories[str(path)]=_directory_stamp(path)
        names=sorted(_names(path,512));inventory[path.name]=names
        failures=[name for name in names if name.endswith('.unknown.json')]
        if failures:unknowns[path.name]=failures
    return inventory,unknowns,directories


def _source_unchanged(job,source,stamps=None,directories=None):
    if (_capture_inventory(job)[0]!=source['capture_inventory']
            or os.path.lexists(job/'recovered-capture-failure.json')):
        raise ValueError('source capture inventory changed during continuation')
    # Scans may block on storage. Check all cheap identities together after
    # the final scan, including metadata checked before entering this helper.
    _unchanged({**source['media_stamps'],**(stamps or {})},
               {**source['capture_directories'],**(directories or {})})


def _current(source,target,digest,claim_sha,inherited_sha):
    return {'format':'montage-capture-continuation-current-1','source_job_id':source.name,
            'job_id':target.name,'plan_path':str(target/'assembly-plan.json'),'plan_sha256':digest,
            'claim_sha256':claim_sha,'inherited_environment_sha256':inherited_sha}


def _result(job,digest,source):
    return {'status':'independent_capture_continuation_ready','job_id':job.name,
        'source_job_id':source.name,
        'plan_path':str(job/'assembly-plan.json'),'plan_sha256':digest,'native_operations':0,
        'old_capture_retry_allowed':False,'picture_approved':False,'final_film':False}


def validate_capture_continuation(workspace,plan_path,digest):
    """File-only validation, deliberately independent of target load_job recursion."""
    workspace,job=_task(workspace,plan_path)
    if os.path.lexists(job/PUBLICATION):raise ValueError('continuation has ambiguous environment roots')
    pending,pending_sha=_stable_read(job/PENDING)
    inherited,inherited_sha=_stable_read(job/INHERITED)
    seal,seal_sha=_stable_read(job/SEAL)
    if (type(inherited.get('source_job_id')) is not str or not JOB.fullmatch(inherited['source_job_id'])
            or inherited['source_job_id']==job.name):
        raise ValueError('continuation source identity differs')
    source_job=workspace/'work'/inherited['source_job_id']
    directories={str(p):_directory_stamp(p) for p in (workspace,workspace/'work',source_job,job)}
    source=_source(workspace,source_job,digest);target=_sealed(workspace,job,digest)
    _same_basis(source,target)
    claim,claim_sha=_stable_read(source_job/CLAIM)
    current,current_sha=_stable_read(source_job/CURRENT)
    expected_claim={'format':'montage-capture-continuation-claim-1','source_job_id':source_job.name,
        'plan_sha256':digest,'job_id':job.name,'source_environment_sha256':source['publication_sha'],
        'automatic_retry_allowed':False}
    expected_pending={'format':'montage-capture-continuation-pending-1','job_id':job.name,
        'plan_sha256':digest,'source_job_id':source_job.name,'claim_sha256':claim_sha}
    expected_inherited={'format':'montage-inherited-recovery-environment-1','job_id':job.name,
        'plan_path':str(job/'assembly-plan.json'),'plan_sha256':digest,'source_job_id':source_job.name,
        'source_environment_sha256':source['publication_sha'],'source_recovery_seal_sha256':source['seal_sha'],
        'source_unknown_scope_sha256':source['unknown_scope_sha256'],
        'target_recovery_seal_sha256':target['seal_sha'],'claim_sha256':claim_sha,'pending_sha256':pending_sha,
        'sealed_baseline_sha256':_digest(target['binding']['baseline']),
        'context_sha256':_digest(target['binding']['context']),
        'timeline_roles_sha256':_digest(target['binding']['registered_timeline_ids']),
        'sources_sha256':_digest(target['binding']['sources']),
        'source_original_capture_status':'unknown','old_capture_retry_allowed':False,
        'approvals_transferred':False,'native_operations':0}
    expected_current=_current(source_job,job,digest,claim_sha,inherited_sha)
    expected_seal={'format':'montage-capture-continuation-publication-1','job_id':job.name,'plan_sha256':digest,
        'file_sha256':{PENDING:pending_sha,INHERITED:inherited_sha},
        'source_claim_sha256':claim_sha,'source_current_sha256':current_sha,
        'target_recovery_seal_sha256':target['seal_sha'],'picture_approved':False,'native_operations':0}
    if (claim!=expected_claim or pending!=expected_pending or inherited!=expected_inherited
            or current!=expected_current or seal!=expected_seal):
        raise ValueError('continuation publication is partial or changed')
    anchors={**source['binding']['anchors'],**target['binding']['anchors'],**source['environment']['anchors'],
        str(job/PENDING):pending_sha,str(job/INHERITED):inherited_sha,str(job/SEAL):seal_sha,
        str(source_job/CLAIM):claim_sha,str(source_job/CURRENT):current_sha}
    stamps=_pins(anchors);_source_unchanged(source_job,source,stamps,directories)
    return {'baseline':copy.deepcopy(source['environment']['baseline']),'anchors':anchors,
            'picture_approved':False,'native_operations':0}


def publish_capture_continuation(workspace,plan_path,digest):
    """One source claim, a fresh independent job, complete seal written last."""
    workspace,source_job=_task(workspace,plan_path)
    with host_instance(workspace):
        source=_source(workspace,source_job,digest)
        if os.path.lexists(source_job/CLAIM):
            claim,_=_stable_read(source_job/CLAIM)
            if (type(claim.get('job_id')) is not str or not JOB.fullmatch(claim['job_id'])
                    or not os.path.lexists(source_job/CURRENT)):
                raise ValueError('独立续接任务尚未发布完成；记录已保留，不会重复创建。')
            target=workspace/'work'/claim['job_id']
            validate_capture_continuation(workspace,target/'assembly-plan.json',digest)
            return _result(target,digest,source_job)
        if os.path.lexists(source_job/CURRENT):raise ValueError('continuation link has no exclusive claim')
        target=workspace/'work'/('openmontage-app-'+uuid.uuid4().hex)
        directories={str(p):_directory_stamp(p) for p in (workspace,workspace/'work',source_job)}
        source_anchors={**source['binding']['anchors'],**source['environment']['anchors']}
        stamps=_pins(source_anchors)
        _source_unchanged(source_job,source)
        claim={'format':'montage-capture-continuation-claim-1','source_job_id':source_job.name,
            'plan_sha256':digest,'job_id':target.name,'source_environment_sha256':source['publication_sha'],
            'automatic_retry_allowed':False}
        _event(source_job/CLAIM,claim);claim_sha=_stable_read(source_job/CLAIM)[1]
        origin=source['recovery']['origin']
        _publish_checkpoint_recovery_locked(workspace,origin['parent_plan_path'],digest,
            origin['failed_receipt_path'],origin['export_directory'],job_id=target.name,
            continuation={'source_job_id':source_job.name,'claim_sha256':claim_sha})
        _sync(workspace/'work')
        target_data=_sealed(workspace,target,digest);_same_basis(source,target_data)
        pending,pending_sha=_stable_read(target/PENDING)
        inherited={'format':'montage-inherited-recovery-environment-1','job_id':target.name,
            'plan_path':str(target/'assembly-plan.json'),'plan_sha256':digest,'source_job_id':source_job.name,
            'source_environment_sha256':source['publication_sha'],'source_recovery_seal_sha256':source['seal_sha'],
            'source_unknown_scope_sha256':source['unknown_scope_sha256'],
            'target_recovery_seal_sha256':target_data['seal_sha'],'claim_sha256':claim_sha,'pending_sha256':pending_sha,
            'sealed_baseline_sha256':_digest(target_data['binding']['baseline']),
            'context_sha256':_digest(target_data['binding']['context']),
            'timeline_roles_sha256':_digest(target_data['binding']['registered_timeline_ids']),
            'sources_sha256':_digest(target_data['binding']['sources']),
            'source_original_capture_status':'unknown','old_capture_retry_allowed':False,
            'approvals_transferred':False,'native_operations':0}
        _source_unchanged(source_job,source,stamps,directories)
        _event(target/INHERITED,inherited);inherited_sha=_stable_read(target/INHERITED)[1]
        current=_current(source_job,target,digest,claim_sha,inherited_sha)
        _event(source_job/CURRENT,current);current_sha=_stable_read(source_job/CURRENT)[1]
        # Original sealed task data plus every source input stays fixed across
        # publication. The continuation seal is its final admission boundary.
        final_stamps={**stamps,**_pins(target_data['binding']['anchors']),**_pins({
            str(target/PENDING):pending_sha,str(target/INHERITED):inherited_sha,
            str(source_job/CLAIM):claim_sha,str(source_job/CURRENT):current_sha})}
        _source_unchanged(source_job,source,final_stamps,directories)
        _event(target/SEAL,{'format':'montage-capture-continuation-publication-1','job_id':target.name,
            'plan_sha256':digest,'file_sha256':{PENDING:pending_sha,INHERITED:inherited_sha},
            'source_claim_sha256':claim_sha,'source_current_sha256':current_sha,
            'target_recovery_seal_sha256':target_data['seal_sha'],'picture_approved':False,'native_operations':0})
        validate_capture_continuation(workspace,target/'assembly-plan.json',digest)
        return _result(target,digest,source_job)


def continuation_advice(job):
    """Bounded UI hint only; publication performs independent full validation."""
    job=Path(job)
    if os.path.lexists(job/INHERITED):
        inherited,_=_stable_read(job/INHERITED)
        return {'capture_continuation_source_job_id':inherited.get('source_job_id')}
    unknown=False
    for number,journal in enumerate(job.glob('native-official-capture-*')):
        if number>=64:raise ValueError('capture journal inventory exceeds bound')
        if any(journal.glob('*.unknown.json')):unknown=True
    if not unknown or not os.path.lexists(job/PUBLICATION):return {}
    if os.path.lexists(job/CLAIM):
        if os.path.lexists(job/CURRENT):
            current,_=_stable_read(job/CURRENT)
            target=current.get('job_id')
            if (type(target) is str and JOB.fullmatch(target) and target!=job.name
                    and os.path.lexists(job.parent/target/SEAL)):
                return {'capture_continuation_state':'published','capture_continuation_job_id':target}
        return {'capture_continuation_state':'incomplete'}
    return {'capture_continuation_state':'required'}
