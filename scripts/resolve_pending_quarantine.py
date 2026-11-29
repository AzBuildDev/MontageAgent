"""Post-reboot capture quarantine and explicit recovered environment binding.

The old frame remains unknown and cannot be retried. A fully validated local
publication precedes removal of either global blocker. No grade, timeline or
viewer mutation is sent to Resolve; subsequent capture needs its own fresh
grade and source-clock proofs in the ordinary production session.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
from scripts.resolve_navigation_verifier import _stable_read
from scripts.resolve_pending_recovery_verify import verify_pending_recovery_proof
from scripts.resolve_production_backend import _event
from scripts.resolve_recovery_environment import validate_recorded_recovery_environment

PUBLICATION='recovery-environment-publication.json'


def _file_stamp(path):
    s=path.lstat()
    if not stat.S_ISREG(s.st_mode) or path.resolve(strict=True)!=path:
        raise ValueError('quarantine input is no longer a canonical ordinary file')
    return (s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns,s.st_mode,s.st_uid,s.st_nlink)


def _directory_stamp(path):
    s=path.lstat()
    if (not stat.S_ISDIR(s.st_mode) or path.resolve(strict=True)!=path
            or s.st_uid!=os.getuid() or s.st_mode&0o022):
        raise ValueError('quarantine directory is no longer canonical and owned')
    return (s.st_dev,s.st_ino,s.st_mode,s.st_uid)


def _checked_sources(backend):
    from scripts.resolve_navigation_binding import _check_sources
    stamps={p:_file_stamp(Path(p)) for p in backend.sources}
    _check_sources(backend)
    if any(_file_stamp(Path(p))!=stamp for p,stamp in stamps.items()):
        raise ValueError('quarantine source changed while hashing')
    return stamps


def parse_kernel_boot(value):
    if type(value) is not str or len(value)>256:
        raise ValueError('invalid kernel boot observation')
    match=re.fullmatch(r'\{ sec = ([0-9]{1,12}), usec = ([0-9]{1,6}) \} [^\n]+\n?',value)
    if not match or int(match[1])<=0 or int(match[2])>=1_000_000:
        raise ValueError('invalid kernel boot observation')
    return int(match[1])+int(match[2])/1_000_000


def kernel_boot_observation():
    result=subprocess.run(['/usr/sbin/sysctl','-n','kern.boottime'],capture_output=True,timeout=5,check=True)
    raw=result.stdout.decode('ascii',errors='strict')
    return {'source':'local_kernel_kern.boottime','raw':raw,'epoch':parse_kernel_boot(raw)}


def _ended_before_boot(dispatched, session, boot, *, check_owner):
    timestamp=dispatched.get('dispatched_at');owner=session.get('owner_pid')
    if (type(timestamp) not in (int,float) or not math.isfinite(timestamp) or timestamp<=0
            or type(owner) is not int or owner<=0 or type(boot) is not dict
            or set(boot)!={'source','raw','epoch'} or boot['source']!='local_kernel_kern.boottime'
            or type(boot['epoch']) not in (int,float) or not math.isfinite(boot['epoch'])
            or boot['epoch']!=parse_kernel_boot(boot['raw']) or timestamp>=boot['epoch']):
        raise ValueError('original dispatch does not precede the observed kernel boot')
    if check_owner:
        try:os.kill(owner,0)
        except ProcessLookupError:pass
        else:raise ValueError('original capture owner is still alive')


def _sync(directory):
    fd=os.open(directory,os.O_RDONLY|os.O_NOFOLLOW)
    try:os.fsync(fd)
    finally:os.close(fd)


def _preserve_bytes(source, target, expected):
    """Copy, rather than hardlink, so both copies stay independently verifiable."""
    if _stable_read(source)[1]!=expected:raise ValueError('original authority changed before preservation')
    raw=source.read_bytes()
    if len(raw)>1024*1024 or hashlib.sha256(raw).hexdigest()!=expected:
        raise ValueError('original authority changed while preserving')
    fd=os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'wb',closefd=False) as stream:
            stream.write(raw);stream.flush();os.fsync(fd)
    finally:os.close(fd)
    if _stable_read(source)[1]!=expected or _stable_read(target)[1]!=expected:
        raise ValueError('preserved authority differs')
    _sync(target.parent)


def validate_environment_publication(workspace, plan_path, digest, *, retained_authority=False):
    """Independent file-only loader. It never removes a marker or opens a client."""
    from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend

    workspace,plan_path=Path(workspace),Path(plan_path)
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.parent.parent!=workspace/'work'):
        raise ValueError('environment publication requires a canonical task')
    job=plan_path.parent;pointer=job/PUBLICATION
    publication,pointer_sha=_stable_read(pointer)
    keys={'format','job_id','plan_path','plan_sha256','quarantine_directory','diagnostic_directory',
          'original_journal_directory','original_authority_sha256','environment_observation',
          'diagnostic_snapshot_sha256','kernel_boot','original_capture_status',
          'original_attempt_retry_allowed','picture_approved','native_mutations'}
    if (set(publication)!=keys or publication['format']!='montage-recovery-environment-publication-1'
            or publication['job_id']!=job.name or publication['plan_path']!=str(plan_path)
            or publication['plan_sha256']!=digest or publication['original_capture_status']!='unknown'
            or publication['original_attempt_retry_allowed'] is not False
            or publication['picture_approved'] is not False or type(publication['native_mutations']) is not int
            or publication['native_mutations']!=0):
        raise ValueError('environment publication binding differs')
    archive=Path(publication['quarantine_directory']);diagnostic=Path(publication['diagnostic_directory'])
    directories={p:_directory_stamp(p) for p in (workspace,job,archive,diagnostic)}
    proof=verify_pending_recovery_proof(workspace,plan_path,digest,diagnostic,
        quarantine_directory=archive,allow_retained_authority=retained_authority,
        archive_only=not retained_authority)
    binding,_=_stable_read(diagnostic/'binding.json')
    old=Path(binding['original_journal_directory'])
    directories[old]=_directory_stamp(old)
    pair={str(workspace/'work'/n):binding['original_authority_sha256'][str(workspace/'work'/n)]
          for n in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)}
    if (publication['original_journal_directory']!=str(old) or publication['original_authority_sha256']!=pair
            or publication['diagnostic_snapshot_sha256']!=proof['snapshot_sha256']):
        raise ValueError('environment publication original evidence differs')
    session,_=_stable_read(archive/'original-session-authority.json')
    dispatched,_=_stable_read(old/'operation-0005.dispatched.json')
    _ended_before_boot(dispatched,session,publication['kernel_boot'],check_owner=False)
    # Constructor intentionally uses the sealed baseline; the bind hook runs
    # only after __aenter__ acquires the ordinary host lease, avoiding recursion.
    backend=RecoveredTimelineBackend(workspace,str(plan_path),digest)
    observation=publication['environment_observation']
    validate_recorded_recovery_environment(backend.baseline,observation)
    if (observation.get('job_id')!=job.name or observation.get('plan_sha256')!=digest
            or observation.get('sources_sha256')!=backend.sources
            or observation.get('authority_sha256')!={'active':pair[str(workspace/'work'/ACTIVE_NATIVE_WRITE)],
                                                   'session':pair[str(workspace/'work'/OFFICIAL_NATIVE_SESSION)]}
            or observation['observed_snapshot_sha256']!=proof['snapshot_sha256']):
        raise ValueError('environment publication observation differs')
    anchors={proof['archived_authority_paths'].get(p,p):sha for p,sha in proof['input_sha256'].items()}
    anchors[str(pointer)]=pointer_sha
    backend._check_anchors()
    for path,sha in anchors.items():
        # The independently checked artifact files are binary, other anchors
        # are bounded JSON. Rehash every input after the final loader checks.
        from scripts.resolve_production_backend import _sha
        if Path(path).resolve(strict=True)!=Path(path) or _sha(Path(path))!=sha:
            raise ValueError('environment publication inputs changed or no longer canonical')
    if any(_directory_stamp(p)!=stamp for p,stamp in directories.items()):
        raise ValueError('environment publication directories changed')
    return {'baseline':copy.deepcopy(observation['readbacks'][0]),'anchors':anchors,
            'directory_stamps':{str(p):stamp for p,stamp in directories.items()},
            'original_capture_status':'unknown','picture_approved':False,'native_mutations':0}


async def quarantine_pending_capture(workspace, plan_path, digest, diagnostic_directory):
    """One attempt, under the host lease, with publication before pair removal.

    Failures before pair removal keep at least the active marker. After both
    removals the already durable, validated publication remains authoritative.
    Existing publications are never overwritten or automatically resumed.
    """
    from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_official_mcp import OfficialMCP, OFFICIAL_BINARY
    from scripts.resolve_production_backend import _sha
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_recovery_environment import inspect_recovery_environment

    workspace,plan_path,diagnostic_directory=map(Path,(workspace,plan_path,diagnostic_directory))
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.parent.parent!=workspace/'work'):
        raise ValueError('quarantine requires a canonical task')
    job=plan_path.parent
    if os.path.lexists(job/PUBLICATION):raise ValueError('environment publication already exists; no replay')
    lock=workspace/'work/.resolve-internal-host.lock'
    fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
                or info.st_mode&0o077 or lock.parent.resolve(strict=True)!=lock.parent):
            raise ValueError('unsafe quarantine host lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if os.path.lexists(job/PUBLICATION):raise ValueError('environment publication already exists; no replay')
        proof=verify_pending_recovery_proof(workspace,plan_path,digest,diagnostic_directory)
        binding,_=_stable_read(diagnostic_directory/'binding.json');old=Path(binding['original_journal_directory'])
        active=workspace/'work'/ACTIVE_NATIVE_WRITE;session=workspace/'work'/OFFICIAL_NATIVE_SESSION
        pair={str(p):proof['input_sha256'][str(p)] for p in (active,session)}
        marker_stamps={p:_file_stamp(p) for p in (active,session)}
        owner,_=_stable_read(session);dispatched,_=_stable_read(old/'operation-0005.dispatched.json')
        boot=kernel_boot_observation();_ended_before_boot(dispatched,owner,boot,check_owner=True)
        backend=RecoveredTimelineBackend(workspace,str(plan_path),digest)
        backend._check_anchors();_checked_sources(backend)
        code=client_code_sha256();binary=_sha(OFFICIAL_BINARY)
        _,script,_=compile_production_action('production','snapshot',backend._snapshot_params(),backend.expected_context)
        async with OfficialMCP() as client:
            rows=[await client._fixed_script(script),await client._fixed_script(script)]
        if any(type(r) is not dict or set(r)!={'context','value'} or r['context']!=backend.expected_context for r in rows):
            raise ValueError('quarantine native context differs')
        snapshots=[r['value'] for r in rows]
        observation=inspect_recovery_environment(backend.baseline,snapshots)
        backend._check_scope(snapshots[0]);backend._check_scope(snapshots[1])
        if observation['observed_snapshot_sha256']!=proof['snapshot_sha256']:
            raise ValueError('quarantine current snapshot differs from the verified diagnostic')
        observation.update(readbacks=snapshots,job_id=job.name,plan_sha256=digest,sources_sha256=backend.sources,
            authority_sha256={'active':pair[str(active)],'session':pair[str(session)]})
        backend._check_anchors();_checked_sources(backend)
        if code!=client_code_sha256() or binary!=_sha(OFFICIAL_BINARY) or boot!=kernel_boot_observation():
            raise ValueError('quarantine code, official binary or boot changed during readback')
        for path,sha in proof['input_sha256'].items():
            if _sha(Path(path))!=sha:raise ValueError('quarantine evidence changed during readback')
        _ended_before_boot(dispatched,owner,boot,check_owner=True)
        archive=job/('native-official-post-reboot-quarantine-'+uuid.uuid4().hex);archive.mkdir(mode=0o700)
        for source,name in ((active,'original-active-authority.json'),(session,'original-session-authority.json')):
            _preserve_bytes(source,archive/name,pair[str(source)])
        _event(archive/'binding.json',{'format':'montage-pending-capture-quarantine-1','job_id':job.name,
            'plan_path':str(plan_path),'plan_sha256':digest,'journal_directory':str(archive),
            'original_journal_directory':str(old),'diagnostic_journal_directory':str(diagnostic_directory),
            'original_authority_sha256':pair,'original_capture_status':'unknown',
            'original_attempt_retry_allowed':False,'picture_approved':False})
        publication={'format':'montage-recovery-environment-publication-1','job_id':job.name,
            'plan_path':str(plan_path),'plan_sha256':digest,'quarantine_directory':str(archive),
            'diagnostic_directory':str(diagnostic_directory),'original_journal_directory':str(old),
            'original_authority_sha256':pair,'environment_observation':observation,
            'diagnostic_snapshot_sha256':proof['snapshot_sha256'],'kernel_boot':boot,
            'original_capture_status':'unknown','original_attempt_retry_allowed':False,
            'picture_approved':False,'native_mutations':0}
        _event(job/PUBLICATION,publication)
        validated=validate_environment_publication(workspace,plan_path,digest,retained_authority=True)
        backend._check_anchors();source_stamps=_checked_sources(backend)
        anchor_stamps={}
        for p,sha in validated['anchors'].items():
            stamp=_file_stamp(Path(p))
            if _sha(Path(p))!=sha or _file_stamp(Path(p))!=stamp:
                raise ValueError('quarantine publication changed before authority retirement')
            anchor_stamps[p]=stamp
        if code!=client_code_sha256() or binary!=_sha(OFFICIAL_BINARY) or boot!=kernel_boot_observation():
            raise ValueError('quarantine code, official binary or boot changed before authority retirement')
        _ended_before_boot(dispatched,owner,boot,check_owner=True)
        def check_publication():
            validate_recorded_recovery_environment(backend.baseline,observation)
            if (any(_file_stamp(Path(p))!=stamp for p,stamp in source_stamps.items())
                    or any(_file_stamp(Path(p))!=stamp for p,stamp in anchor_stamps.items())
                    or any(_directory_stamp(Path(p))!=tuple(stamp) for p,stamp in validated['directory_stamps'].items())):
                raise ValueError('quarantine publication or source changed before authority retirement')
        def check_marker(path):
            if (_file_stamp(path)!=marker_stamps[path] or _stable_read(path)[1]!=pair[str(path)]
                    or _file_stamp(path)!=marker_stamps[path]):
                raise ValueError('quarantine original authority changed before retirement')
        check_marker(active);check_marker(session);check_publication()
        # All fallible publication work has completed. If interrupted between
        # removals the active marker still blocks hosts; after both, the fully
        # validated publication and independent archive already exist.
        os.unlink(session);check_marker(active);check_publication();os.unlink(active);_sync(workspace/'work')
        return {'status':'original_capture_quarantined_unknown_environment_published',
            'quarantine_directory':str(archive),'publication_path':str(job/PUBLICATION),
            'snapshot_sha256':hashlib.sha256(canonical(validated['baseline'])).hexdigest(),
            'original_capture_status':'unknown','original_attempt_retry_allowed':False,
            'native_mutations':0,'picture_approved':False,'final_film':False}
    finally:os.close(fd)
