"""Opaque file-only reads of retained music or an owned navigation basis.

These capabilities cannot dispatch any SDK call or retire native authority.
"""
from contextlib import contextmanager
from dataclasses import dataclass,field
import asyncio
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import weakref

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import _owned_bytes,_stamp,_validate_host_lease


class _FileRead:
    __slots__=('__weakref__',)
    def __reduce__(self):raise TypeError('file evidence capabilities cannot be serialized')


@dataclass
class _State:
    workspace: Path
    job: Path
    digest: str
    purpose: str
    context: object
    pins: dict
    roots: dict
    directories: dict
    pid: int
    thread: int
    task: object
    host: object=None
    journal: object=None
    session: object=None
    base: object=None
    sources: dict=field(default_factory=dict)


@dataclass(frozen=True)
class _ReadInfo:
    purpose: str


_READS=weakref.WeakKeyDictionary()


def _need(ok,message):
    if not ok:raise ValueError('color file read: '+message)


def _task():
    try:return asyncio.current_task()
    except RuntimeError:return None


def _pin(path,sha=None):
    from scripts.resolve_production_backend import _sha
    path=Path(path);before=_stamp(path.lstat())
    _need(path.resolve(strict=True)==path and path.is_file() and not path.is_symlink(),'unsafe evidence path')
    info=path.lstat()
    _need(info.st_uid==os.getuid() and info.st_nlink==1,'unsafe evidence owner or link')
    value=_sha(path)
    _need(_stamp(path.lstat())==before and (sha is None or value==sha),'evidence bytes or identity changed')
    return value,before


def _tree(path):
    path=Path(path);_need(path.resolve(strict=True)==path and path.is_dir(),'unsafe evidence directory')
    entries=[];dirs={str(path):_stamp(path.lstat())}
    for i,p in enumerate(path.rglob('*')):
        _need(i<8192 and p.resolve(strict=True)==p and not p.is_symlink(),'unsafe or oversized evidence inventory')
        entries.append(str(p))
        if p.is_dir():dirs[str(p)]=_stamp(p.lstat())
    return tuple(sorted(entries)),dirs


def _state(workspace,job,digest,purpose,context,pins,roots,host=None,journal=None):
    inventories={};dirs={}
    for root in roots:
        found,ds=_tree(root);inventories[str(root)]=found;dirs.update(ds)
    s=_State(workspace,job,digest,purpose,canonical(context),pins,inventories,dirs,
                  os.getpid(),threading.get_ident(),_task(),host,journal)
    s.base={str(p):_stamp(p.lstat())[:5] for p in (workspace,workspace/'work',job)}
    return s


