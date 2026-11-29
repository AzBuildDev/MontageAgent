"""Independent file-only verification of a closed pending-capture diagnostic.

This verifies export records and artifacts, never native quiescence or authority
retirement. It cannot treat the original frame capture as successful.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import re
import stat

from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_backend import canonical
from scripts.resolve_production_backend import _sha, _drp_artifact
from scripts.resolve_production_actions import compile_production_action
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_recovery_environment import validate_recorded_recovery_environment


def _names(directory, maximum=32):
    names=set()
    with os.scandir(directory) as entries:
        for entry in entries:
            names.add(entry.name)
            if len(names)>maximum:raise ValueError('pending diagnostic inventory exceeds bound')
    return names


def _artifact(path, limit):
    before=path.lstat()
    if (path.resolve(strict=True)!=path or not stat.S_ISREG(before.st_mode)
            or before.st_uid!=os.getuid() or before.st_nlink!=1 or not 0<before.st_size<=limit):
        raise ValueError('pending diagnostic artifact is not canonical, owned and bounded')
    digest=_sha(path);after=path.lstat()
    identity=lambda s:(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
    if identity(before)!=identity(after):raise ValueError('pending diagnostic artifact changed while hashing')
    return digest


def verify_pending_recovery_proof(workspace, plan_path, digest, directory, *, quarantine_directory=None,
                                  allow_retained_authority=False, archive_only=False):
    """Verify retained evidence, optionally reading the pair from a closed archive.

    An archive is only an alternate location for the exact historical bytes.
    Accepting it does not establish that removing the global pair was safe.
    """
    from scripts.resolve_recovered_timeline_backend import RecoveredGradeCheckpointBackend
    from scripts.resolve_color_checkpoint import verify_color_checkpoint
    from scripts.openmontage_source_clock import verify_source_clock, SOURCE_CLOCK_POLICY
    from scripts.resolve_navigation_binding import _check_sources
    from scripts.resolve_pending_recovery_proof import _dispatch_matches

    workspace,plan_path,directory=map(Path,(workspace,plan_path,directory))
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or directory.resolve(strict=True)!=directory or directory.parent!=plan_path.parent
            or not re.fullmatch(r'native-official-post-reboot-proof-[0-9a-f]{32}',directory.name)):
        raise ValueError('pending diagnostic verification requires its canonical task directory')
    backend=RecoveredGradeCheckpointBackend(workspace,str(plan_path),digest)
    suffixes=('prepared','dispatched','observed','verified','retired-diagnostic-authority')
    expected={'binding.json','business-result.json','grade-proof.json','clock-proof.json',
              'CurrentGradeReadback.drp','SourceClock.fcpxml'}
    expected.update(f'operation-{n:04d}.{s}.json' for n in (1,2) for s in suffixes)
    if _names(directory)!=expected:raise ValueError('pending diagnostic has missing, unknown or unexpected records')
    values={};hashes={};aliases={}
    def read(path):
        value,sha=_stable_read(aliases.get(str(path),path))
        values[str(path)]=value;hashes[str(path)]=sha;return value
    binding=read(directory/'binding.json');result=read(directory/'business-result.json')
    old=Path(binding.get('original_journal_directory',''))
    if (binding.get('format')!='montage-pending-recovery-proof-binding-1'
            or binding.get('job_id')!=backend.job.name or binding.get('plan_path')!=str(plan_path)
            or binding.get('plan_sha256')!=digest or binding.get('journal_directory')!=str(directory)
            or binding.get('expected_context')!=backend.expected_context
            or binding.get('original_attempt_retry_allowed') is not False
            or binding.get('original_authority_retirement_allowed') is not False
            or any(not isinstance(binding.get(k),str) or not re.fullmatch(r'[0-9a-f]{64}',binding[k])
                   for k in ('client_code_sha256','official_binary_sha256'))
            or old.parent!=backend.job or old.resolve(strict=True)!=old
            or not re.fullmatch(r'native-official-capture-[0-9a-f]{32}',old.name)):
        raise ValueError('pending diagnostic binding differs')
    original_files={workspace/'work'/ACTIVE_NATIVE_WRITE,workspace/'work'/OFFICIAL_NATIVE_SESSION}
    original_files.update(old/name for name in ('binding.json','operation-0005.prepared.json',
        'operation-0005.dispatched.json','operation-0005.unknown.json'))
    original_hashes=binding.get('original_authority_sha256')
    if type(original_hashes) is not dict or set(original_hashes)!={str(p) for p in original_files}:
        raise ValueError('pending diagnostic original evidence set differs')
    archive=None
    archive_identity=None
    def directory_identity(path):
        info=path.lstat()
        if (path.resolve(strict=True)!=path or not stat.S_ISDIR(info.st_mode)
                or info.st_uid!=os.getuid() or info.st_mode&0o022):
            raise ValueError('pending archive directory is no longer canonical and owned')
        return (info.st_dev,info.st_ino,info.st_mode,info.st_uid)
    archive_names={'binding.json','original-active-authority.json','original-session-authority.json'}
    pair=(workspace/'work'/ACTIVE_NATIVE_WRITE,workspace/'work'/OFFICIAL_NATIVE_SESSION)
    if (type(allow_retained_authority) is not bool or type(archive_only) is not bool
            or (allow_retained_authority or archive_only) and quarantine_directory is None
            or allow_retained_authority and archive_only):
        raise ValueError('retained authority verification requires an explicit archive')
    def check_pair():
        # A historical file proof says nothing about global write readiness.
        # Ordinary native admission must still obtain host_instance's lease.
        if archive_only:return True
        if allow_retained_authority:
            return all(_stable_read(p)[1]==original_hashes[str(p)] for p in pair)
        return not any(os.path.lexists(p) for p in pair)
    if quarantine_directory is not None:
        archive=Path(quarantine_directory)
        if (archive.parent!=backend.job or archive.resolve(strict=True)!=archive
                or not re.fullmatch(r'native-official-post-reboot-quarantine-[0-9a-f]{32}',archive.name)
                or _names(archive,3)!=archive_names or not check_pair()):
            raise ValueError('pending archive requires its canonical closed directory and absent global pair')
        archive_identity=directory_identity(archive)
        archived_binding=read(archive/'binding.json')
        archived_paths=(archive/'original-active-authority.json',archive/'original-session-authority.json')
        expected_archive={'format':'montage-pending-capture-quarantine-1',
            'job_id':backend.job.name,'plan_path':str(plan_path),'plan_sha256':digest,
            'journal_directory':str(archive),'original_journal_directory':str(old),
            'diagnostic_journal_directory':str(directory),
            'original_authority_sha256':{str(p):original_hashes[str(p)] for p in pair},
            'original_capture_status':'unknown','original_attempt_retry_allowed':False,
            'picture_approved':False}
        if archived_binding!=expected_archive:raise ValueError('pending archive binding differs')
        aliases.update({str(p):a for p,a in zip(pair,archived_paths)})
    for p in original_files:
        read(p)
        if hashes[str(p)]!=original_hashes[str(p)]:raise ValueError('original pending evidence changed')
    active=values[str(workspace/'work'/ACTIVE_NATIVE_WRITE)];session=values[str(workspace/'work'/OFFICIAL_NATIVE_SESSION)]
    old_inventory=_names(old,64)
    required_dispatched={f'operation-{n:04d}.dispatched.json' for n in range(1,6)}
    if ({n for n in old_inventory if n.endswith('.dispatched.json')}!=required_dispatched
            or {n for n in old_inventory if n.endswith('.unknown.json')}!={'operation-0005.unknown.json'}
            or 'operation-0005.observed.json' in old_inventory or 'operation-0005.verified.json' in old_inventory):
        raise ValueError('original capture inventory no longer describes one unknown frame')
    original_binding=values[str(old/'binding.json')]
    if (original_binding.get('format')!='montage-official-timeline-1'
            or original_binding.get('backend')!='blackmagic-official-stdio-v1'
            or original_binding.get('purpose')!='capture_picture'
            or original_binding.get('job_id')!=backend.job.name
            or original_binding.get('plan_path')!=str(plan_path) or original_binding.get('plan_sha256')!=digest
            or original_binding.get('source_bindings_sha256')!=hashlib.sha256(canonical(backend.sources)).hexdigest()):
        raise ValueError('original capture binding identity differs')
    prior=None
    actions=[('project_manager','export_recovery_project'),('timeline','export'),('timeline','export'),
             ('resolve_control','open_page'),('timeline','capture_frame')]
    for n,(tool,action) in enumerate(actions,1):
        prefix=old/f'operation-{n:04d}'
        p=read(prefix.with_suffix('.prepared.json'));d=read(prefix.with_suffix('.dispatched.json'))
        if (any(p.get(k)!=v for k,v in original_binding.items())
                or p.get('operation_id')!=prefix.name or p.get('expected_context')!=backend.expected_context
                or (p.get('tool'),p.get('action'))!=(tool,action) or not _dispatch_matches(p,d)
                or type(p.get('preflight')) is not dict or p['preflight'].get('context')!=backend.expected_context
                or prior is not None and p['preflight']!=prior):
            raise ValueError('original capture operation chain differs')
        _,_,template=compile_production_action(tool,action,p.get('params'),backend.expected_context,preflight=p['preflight'])
        if p.get('template_sha256')!=template:raise ValueError('original capture fixed template differs')
        if n<5:
            checked=read(prefix.with_suffix('.verified.json'));observed=read(prefix.with_suffix('.observed.json'))
            authority=read(prefix.with_suffix('.authority.json'))
            if (checked.get('status')!='verified' or any(checked.get(k)!=v for k,v in p.items())
                    or observed!={'value':checked.get('value'),'snapshot':checked.get('readback')}
                    or authority!={'format':'montage-active-native-write-1','backend':'blackmagic-official-stdio-v1',
                        'job_id':backend.job.name,'plan_sha256':digest,'journal_directory':str(old),
                        'operation_id':prefix.name,'expected_context':backend.expected_context}):
                raise ValueError('original capture verified prefix differs')
            prior=checked.get('readback')
    prepared=values[str(old/'operation-0005.prepared.json')];unknown=values[str(old/'operation-0005.unknown.json')]
    if (active.get('format')!='montage-active-native-write-1'
            or session.get('format')!='montage-official-native-session-1'
            or active.get('operation_id')!='operation-0005' or active.get('expected_context')!=backend.expected_context
            or any(v.get('job_id')!=backend.job.name or v.get('plan_sha256')!=digest
                   or v.get('journal_directory')!=str(old) for v in (active,session))
            or (prepared.get('tool'),prepared.get('action'))!=('timeline','capture_frame')
            or prepared.get('operation_id')!='operation-0005' or prepared.get('expected_context')!=backend.expected_context
            or not _dispatch_matches(prepared,values[str(old/'operation-0005.dispatched.json')])
            or unknown.get('status')!='unknown' or unknown.get('automatic_retry_allowed') is not False
            or os.path.lexists(old/'operation-0005.verified.json')):
        raise ValueError('original capture is not the bound unknown operation')
    claim=read(old/'post-reboot-proof-claim.json')
    if (claim.get('format')!='montage-pending-recovery-proof-claim-1'
            or claim.get('journal_directory')!=str(directory) or claim.get('job_id')!=backend.job.name
            or claim.get('plan_sha256')!=digest or claim.get('automatic_retry_allowed') is not False
            or type(claim.get('owner_pid')) is not int or claim['owner_pid']<=0):
        raise ValueError('pending diagnostic claim differs')
    observation=binding.get('environment_observation')
    if type(observation) is not dict:raise ValueError('pending diagnostic environment evidence missing')
    environment=validate_recorded_recovery_environment(backend.baseline,observation)
    if (any(observation.get(k)!=v for k,v in environment.items())
            or observation.get('job_id')!=backend.job.name or observation.get('plan_sha256')!=digest
            or observation.get('original_authority_preserved') is not True
            or observation.get('client_code_sha256')!=binding['client_code_sha256']
            or observation.get('sources_sha256')!=backend.sources
            or observation.get('authority_sha256')!={'active':hashes[str(workspace/'work'/ACTIVE_NATIVE_WRITE)],
                'session':hashes[str(workspace/'work'/OFFICIAL_NATIVE_SESSION)]}):
        raise ValueError('pending diagnostic environment evidence differs')
    snapshot=observation['readbacks'][0];artifacts=[]
    for number,(tool,action,params) in enumerate((('project_manager','export_recovery_project',
            {'name':backend.receipt['project']['name'],'path':str(directory/'CurrentGradeReadback.drp'),
             'expected_project_id':backend.owned_project_id}),
            ('timeline','export',{'path':str(directory/'SourceClock.fcpxml'),'format':'fcpxml'})),1):
        prefix=directory/f'operation-{number:04d}'
        rows={suffix:read(prefix.with_suffix('.'+suffix+'.json')) for suffix in suffixes}
        record=rows['prepared'];checked=rows['verified'];observed=rows['observed']
        _,_,template=compile_production_action(tool,action,params,backend.expected_context,preflight=snapshot)
        exact={'format':'montage-pending-recovery-export-1','job_id':backend.job.name,'plan_sha256':digest,
            'operation_id':prefix.name,'tool':tool,'action':action,'params':params,'template_sha256':template,
            'preflight':snapshot,'authority_sha256':original_hashes,'client_code_sha256':binding['client_code_sha256'],
            'official_binary_sha256':binding['official_binary_sha256']}
        ack=({'success':True,'project_id':backend.owned_project_id,'with_stills_and_luts':True}
             if number==1 else {'success':True,'export_type':'EXPORT_FCPXML_1_10','export_subtype':'EXPORT_NONE'})
        response={'context':backend.expected_context,'value':ack}
        if (record!=exact or rows['dispatched']!=record or rows['retired-diagnostic-authority']!=record
                or checked.get('status')!='verified' or any(checked.get(k)!=v for k,v in record.items())
                or checked.get('response')!=response or checked.get('readback')!=snapshot
                or observed!={'response':response,'snapshot':snapshot}):
            raise ValueError('pending diagnostic operation or readback differs')
        artifacts.append(checked['artifact'])
    grade,clock=artifacts
    grade_path=directory/'CurrentGradeReadback.drp';xml=directory/'SourceClock.fcpxml'
    if xml.is_dir():
        if _names(xml,2)!={'Info.fcpxml'}:raise ValueError('pending clock package has unexpected files')
        xml=xml/'Info.fcpxml'
    for p,limit,artifact in ((grade_path,128*1024*1024,grade),(xml,8*1024*1024,clock)):
        if artifact.get('path')!=str(p) or _artifact(p,limit)!=artifact.get('sha256'):
            raise ValueError('pending diagnostic artifact hash differs')
        hashes[str(p)]=artifact['sha256']
    if _drp_artifact(grade_path,backend.owned_project_id)!=grade:
        raise ValueError('pending diagnostic DRP identity differs')
    grade_proof=read(directory/'grade-proof.json');clock_proof=read(directory/'clock-proof.json')
    fresh=verify_color_checkpoint(workspace,checkpoint={'path':str(grade_path),'sha256':grade['sha256']},**backend.grade_inputs)
    content=lambda v:{k:value for k,value in v.items() if k!='input_stamps'}
    if content(fresh)!=content(grade_proof) or fresh.get('all_grade_bodies_match') is not True:
        raise ValueError('pending diagnostic grade proof differs')
    structure=snapshot['structure'];tracks=structure['tracks']['video']['tracks']
    if len(tracks)!=1:raise ValueError('pending diagnostic video track coverage differs')
    native=[{'timeline_item_id':r['timeline_item_id'],'source_start':r['source_start'],
        'source_end':r['native_source_end'],'right_offset':r['right_offset']} for r in tracks[0]['items']]
    ranges=verify_source_clock(xml,backend.receipt['shots'],backend.media,structure,
        snapshot['inspection']['timeline_frame_rate'],native)
    if clock_proof!={'policy':SOURCE_CLOCK_POLICY,'ranges':ranges,'shot_count':len(ranges),'picture_approved':False}:
        raise ValueError('pending diagnostic clock proof differs')
    for n,name in ((1,'grade'),(2,'clock')):
        checked=values[str(directory/f'operation-{n:04d}.verified.json')]
        if checked.get('proof_sha256')!=hashes[str(directory/(name+'-proof.json'))]:
            raise ValueError('pending diagnostic proof hash differs')
    expected_result={'format':'montage-pending-recovery-proof-result-1',
        'status':'fresh_grade_and_clock_verified_original_capture_unknown','job_id':backend.job.name,
        'plan_sha256':digest,'journal_directory':str(directory),'grade_artifact':grade,'clock_artifact':clock,
        'native_exports':2,'grade_mutations':0,'clip_grade_count':len(fresh['grade_bindings']),
        'clock_shot_count':len(ranges),'original_authority_preserved':True,'original_attempt_retry_allowed':False,
        'original_authority_retirement_allowed':False,'picture_approved':False,'final_film':False}
    if result!=expected_result:raise ValueError('pending diagnostic business result differs')
    backend._check_anchors();_check_sources(backend)
    if _names(directory)!=expected or _names(old,64)!=old_inventory:
        raise ValueError('pending diagnostic or original capture inventory changed')
    for p,sha in hashes.items():
        actual=_stable_read(aliases.get(p,Path(p)))[1] if p in values else _artifact(Path(p),128*1024*1024 if p==str(grade_path) else 8*1024*1024)
        if actual!=sha:raise ValueError('pending diagnostic inputs changed during verification')
    if archive is not None and (directory_identity(archive)!=archive_identity
            or _names(archive,3)!=archive_names or not check_pair()):
        raise ValueError('pending archive or global authority changed during verification')
    return {'status':'pending_diagnostic_independently_verified_original_capture_unknown',
        'job_id':backend.job.name,'journal_directory':str(directory),'input_sha256':hashes,
        'archived_authority_paths':{p:str(a) for p,a in aliases.items()},
        'snapshot_sha256':hashlib.sha256(canonical(snapshot)).hexdigest(),
        'clip_grade_count':len(fresh['grade_bindings']),'timeline_grade_pairs':len(fresh['timeline_grade_body_proofs']),
        'original_fixed_templates_checked':5,'diagnostic_fixed_exports_checked':2,
        'clock_shot_count':len(ranges),'original_attempt_retry_allowed':False,
        'original_authority_retirement_allowed':False,'native_writes':0,'picture_approved':False,'final_film':False}
