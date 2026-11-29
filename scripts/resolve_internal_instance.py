"""Cross-session advisory lock; never steal a live Resolve host's lock."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import re
import asyncio
import hashlib
import json
import threading
import weakref
from dataclasses import dataclass

ACTIVE_NATIVE_WRITE = '.resolve-active-native-write.json'
OFFICIAL_NATIVE_SESSION = '.resolve-official-native-session.json'
DELIVERY_RETIREMENT_BLOCKER = '.resolve-delivery-retirement-blocker.json'


def native_write_pending(workspace):
    return any(os.path.lexists(Path(workspace) / 'work' / name)
        for name in (ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER))


def pending_missing_sources(workspace):
    """Return an advisory count only for an exactly bound pending task.

    A missing or malformed marker, unsupported plan, permission error, or
    uncertain filesystem state yields None. This never authorizes a write.
    """
    from scripts.resolve_task_backend import _read, _plan, task_backend, OFFICIAL
    workspace = Path(workspace)
    try:
        active = _read(workspace/'work'/ACTIVE_NATIVE_WRITE)
        session = _read(workspace/'work'/OFFICIAL_NATIVE_SESSION)
        job = active.get('job_id'); digest = active.get('plan_sha256')
        if (not isinstance(job,str) or not re.fullmatch(r'openmontage-app-[A-Za-z0-9_-]+',job)
                or session.get('job_id') != job or session.get('plan_sha256') != digest
                or session.get('journal_directory') != active.get('journal_directory')):
            return None
        path, plan = _plan(workspace, str(workspace/'work'/job/'assembly-plan.json'), digest)
        if task_backend(workspace, str(path), digest)['backend'] != OFFICIAL:
            return None
        shots = plan.get('shots')
        if not isinstance(shots,list) or not 1 <= len(shots) <= 15:
            return None
        sources = set()
        for shot in shots:
            source = shot.get('source_path') if isinstance(shot,dict) else None
            if not isinstance(source,str) or not source or not Path(source).is_absolute() or '..' in Path(source).parts:
                return None
            sources.add(source)
        missing = 0
        for source in sources:
            try: os.stat(source)
            except (FileNotFoundError,NotADirectoryError): missing += 1
        if _read(workspace/'work'/ACTIVE_NATIVE_WRITE) != active or _read(workspace/'work'/OFFICIAL_NATIVE_SESSION) != session:
            return None
        return missing
    except (OSError,ValueError,TypeError,KeyError):
        return None


class _LeaseToken:
    __slots__=()
    def __reduce__(self):raise TypeError('native lease capabilities cannot be serialized')


@dataclass(frozen=True)
class _HostState:
    workspace: Path
    workspace_identity: tuple
    work_identity: tuple
    fd: int
    stamp: tuple
    pid: int
    thread: int
    task: object


@dataclass(frozen=True)
class _SessionState:
    host: object
    backend: object
    fd: int
    stamp: tuple
    body: bytes
    binding: bytes
    binding_stamp: tuple
    manager: object
    job_identity: tuple
    journal_identity: tuple
    context: bytes
    job: str
    digest: str
    journal: Path
    purpose: str


_HOST_LEASES={}
_SESSION_LEASES={}
_CLOSING_LEASES={}


def _need(ok,message):
    if not ok:raise ValueError('native lease: '+message)


def _task_identity():
    try:return asyncio.current_task()
    except RuntimeError:return None


def _stamp(info):
    return (info.st_dev,info.st_ino,info.st_mode,info.st_uid,info.st_gid,
            info.st_nlink,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _directory_identity(path):
    info=path.lstat()
    _need(path.resolve(strict=True)==path and stat.S_ISDIR(info.st_mode)
          and info.st_uid==os.getuid() and not info.st_mode&0o022,'unsafe work directory')
    return (info.st_dev,info.st_ino,info.st_mode,info.st_uid,info.st_gid)


def _canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()


def _owned_bytes(path,*,fd=None):
    info=path.lstat()
    _need(path.resolve(strict=True)==path and stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid()
          and info.st_nlink==1 and not info.st_mode&0o022 and 0<info.st_size<=1024**2,
          'unsafe session or binding file')
    own=fd is None
    if own:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        _need(_stamp(os.fstat(fd))==_stamp(info),'file identity changed while opening')
        body=os.pread(fd,info.st_size+1,0)
        _need(len(body)==info.st_size and _stamp(os.fstat(fd))==_stamp(info)
              and _stamp(path.lstat())==_stamp(info),'file changed while reading')
        return body,_stamp(info)
    finally:
        if own:os.close(fd)


def _native_code_identity():
    from scripts.resolve_internal_transport import client_code_sha256
    from scripts.resolve_production_backend import OFFICIAL_BINARY
    path=Path(OFFICIAL_BINARY);before=path.stat()
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        _need(stat.S_ISREG(before.st_mode) and _stamp(os.fstat(fd))==_stamp(before),'official binary identity changed')
        with os.fdopen(fd,'rb',closefd=False) as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
        _need(_stamp(os.fstat(fd))==_stamp(before) and _stamp(path.stat())==_stamp(before),'official binary changed')
    finally:os.close(fd)
    return client_code_sha256(),digest


def _validate_host_lease(token,workspace):
    _need(type(token) is _LeaseToken,'unknown or closed host lease')
    state=_HOST_LEASES.get(token)
    _need(state is not None,'unknown or closed host lease')
    root=Path(workspace)
    _need(root==state.workspace and root.resolve(strict=True)==root
          and state.pid==os.getpid() and state.thread==threading.get_ident()
          and state.task is _task_identity(),
          'host lease belongs to a different process, thread, task or workspace')
    _need(_directory_identity(root)==state.workspace_identity,'workspace directory identity changed')
    _need(_directory_identity(root/'work')==state.work_identity,'work directory identity changed')
    path=root/'work'/'.resolve-internal-host.lock'
    _need(path.resolve(strict=True)==path and _stamp(path.lstat())==state.stamp
          and _stamp(os.fstat(state.fd))==state.stamp,'held lock FD or path identity changed')
    return state


def _bind_native_session(backend):
    from scripts.resolve_production_backend import OfficialProductionBackend
    from scripts.resolve_task_backend import OFFICIAL
    _need(isinstance(backend,OfficialProductionBackend),'native session requires its production backend')
    host=getattr(backend,'_host_lease',None)
    _validate_host_lease(host,backend.workspace)
    _need(not any(v.host is host for registry in (_SESSION_LEASES,_CLOSING_LEASES)
                  for v in registry.values()),'native session already bound or closing')
    journal=Path(backend.directory)
    _need(journal.resolve(strict=True)==journal and journal.parent==backend.job
          and backend.job.parent==Path(backend.workspace)/'work','journal left its task')
    binding=dict(backend.binding)
    client,binary=_native_code_identity()
    _need(binding.get('format') in {'montage-official-production-1','montage-official-timeline-1'}
          and binding.get('backend')==OFFICIAL and binding.get('job_id')==backend.job.name and binding.get('plan_sha256')==backend.digest
          and binding.get('client_code_sha256')==client and binding.get('official_binary_sha256')==binary,
          'native binding code or task identity differs')
    body,binding_stamp=_owned_bytes(journal/'binding.json')
    _need(body==_canonical(binding),'native binding file differs')
    session=Path(backend.workspace)/'work'/OFFICIAL_NATIVE_SESSION
    fd=os.open(session,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        raw,stamp=_owned_bytes(session,fd=fd)
        expected={'format':'montage-official-native-session-1','job_id':backend.job.name,
                  'plan_sha256':backend.digest,'journal_directory':str(journal),'owner_pid':os.getpid()}
        _need(raw==_canonical(expected),'native session body differs')
        token=_LeaseToken()
        _SESSION_LEASES[token]=_SessionState(host,weakref.ref(backend),fd,stamp,raw,body,binding_stamp,backend.lease,
            _directory_identity(backend.job),_directory_identity(journal),_canonical(getattr(backend,'expected_context',None)),backend.job.name,backend.digest,
            journal,binding.get('purpose','assemble'))
        backend._native_lease=token
        return token
    except BaseException:
        os.close(fd);raise


def _validate_native_lease(token,workspace,job,digest,*,journal=None,purpose=None,context=None):
    _need(type(token) is _LeaseToken,'unknown or closed native session capability')
    state=_SESSION_LEASES.get(token)
    _need(state is not None,'unknown or closed native session capability')
    _validate_host_lease(state.host,workspace)
    backend=state.backend()
    _need(backend is not None and getattr(backend,'_native_lease',None) is token
          and getattr(backend,'_host_lease',None) is state.host and backend.lease is state.manager
          and backend.unknown is False,'native session is not the live owning backend')
    _need(state.job==job and state.digest==digest and backend.job.name==job and backend.digest==digest
          and Path(backend.directory)==state.journal and backend.workspace==Path(workspace)
          and (journal is None or Path(journal)==state.journal)
          and (purpose is None or purpose==state.purpose),'native session task, journal or purpose differs')
    expected=backend.expected_context
    _need(isinstance(expected,dict) and set(expected)=={'project_id','timeline_id'}
          and all(isinstance(v,str) and v for v in expected.values()),'native session has no exact context')
    _need(state.context!=b'null' and _canonical(expected)==state.context
          and _canonical(backend.context)==state.context
          and (context is None or _canonical(context)==state.context),'native session context differs')
    work=Path(workspace)/'work'
    _need(not any(os.path.lexists(work/name) for name in (ACTIVE_NATIVE_WRITE,DELIVERY_RETIREMENT_BLOCKER))
          and not list(state.journal.glob('*.unknown.json')),'native operation is active, blocked or unknown')
    raw,stamp=_owned_bytes(work/OFFICIAL_NATIVE_SESSION,fd=state.fd)
    _need(raw==state.body and stamp==state.stamp,'native session file was replaced or changed')
    binding,binding_stamp=_owned_bytes(state.journal/'binding.json')
    _need(binding==state.binding==_canonical(backend.binding) and binding_stamp==state.binding_stamp,
          'native binding changed')
    client,binary=_native_code_identity()
    _need(backend.binding['client_code_sha256']==client and backend.binding['official_binary_sha256']==binary,
          'executing native code identity changed')
    _validate_host_lease(state.host,workspace)
    _need(_directory_identity(backend.job)==state.job_identity
          and _directory_identity(state.journal)==state.journal_identity,'native task or journal directory changed')
    _need(_owned_bytes(work/OFFICIAL_NATIVE_SESSION,fd=state.fd)==(state.body,state.stamp)
          and _owned_bytes(state.journal/'binding.json')==(state.binding,state.binding_stamp),
          'native session or binding changed before capability check completed')
    _need(backend.unknown is False and getattr(backend,'_native_lease',None) is token
          and getattr(backend,'_host_lease',None) is state.host and backend.lease is state.manager
          and backend.job.name==state.job and backend.digest==state.digest
          and _canonical(backend.expected_context)==state.context and _canonical(backend.context)==state.context
          and not any(os.path.lexists(work/name) for name in (ACTIVE_NATIVE_WRITE,DELIVERY_RETIREMENT_BLOCKER))
          and not any(state.journal.glob('*.unknown.json')),
          'native owner or operation changed during capability validation')
    return state


def _begin_native_close(backend):
    token=getattr(backend,'_native_lease',None)
    state=_SESSION_LEASES.get(token) if type(token) is _LeaseToken else None
    backend._native_lease=None
    if state is None or state.backend() is not backend:return None
    _SESSION_LEASES.pop(token)
    closing=_LeaseToken();_CLOSING_LEASES[closing]=state
    return closing


def _check_closing_native_session(token,backend,*,retired=False):
    state=_CLOSING_LEASES.get(token)
    _need(state is not None and state.backend() is backend,'closing authority has no exact owner')
    _validate_host_lease(state.host,backend.workspace)
    _need(backend.lease is state.manager and backend.job.name==state.job and backend.digest==state.digest
          and Path(backend.directory)==state.journal
          and _directory_identity(backend.job)==state.job_identity
          and _directory_identity(state.journal)==state.journal_identity,'closing authority changed owner or directory')
    path=state.journal/'retired-authority.json' if retired else Path(backend.workspace)/'work'/OFFICIAL_NATIVE_SESSION
    try:
        body,stamp=_owned_bytes(path,fd=state.fd)
        binding,binding_stamp=_owned_bytes(state.journal/'binding.json')
        _need(body==state.body and (stamp[:7]==state.stamp[:7] if retired else stamp==state.stamp)
              and binding==state.binding==_canonical(backend.binding) and binding_stamp==state.binding_stamp,
              'official execution authority changed during operation')
    except (OSError,ValueError) as error:
        raise ValueError('official execution authority changed during operation') from error


def _closing_native_evidence(token,backend):
    _check_closing_native_session(token,backend)
    state=_CLOSING_LEASES[token]
    return {'format':'montage-native-session-retirement-1','purpose':'native_session_retirement',
        'job_id':state.job,'plan_sha256':state.digest,'journal_directory':str(state.journal),
        'session_sha256':hashlib.sha256(state.body).hexdigest(),'session_stamp':list(state.stamp),
        'binding_sha256':hashlib.sha256(state.binding).hexdigest(),'automatic_retry_allowed':False}


def _finish_native_close(token):
    state=_CLOSING_LEASES.pop(token,None)
    if state is not None:os.close(state.fd)


def _close_native_session(backend):
    # Revoke before closing; never retry a possibly already released descriptor.
    closing=_begin_native_close(backend)
    if closing is not None:_finish_native_close(closing)


@contextmanager
def host_instance(workspace):
    root=Path(workspace);path=root/'work'/'.resolve-internal-host.lock'
    _need(root.resolve(strict=True)==root,'workspace is not canonical')
    root_identity=_directory_identity(root)
    work_identity=_directory_identity(path.parent)
    fd=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    token=None
    try:
        info=os.fstat(fd)
        _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid()
              and not info.st_mode&0o077 and info.st_nlink==1,'unsafe internal host lock')
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Resolve 内部会话仍在运行；请先在 Resolve 中停止，不能抢占或重复启动。') from None
        _need(_stamp(path.lstat())==_stamp(info),'lock path changed while acquiring lease')
        if native_write_pending(root):
            raise ValueError('已有原生写入结果待核对；保留现场，不能启动新写入或重放旧任务。')
        token=_LeaseToken()
        _HOST_LEASES[token]=_HostState(root,root_identity,work_identity,fd,_stamp(info),os.getpid(),threading.get_ident(),_task_identity())
        _validate_host_lease(token,root)
        yield token
    finally:
        descriptors=[]
        for registry in (_SESSION_LEASES,_CLOSING_LEASES):
            for cap,state in list(registry.items()):
                if state.host is token:
                    registry.pop(cap);descriptors.append(state.fd)
        if token is not None:_HOST_LEASES.pop(token,None)
        errors=[]
        for descriptor in [*descriptors,fd]:
            try:os.close(descriptor)
            except OSError as error:errors.append(error)
        if errors:raise errors[0]
