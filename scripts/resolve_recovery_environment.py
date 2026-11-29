"""Read-only comparison for the one observed recovered-project cache drift.

This does not load a project, change an accepted baseline, establish grade Body
integrity, authorize a write, retire authority, or make a capture replayable.
"""
from __future__ import annotations

import copy
import hashlib
import os
from pathlib import Path
import stat

from scripts.resolve_backend import canonical

CACHE_KEY = 'perfCacheClipsLocation'
PAGES = {'media','cut','edit','fusion','color','fairlight','deliver'}


def _view(value):
    return (type(value) is dict and set(value)=={'page','timecode'}
            and type(value['page']) is str and value['page'] in PAGES and type(value['timecode']) is str
            and 0<len(value['timecode'])<=64)


def inspect_recovery_environment(baseline, snapshots):
    """Compare two identical, complete readbacks to their sealed baseline.

    Only an empty cache location becoming the user's canonical default local
    CacheClip directory may differ, plus the explicitly observed native view.
    The returned hashes describe supplied observations, never current liveness.
    """
    required={'context','project','rendering','timelines','inventory','structure','settings',
              'inspection','view','source_color','grades','gallery'}
    if (type(baseline) is not dict or set(baseline)!=required
            or type(snapshots) is not list or len(snapshots)!=2
            or any(type(s) is not dict or set(s)!=required for s in snapshots)
            or snapshots[0]!=snapshots[1]):
        raise ValueError('environment comparison requires two identical complete recovered snapshots')
    current=snapshots[0]
    if (baseline['rendering'] is not False or current['rendering'] is not False
            or not _view(baseline['view']) or not _view(current['view'])
            or type(baseline['settings']) is not dict or type(current['settings']) is not dict
            or CACHE_KEY not in baseline['settings'] or CACHE_KEY not in current['settings']):
        raise ValueError('environment view, rendering or cache settings are incomplete')
    before=baseline['settings'][CACHE_KEY]; after=current['settings'][CACHE_KEY]
    allowed=copy.deepcopy(baseline);allowed['view']=copy.deepcopy(current['view'])
    cache_stamp=None
    if before!=after:
        target=Path.home()/'Movies/DaVinci/CacheClip'
        if before!='' or type(after) is not str or after!=str(target) or target.resolve(strict=True)!=target:
            raise ValueError('environment cache difference is outside the observed local default')
        info=target.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid():
            raise ValueError('environment cache directory is not owned by the current user')
        cache_stamp=[info.st_dev,info.st_ino,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_uid]
        allowed['settings'][CACHE_KEY]=after
    if allowed!=current:
        raise ValueError('recovered snapshot differs beyond the explicit cache location and view')
    return {'format':'montage-recovery-environment-observation-1',
        'status':'supplied_readbacks_match_explicit_environment_difference',
        'baseline_sha256':hashlib.sha256(canonical(baseline)).hexdigest(),
        'observed_snapshot_sha256':hashlib.sha256(canonical(current)).hexdigest(),
        'cache_difference':{'before':before,'observed':after,'directory_stamp':cache_stamp},
        'view_difference':{'before':copy.deepcopy(baseline['view']),'observed':copy.deepcopy(current['view'])},
        'native_writes':0,'grade_body_verified':False,'current_live_verified':False,
        'original_attempt_retry_allowed':False,'recovery_authorized':False,'visual_verified':False}


def validate_recorded_recovery_environment(baseline, observation):
    """Validate an as-of observation without freezing cache content timestamps.

    Cache entries can change directory mtime/ctime during normal Resolve use.
    Retain those historical timestamps, checking the same owned directory's
    device, inode, mode and uid instead. This grants no current-live authority.
    """
    if type(observation) is not dict:
        raise ValueError('recorded recovery environment is not an object')
    expected=inspect_recovery_environment(baseline,observation.get('readbacks'))
    recorded=observation.get('cache_difference')
    if type(recorded) is not dict or set(recorded)!=set(expected['cache_difference']):
        raise ValueError('recorded recovery cache evidence differs')
    current_stamp=expected['cache_difference']['directory_stamp']
    recorded_stamp=recorded['directory_stamp']
    if current_stamp is not None:
        if (type(recorded_stamp) is not list or len(recorded_stamp)!=6
                or any(type(v) is not int or v<0 for v in recorded_stamp)
                or any(recorded_stamp[i]!=current_stamp[i] for i in (0,1,4,5))):
            raise ValueError('recorded recovery cache directory identity differs')
        expected['cache_difference']['directory_stamp']=list(recorded_stamp)
    if any(observation.get(k)!=v for k,v in expected.items()):
        raise ValueError('recorded recovery environment evidence differs')
    return expected