def validate_file_read(token,workspace,job,digest,*,context=None):
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    _need(type(token) is _FileRead and token in _READS,'unknown or closed file capability')
    s=_READS[token]
    for name,identity in s.base.items():
        path=Path(name)
        _need(path.resolve(strict=True)==path and _stamp(path.lstat())[:5]==identity,'workspace or task directory changed')
    _need(s.workspace==Path(workspace) and s.job.name==job and s.digest==digest
          and s.pid==os.getpid() and s.thread==threading.get_ident() and s.task is _task(),
          'capability crossed its task, process, thread or job')
    _need(context is None or canonical(context)==s.context,'capability context changed')
    work=s.workspace/'work'
    _need(not os.path.lexists(work/DELIVERY_RETIREMENT_BLOCKER) or
          (s.purpose=='inspect_retained_delivery' and str(work/DELIVERY_RETIREMENT_BLOCKER) in s.pins),
          'native retirement is blocked')
    if s.purpose=='inspect_navigation_basis':
        _validate_host_lease(s.host,s.workspace)
        _need(not os.path.lexists(work/ACTIVE_NATIVE_WRITE),'navigation operation is active')
        raw,stamp=_owned_bytes(work/OFFICIAL_NATIVE_SESSION)
        from scripts.resolve_official_mcp import decode_json
        body=decode_json(raw)
        _need(body=={'format':'montage-official-native-session-1','job_id':job,'plan_sha256':digest,
             'journal_directory':str(s.journal),'owner_pid':os.getpid()},'navigation session is not its owner')
        if s.session is None:s.session=(raw,stamp)
        _need(s.session==(raw,stamp),'navigation session was replaced or changed')
    else:
        # A retained pair must be precisely the pinned old pair. Archived
        # callers may never borrow a different current native session.
        for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION):
            p=work/name
            _need(str(p) in s.pins or not os.path.lexists(p),'foreign native authority appeared')
    for name,stamp in s.sources.items():
        path=Path(name)
        _need(path.resolve(strict=True)==path and _stamp(path.lstat())==stamp,'navigation source identity changed')
    for name,(sha,stamp) in s.pins.items():
        _need(_pin(Path(name),sha)==(sha,stamp),'pinned evidence changed')
    for root,entries in s.roots.items():
        actual,_=_tree(Path(root));_need(actual==entries,'retained evidence inventory changed')
    for name,stamp in s.directories.items():
        _need(_stamp(Path(name).lstat())==stamp,'retained evidence directory changed')
    # Final cheap sweep after all hashes and inventory scans.
    for name,(_,stamp) in s.pins.items():
        _need(_stamp(Path(name).lstat())==stamp,'evidence changed at read boundary')
    for name,stamp in s.sources.items():
        _need(_stamp(Path(name).lstat())==stamp,'source changed at read boundary')
    if s.purpose=='inspect_navigation_basis':
        _validate_host_lease(s.host,s.workspace)
        _need(_owned_bytes(work/OFFICIAL_NATIVE_SESSION)==s.session,'navigation session changed at read boundary')
    for name,stamp in s.directories.items():
        _need(_stamp(Path(name).lstat())==stamp,'closed directory changed at final read boundary')
    for name,identity in s.base.items():
        _need(_stamp(Path(name).lstat())[:5]==identity,'directory changed at read boundary')
    return _ReadInfo(s.purpose)