async def observe_recovery_environment(workspace, plan_path, digest):
    """Read current recovered state while preserving its pending capture pair.

    This observation route cannot apply a grade, export a file from Resolve,
    switch projects or timelines, retire a marker, or retry the old capture.
    """
    import fcntl
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION
    from scripts.resolve_navigation_verifier import _stable_read
    from scripts.resolve_navigation_binding import _check_sources
    from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
    from scripts.resolve_official_mcp import OfficialMCP
    from scripts.resolve_production_actions import compile_production_action
    from scripts.resolve_internal_transport import client_code_sha256

    workspace, plan_path=Path(workspace),Path(plan_path)
    if (workspace.resolve(strict=True)!=workspace or plan_path.resolve(strict=True)!=plan_path
            or plan_path.parent.parent!=workspace/'work'):
        raise ValueError('recovery observation requires an exact canonical task')
    lock=workspace/'work/.resolve-internal-host.lock'
    fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid()
                or info.st_nlink!=1 or info.st_mode&0o077):
            raise ValueError('unsafe recovery observation lock')
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        active_path=workspace/'work'/ACTIVE_NATIVE_WRITE;session_path=workspace/'work'/OFFICIAL_NATIVE_SESSION
        active,active_sha=_stable_read(active_path);session,session_sha=_stable_read(session_path)
        journal=Path(active.get('journal_directory',''))
        if (active.get('format')!='montage-active-native-write-1'
                or session.get('format')!='montage-official-native-session-1'
                or active.get('operation_id')!='operation-0005'
                or any(v.get('job_id')!=plan_path.parent.name or v.get('plan_sha256')!=digest for v in (active,session))
                or session.get('journal_directory')!=str(journal) or journal.parent!=plan_path.parent
                or journal.resolve(strict=True)!=journal):
            raise ValueError('recovery observation is not bound to the pending capture')
        owner=session.get('owner_pid')
        if type(owner) is not int or owner<=0: raise ValueError('invalid pending capture owner')
        try: os.kill(owner,0)
        except ProcessLookupError: pass
        else: raise ValueError('pending capture owner is still alive')
        backend=RecoveredTimelineBackend(workspace,str(plan_path),digest)
        if active.get('expected_context')!=backend.expected_context:
            raise ValueError('pending capture project or timeline differs')
        backend._check_anchors();_check_sources(backend)
        code_sha=client_code_sha256()
        _,script,_=compile_production_action('production','snapshot',backend._snapshot_params(),backend.expected_context)
        async with OfficialMCP() as client:
            readbacks=[await client._fixed_script(script),await client._fixed_script(script)]
        if any(type(v) is not dict or set(v)!={'value','context'} or v['context']!=backend.expected_context for v in readbacks):
            raise ValueError('recovery observation native context differs')
        snapshots=[v['value'] for v in readbacks]
        result=inspect_recovery_environment(backend.baseline,snapshots)
        backend._check_scope(snapshots[0]);backend._check_scope(snapshots[1])
        backend._check_anchors();_check_sources(backend)
        if (_stable_read(active_path)[1]!=active_sha or _stable_read(session_path)[1]!=session_sha
                or client_code_sha256()!=code_sha):
            raise ValueError('recovery authority or code changed during readback')
        return {**result,'job_id':backend.job.name,'plan_sha256':digest,
            'authority_sha256':{'active':active_sha,'session':session_sha},
            'client_code_sha256':code_sha,'readbacks':snapshots,
            'sources_sha256':dict(backend.sources),'original_authority_preserved':True}
    finally: os.close(fd)