@contextmanager
def retained_music_read(workspace,job,digest,authority_directory=None):
    from scripts.resolve_task_backend import _plan,task_backend,OFFICIAL,PIN
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION
    from scripts.resolve_official_mcp import decode_json
    workspace,job=Path(workspace),Path(job)
    _need(workspace.resolve(strict=True)==workspace and job.resolve(strict=True)==job
          and job.parent==workspace/'work','music evidence requires its canonical job')
    plan=job/'assembly-plan.json';_plan(workspace,str(plan),digest)
    _need(task_backend(workspace,str(plan),digest)['backend']==OFFICIAL,'music evidence is not official')
    claim=decode_json(_owned_bytes(job/'music-native-attempt.json')[0]);journal=Path(claim.get('journal_directory',''))
    _need(claim.get('job_id')==job.name and claim.get('plan_sha256')==digest
          and claim.get('automatic_retry_allowed') is False and journal.parent==job
          and re.fullmatch(r'native-official-recovered-music-[0-9a-f]{32}',journal.name),'music claim is not bound')
    close=decode_json(_owned_bytes(journal/'unknown-client-close.json')[0])
    where=Path(authority_directory) if authority_directory is not None else workspace/'work'
    if authority_directory is not None:
        _need(where.name=='authority' and where.parent.parent==job
              and re.fullmatch(r'native-official-music-reconciliation-[0-9a-f]{32}',where.parent.name),
              'music archive left its task')
    a=where/('original-active-authority.json' if authority_directory is not None else ACTIVE_NATIVE_WRITE)
    b=where/('original-session-authority.json' if authority_directory is not None else OFFICIAL_NATIVE_SESSION)
    active=decode_json(_owned_bytes(a)[0]);session=decode_json(_owned_bytes(b)[0])
    context=active.get('expected_context')
    _need(active=={'format':'montage-active-native-write-1','backend':OFFICIAL,'job_id':job.name,
        'plan_sha256':digest,'operation_id':'operation-0006','journal_directory':str(journal),'expected_context':context}
        and isinstance(context,dict) and set(context)=={'project_id','timeline_id'}
        and all(isinstance(v,str) and v for v in context.values())
        and session.get('job_id')==job.name and session.get('plan_sha256')==digest
        and session.get('journal_directory')==str(journal),'music authority identifies another task')
    _need(close.get('job_id')==job.name and close.get('plan_sha256')==digest
          and close.get('journal_directory')==str(journal) and close.get('operation_outcome')=='unknown'
          and close.get('client',{}).get('client_close_completed') is True
          and close.get('client',{}).get('parent_exit_observed') is True,'music client is not closed')
    binding=decode_json(_owned_bytes(journal/'binding.json')[0])
    prepared=decode_json(_owned_bytes(journal/'operation-0006.prepared.json')[0])
    dispatched=decode_json(_owned_bytes(journal/'operation-0006.dispatched.json')[0])
    observed=decode_json(_owned_bytes(journal/'operation-0006.observed.json')[0])
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_music_reconciliation import AUDITED_BINARY,inspect_acknowledged_append
    from scripts.resolve_production_actions import compile_production_action
    _need(binding.get('client_code_sha256') in {client_code_sha256(),'f3e5a41f5bc936607ef359593707bc52e6818b657b37d8fe6b66a8785a58042e'}
          and binding.get('official_binary_sha256')==AUDITED_BINARY
          and prepared.get('job_id')==job.name and prepared.get('plan_sha256')==digest
          and prepared.get('expected_context')==context
          and all(prepared.get(k)==v for k,v in binding.items())
          and {k:v for k,v in dispatched.items() if k!='dispatched_at'}==prepared,
          'retained append runtime or dispatch is unaudited')
    _,_,template=compile_production_action('timeline','music_append_soundtrack',prepared['params'],context,
        preflight=prepared['preflight'])
    _need(prepared.get('template_sha256')==template,'retained append template differs')
    params=prepared['params']
    inspect_acknowledged_append(prepared,observed,track_index=params['track_index'],media_id=params['clip_id'],
        soundtrack_path=params['path'],restored_view=True)
    pins={str(p):_pin(p) for p in (plan,job/PIN,job/'resolve-receipt.json',job/'music-native-attempt.json',
        journal/'binding.json',journal/'unknown-client-close.json',journal/'operation-0006.unknown.json',
        journal/'operation-0006.prepared.json',journal/'operation-0006.dispatched.json',journal/'operation-0006.observed.json',a,b)}
    if authority_directory is not None:
        # Publication copies the old pair before retiring it. Only that exact
        # pair, pinned by its already-durable intent, may coexist with archive.
        present=[workspace/'work'/name for name in (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION)
                 if os.path.lexists(workspace/'work'/name)]
        if present:
            from scripts.resolve_pending_quarantine import _file_stamp
            intent_path=job/'music-reconciliation-intent.json'
            intent=decode_json(_owned_bytes(intent_path)[0])
            _need(intent.get('job_id')==job.name and intent.get('plan_sha256')==digest
                  and intent.get('journal_directory')==str(where.parent)
                  and intent.get('original_claim_sha256')==pins[str(job/'music-native-attempt.json')][0],
                  'coexisting authority lacks its exact retirement intent')
            pins[str(intent_path)]=_pin(intent_path)
            for key,name,target in (('active',ACTIVE_NATIVE_WRITE,a),('session',OFFICIAL_NATIVE_SESSION,b)):
                current=workspace/'work'/name
                if current in present:
                    _need(list(_file_stamp(current))==intent.get('authority_stamps',{}).get(key)
                          and intent.get('authority_sha256',{}).get(key)==pins[str(target)][0],
                          'coexisting authority is not the retained original')
                    pins[str(current)]=_pin(current,pins[str(target)][0])
    _need(pins[str(a)][0]==close.get('active_authority_sha256') and pins[str(b)][0]==close.get('session_authority_sha256'),
          'music authority differs from its closed client')
    token=_FileRead();_READS[token]=_state(workspace,job,digest,'inspect_retained_music',context,pins,
        [journal,where] if authority_directory is not None else [journal])
    try:
        validate_file_read(token,workspace,job.name,digest)
        yield token
        validate_file_read(token,workspace,job.name,digest)
    finally:_READS.pop(token,None)


@contextmanager
def navigation_basis_read(workspace,job,digest,journal,proof,host):
    from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
    _need(isinstance(proof,RecoveredTimelineBackend),'navigation needs a fully bound color adapter')
    _validate_host_lease(host,workspace)
    _need(proof.job==Path(job) and proof.digest==digest,'navigation basis identifies another job')
    proof._check_anchors()
    pins={str(p):_pin(Path(p),sha) for p,sha in proof.anchors.items()}
    from scripts.resolve_navigation_binding import _check_sources
    sources={str(p):_stamp(Path(p).lstat()) for p in proof.sources}
    _check_sources(proof)
    _need(all(_stamp(Path(p).lstat())==stamp for p,stamp in sources.items()),'navigation source changed while binding')
    roots=set()
    for name in proof.anchors:
        for parent in Path(name).parents:
            if re.fullmatch(r'native-official-[a-z-]+-[0-9a-f]{32}',parent.name):roots.add(parent);break
    token=_FileRead();_READS[token]=_state(Path(workspace),Path(job),digest,'inspect_navigation_basis',
        proof.expected_context,pins,roots,host,Path(journal))
    _READS[token].sources=sources
    try:yield token
    finally:_READS.pop(token,None)

@contextmanager
def retained_delivery_read(workspace,job,digest,authority_directory=None):
    """Exact audited unknown-start prefix; file reads only, never a native lease."""
    from scripts.resolve_completed_delivery import prefix,INTENT,need
    from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER
    workspace,job=Path(workspace),Path(job)
    proof=prefix(workspace,job/'assembly-plan.json',digest,archive=authority_directory)
    pins={name:_pin(Path(name),sha) for name,sha in proof['evidence'].anchors.items()}
    blocker=workspace/'work'/DELIVERY_RETIREMENT_BLOCKER
    if authority_directory is not None:
        from scripts.resolve_delivery_restart import _blocker_value,_marker_matches
        intent_path=job/INTENT;intent=__import__('scripts.resolve_official_mcp',fromlist=['decode_json']).decode_json(_owned_bytes(intent_path)[0])
        need(Path(intent['journal_directory'])==Path(authority_directory).parent and intent['job_id']==job.name
             and intent['plan_sha256']==digest,'archive intent identifies another task')
        pins[str(intent_path)]=_pin(intent_path)
        for key,name in [('active',ACTIVE_NATIVE_WRITE),('session',OFFICIAL_NATIVE_SESSION)]:
            source=workspace/'work'/name
            need(intent['authority_sha256'][key]==pins[str(proof['authority'][key])][0],'archive differs from original authority')
            if os.path.lexists(source):
                need(_marker_matches(source,intent,key),'coexisting authority changed');pins[str(source)]=_pin(source)
        if os.path.lexists(blocker):
            value=__import__('scripts.resolve_official_mcp',fromlist=['decode_json']).decode_json(_owned_bytes(blocker)[0])
            need(value==_blocker_value(intent),'foreign retirement blocker');pins[str(blocker)]=_pin(blocker)
    else:need(not os.path.lexists(blocker),'native retirement already blocked')
    token=_FileRead();_READS[token]=_state(workspace,job,digest,'inspect_retained_delivery',proof['context'],pins,[proof['journal'],job/'native-official-delivery'])
    try:
        validate_file_read(token,workspace,job.name,digest);yield token
        validate_file_read(token,workspace,job.name,digest)
    finally:_READS.pop(token,None)
