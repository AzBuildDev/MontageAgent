"""One-use, held-session publication of an exact owned frame capture.

The file exchange preserves the displaced inode, including a raced foreign
file. A failed publication keeps the native session pending; it never retries.
"""
from dataclasses import dataclass, replace
import copy
import ctypes
import hashlib
import os
import re
from pathlib import Path
import stat
import sys
import weakref

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import _validate_native_lease,_stamp,_owned_bytes
from scripts.resolve_official_mcp import decode_json


class _Ticket:
    __slots__=('__weakref__',)
    def __reduce__(self):raise TypeError('capture publication tickets cannot be serialized')


@dataclass(frozen=True)
class _Publication:
    owner: object
    lease: object
    result: bytes
    pointer: bytes
    receipt_path: Path
    pointer_path: Path
    old_receipt: tuple
    old_pointer: object
    anchors: dict
    owner_anchors: dict
    stamps: dict
    sources: dict
    directories: dict
    prepared: tuple
    owned_prepared: object
    native_entries: tuple
    sequence: int
    preview_entries: tuple
    preview_identity: tuple
    published_receipt: object
    published_pointer: object


_TICKETS=weakref.WeakKeyDictionary()


def _need(ok,message):
    if not ok:raise ValueError('owned capture: '+message)


def is_owned_capture_guard(guard):
    from scripts.resolve_recovered_timeline_backend import RecoveredCaptureBackend
    return (isinstance(getattr(guard,'__self__',None),RecoveredCaptureBackend)
            and getattr(guard,'__func__',None) is RecoveredCaptureBackend.before_capture_publish)


def _owner(state):
    owner=state.owner()
    _need(owner is not None,'publication owner expired')
    cap=_validate_native_lease(state.lease,owner.workspace,owner.job.name,owner.digest,
        journal=owner.directory,purpose='capture_picture',context=owner.expected_context)
    _need(cap.backend() is owner,'publication belongs to another backend')
    return owner


def _file(path,expected):
    path=Path(path);before=path.lstat()
    _need(path.resolve(strict=True)==path and stat.S_ISREG(before.st_mode)
          and before.st_uid==os.getuid() and before.st_nlink==1
          and (not before.st_mode&0o022 or path.suffix.lower() in {'.drp','.drx','.png','.fcpxml'}),
          'unsafe immutable evidence')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        _need(_stamp(os.fstat(fd))==_stamp(before),'evidence changed while opening')
        with os.fdopen(fd,'rb',closefd=False) as stream:sha=hashlib.file_digest(stream,'sha256').hexdigest()
        _need(sha==expected and _stamp(os.fstat(fd))==_stamp(before)
              and _stamp(path.lstat())==_stamp(before),'immutable evidence changed')
    finally:os.close(fd)
    return _stamp(before)


def _native_package_path(path):
    path=Path(path);parent=path.parent
    return (parent.name=='live-source-clock-evidence' and parent.resolve(strict=True)==parent
            and parent.stat().st_uid==os.getuid() and not parent.stat().st_mode&0o022
            and re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',path.name) is not None)


def _directory(path,*,native_package=False):
    path=Path(path);info=path.lstat()
    _need(not native_package or _native_package_path(path),'native package left its verified export namespace')
    _need(path.resolve(strict=True)==path and stat.S_ISDIR(info.st_mode)
          and info.st_uid==os.getuid() and (native_package or not info.st_mode&0o022),'unsafe evidence directory')
    return _stamp(info)


def _inventory(root):
    names=[]
    for index,path in enumerate(root.rglob('*')):
        _need(index<1024 and not path.is_symlink() and path.resolve(strict=True)==path,
              'unsafe or oversized publication inventory')
        names.append(str(path))
    return tuple(sorted(names))


def _completed_native_exports(owner):
    """Read only exact clock outputs pinned by the validated parent publication."""
    binding=getattr(owner,'color_binding',{})
    if binding.get('format')!='montage-completed-color-child-binding-1':return {}
    from scripts.resolve_recovered_timeline_backend import RecoveredTimelineBackend
    _need(isinstance(owner,RecoveredTimelineBackend)
          and binding.get('job_id')==owner.job.name and binding.get('plan_sha256')==owner.digest
          and binding.get('context')==owner.expected_context,'foreign completed color clock binding')
    return completed_native_exports(owner.job,owner.digest,owner.expected_context,binding)


def completed_native_exports(job,digest,context,binding):
    """File-only verification of an already validated parent publication binding.

    This shared reader grants no backend/native capability and does not rebuild
    child lineage (which calls it while validating a newer capture).
    """
    from scripts.resolve_color_child_binding import _Files
    job=Path(job)
    _need(binding.get("format")=="montage-completed-color-child-binding-1"
          and binding.get("job_id")==job.name and binding.get("plan_sha256")==digest
          and binding.get("context")==context,"foreign completed color clock binding")
    parent=job.parent/str(binding.get('parent_job_id',''))
    publication=Path(binding.get('publication_journal',''))
    journals=[Path(name) for name in binding.get('clock_journals',[str(publication)])]
    _need(parent.parent==job.parent and parent!=job
          and re.fullmatch(r'openmontage-app-[0-9a-f]{32}',parent.name)
          and 1<=len(journals)<=3 and len(set(journals))==len(journals) and journals[0]==publication
          and all(journal.parent==parent and re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',journal.name)
                  for journal in journals),
          'foreign completed color publication journal')
    _directory(parent)
    anchors=binding['anchors'];stamps=binding['file_stamps'];directories=binding['directory_stamps']
    root=job/'live-source-clock-evidence';exports={}
    records=[]
    for journal in journals:
        _directory(journal)
        entries=sorted(journal.glob('operation-*.verified.json'))
        _need(len(entries)<=512,'completed color clock inventory exceeds bound')
        records.extend(entries)
    for path in records:
        _need(str(path) in anchors and str(path) in stamps,'unbound completed color operation')
        _file(path,anchors[str(path)])
        _need(_Files.stamp(path.lstat())==tuple(stamps[str(path)]),'completed color operation replaced')
        record=decode_json(_owned_bytes(path)[0]);artifact=record.get('artifact') or {}
        if (record.get('tool'),record.get('action'))!=('timeline','export'):continue
        target=Path(artifact.get('path',''))
        if not target.is_relative_to(root):continue
        _need(record.get('status')=='verified' and record.get('job_id')==parent.name
              and record.get('plan_sha256')==digest and record.get('expected_context')==context
              and artifact.get('format')=='fcpxml' and str(target) in anchors
              and anchors[str(target)]==artifact.get('sha256'),'foreign completed color clock export')
        _file(target,artifact['sha256'])
        _need(str(target) in stamps and _Files.stamp(target.lstat())==tuple(stamps[str(target)]),
              'completed color clock file replaced')
        if target.name=='Info.fcpxml':
            package=target.parent
            _need(_native_package_path(package) and set(p.name for p in package.iterdir())=={'Info.fcpxml'}
                  and (str(package) not in directories
                       or _Files.stamp(package.lstat())==tuple(directories[str(package)])),
                  'completed color clock package changed')
        exports[str(target)]=artifact['sha256']
    return exports


def known_native_exports(owner):
    root=owner.job/'live-source-clock-evidence';exports=_completed_native_exports(owner)
    journals=list(owner.job.glob('native-official-*'))
    _need(len(journals)<=128,'native journal inventory exceeds bound')
    for journal in journals:
        if not journal.is_dir() or journal.is_symlink():continue
        for index,record_path in enumerate(journal.glob('operation-*.verified.json')):
            _need(index<512,'native export operation inventory exceeds bound')
            record=decode_json(_owned_bytes(record_path)[0]);artifact=record.get('artifact') or {}
            if (record.get('tool'),record.get('action'))!=('timeline','export'):continue
            path=Path(artifact.get('path',''))
            if not path.is_relative_to(root):continue
            _need(record.get('status')=='verified' and record.get('job_id')==owner.job.name
                  and record.get('plan_sha256')==owner.digest and record.get('expected_context')==owner.expected_context
                  and artifact.get('format')=='fcpxml','foreign native clock export record')
            sha=artifact.get('sha256');_file(path,sha)
            if path.name=='Info.fcpxml':
                _need(_native_package_path(path.parent) and set(p.name for p in path.parent.iterdir())=={'Info.fcpxml'},
                      'native XML package has foreign members')
            exports[str(path)]=sha
    return exports


def capture_origin(owner):
    """Freeze previous cache entries before this backend enters the native lease."""
    from scripts.resolve_production_backend import _sha
    pointer=owner.job/'preview-current.json'
    previous=_owned_bytes(pointer) if os.path.lexists(pointer) else None
    if previous is not None:
        value=decode_json(previous[0])
        _need(value.get('job_id')==owner.job.name and value.get('plan_sha256')==owner.digest,
              'previous pointer belongs to another task')
        expected=owner.anchors.get(str(pointer))
        _need(expected is None or hashlib.sha256(previous[0]).hexdigest()==expected,
              'previous pointer differs from bound lineage')
    root=owner.job/'live-source-clock-evidence';files={};directories={};entries=set()
    native=known_native_exports(owner)
    if os.path.lexists(root):
        directories[str(root)]=_directory(root)
        for index,path in enumerate(root.rglob('*')):
            _need(index<1024 and not path.is_symlink(),'unsafe or oversized old clock cache')
            entries.add(str(path))
            if path.is_dir():directories[str(path)]=_directory(path,native_package=str(path/'Info.fcpxml') in native)
            else:
                sha=_sha(path);files[str(path)]=(sha,_file(path,sha))
    sources={}
    for name in owner.sources:
        path=Path(name);info=path.lstat()
        _need(path.resolve(strict=True)==path and stat.S_ISREG(info.st_mode) and info.st_nlink==1,'unsafe source media')
        sources[name]=_stamp(info)
    return {'pointer':previous,'files':files,'directories':directories,'entries':entries,'sources':sources}


def _clock_directories(owner):
    """Only three new verified native XML exports may extend the old cache."""
    origin=owner._capture_origin;root=owner.job/'live-source-clock-evidence'
    expected={Path(p) for p in origin['entries']};exports=set()
    for name,(sha,stamp) in origin['files'].items():
        _need(_file(Path(name),sha)==stamp,'old clock cache changed')
    for index in range(1,owner.sequence+1):
        record=decode_json(_owned_bytes(owner.directory/f'operation-{index:04d}.verified.json')[0])
        if (record.get('tool'),record.get('action'))!=('timeline','export'):continue
        artifact=record.get('artifact',{});path=Path(artifact.get('path',''))
        _need(record.get('status')=='verified' and record.get('job_id')==owner.job.name
              and record.get('plan_sha256')==owner.digest and record.get('expected_context')==owner.expected_context
              and artifact.get('format')=='fcpxml' and path.is_relative_to(root)
              and str(path) not in origin['entries'] and path not in exports,'foreign or reused clock export')
        _file(path,artifact['sha256']);expected.add(path);exports.add(path)
        for parent in path.parents:
            if parent==root:break
            _need(parent.is_relative_to(root),'clock export escaped root');expected.add(parent)
    _need(len(exports)==3,'capture needs exactly three verified clock exports')
    actual=set()
    for index,path in enumerate(root.rglob('*')):
        _need(index<1024,'clock directory inventory exceeds bound');actual.add(path)
    _need(actual==expected,'clock directory inventory differs from owned exports')
    directories={str(root):_directory(root)}
    for path in actual:
        _need(not path.is_symlink(),'linked clock evidence')
        if path.is_dir():directories[str(path)]=_directory(path,native_package=str(path/'Info.fcpxml') in {str(p) for p in exports}|set(origin['files']))
    for name,old in origin['directories'].items():
        now=_directory(Path(name),native_package=str(Path(name)/'Info.fcpxml') in origin['files'] and _native_package_path(Path(name)))
        _need(now[:5]==old[:5] if Path(name)==root else now==old,'original clock directory changed')
    for name,old in getattr(owner,'color_binding',{}).get('directory_stamps',{}).items():
        path=Path(name);now=_directory(path,native_package=str(path/'Info.fcpxml') in origin['files'] and _native_package_path(path))
        if path==root:
            _need((now[0],now[1],now[2],now[3])==(old[0],old[1],old[5],old[7]),
                  'original clock directory identity changed')
        else:
            from scripts.resolve_color_child_binding import _Files
            _need(_Files.stamp(path.lstat())==tuple(old),'historical capture directory changed')
        directories[name]=now
    return directories


def prepare_owned_capture(owner,result,proposed):
    """Freeze exact publisher output only after the backend's grade/frame guard."""
    from scripts.resolve_production_backend import _event
    cap=getattr(owner,'_native_lease',None)
    state=_validate_native_lease(cap,owner.workspace,owner.job.name,owner.digest,
        journal=owner.directory,purpose='capture_picture',context=owner.expected_context)
    _need(state.backend() is owner and getattr(owner,'_owned_capture_commit',None) is None,
          'wrong or already published owner')
    owner._check_fresh_grade();owner._check_anchors()
    prepared=owner.directory/'capture-publication.prepared.json'
    prepared_pin=_owned_bytes(prepared)
    _need('receipt_path' not in result
          and hashlib.sha256(canonical(result)).hexdigest()==owner.capture_publication.get('result_sha256')
          and decode_json(prepared_pin[0])==owner.capture_publication
          and owner.capture_publication.get('picture_approved') is False
          and owner._bound_frames(result)==owner.capture_publication['frame_sha256'],
          'native capture preparation changed')
    receipt=owner.capture_output.parent/'operation.json';pointer=owner.job/'preview-current.json'
    _need(receipt.parent.parent==owner.job and receipt.resolve(strict=True)==receipt,
          'capture receipt left its owned output')
    old_receipt=_owned_bytes(receipt);started=decode_json(old_receipt[0])
    _need(started.get('status')=='started' and started.get('job_id')==owner.job.name
          and started.get('plan_sha256')==owner.digest,'capture receipt is not its owned initial file')
    old_pointer=_owned_bytes(pointer) if os.path.lexists(pointer) else None
    _need(old_pointer==owner._capture_origin['pointer'],'previous pointer changed during native capture')
    old=decode_json(old_pointer[0]) if old_pointer is not None else {}
    full={**copy.deepcopy(result),'receipt_path':str(receipt)}
    expected={**full,'frames':full['frames'],'frame_capture_receipt':full['frame_capture_receipt'],
              'picture_preview':full.get('picture_preview') or old.get('picture_preview') or owner.receipt.get('picture_preview')}
    _need(canonical(proposed)==canonical(expected),'publisher proposal differs from exact capture and fallback fields')
    owner_anchors=copy.deepcopy(owner.anchors)
    anchors=copy.deepcopy(owner_anchors)
    from scripts.resolve_production_backend import _sha
    for root in (owner.directory,receipt.parent):
        for name in _inventory(root):
            path=Path(name)
            if path.is_file() and path not in (receipt,pointer):anchors[name]=_sha(path)
    for index in range(1,owner.sequence+1):
        record=decode_json(_owned_bytes(owner.directory/f'operation-{index:04d}.verified.json')[0])
        if (record.get('tool'),record.get('action'))==('timeline','export'):
            artifact=record['artifact'];anchors[artifact['path']]=artifact['sha256']
    if str(pointer) in anchors:
        _need(old_pointer is not None and hashlib.sha256(old_pointer[0]).hexdigest()==anchors[str(pointer)],
              'original pointer differs from its lineage anchor')
    stamps={p:_file(Path(p),sha) for p,sha in anchors.items() if p!=str(pointer)}
    if expected.get('picture_preview'):
        movie=Path(expected['picture_preview'])
        _need(movie.is_relative_to(owner.job),'preview fallback left its task')
        body_stat=movie.lstat();_need(stat.S_ISREG(body_stat.st_mode) and movie.resolve(strict=True)==movie,'invalid preview fallback')
        from scripts.resolve_production_backend import _sha
        sha=_sha(movie);anchors[str(movie)]=sha;stamps[str(movie)]=_file(movie,sha)
    sources=copy.deepcopy(owner._capture_origin['sources'])
    _need(all(_stamp(Path(p).lstat())==stamp for p,stamp in sources.items()),'source changed during capture')
    directories=_clock_directories(owner)
    directories[str(owner.capture_output)]=_directory(owner.capture_output)
    ticket=_Ticket()
    frozen=_Publication(weakref.ref(owner),cap,canonical(full)+b'\n',canonical(expected)+b'\n',
        receipt,pointer,old_receipt,old_pointer,anchors,owner_anchors,stamps,sources,directories,prepared_pin,
        None,tuple(sorted(str(p) for p in owner.directory.glob('operation-*'))),owner.sequence,
        _inventory(receipt.parent),_directory(receipt.parent)[:5],None,None)
    _event(owner.directory/'owned-capture-publication.prepared.json',{
        'format':'montage-owned-capture-publication-1','job_id':owner.job.name,'plan_sha256':owner.digest,
        'receipt_path':str(receipt),'pointer_path':str(pointer),
        'receipt_sha256':hashlib.sha256(frozen.result).hexdigest(),'pointer_sha256':hashlib.sha256(frozen.pointer).hexdigest(),
        'old_pointer_sha256':hashlib.sha256(old_pointer[0]).hexdigest() if old_pointer else None,
        'picture_approved':False,'automatic_retry_allowed':False})
    frozen=replace(frozen,owned_prepared=_owned_bytes(owner.directory/'owned-capture-publication.prepared.json'))
    _TICKETS[ticket]=frozen
    return ticket


def _unchanged(state,*,published=False,rotated=False):
    owner=_owner(state)
    expected=copy.deepcopy(state.owner_anchors)
    if rotated:expected[str(state.pointer_path)]=hashlib.sha256(state.pointer).hexdigest()
    _need(canonical(owner.anchors)==canonical(expected),'owner anchor inventory changed')
    _need(owner.sequence==state.sequence
          and tuple(sorted(str(p) for p in owner.directory.glob('operation-*')))==state.native_entries,
          'native capture operation inventory changed')
    _need(_inventory(state.receipt_path.parent)==state.preview_entries
          and _directory(state.receipt_path.parent)[:5]==state.preview_identity,'preview directory changed')
    _need(_owned_bytes(owner.directory/'owned-capture-publication.prepared.json')==state.owned_prepared,
          'owned publication preparation changed')
    for path,sha in state.anchors.items():
        if path==str(state.pointer_path):continue
        _need(_file(Path(path),sha)==state.stamps[path],'immutable evidence inode changed')
    for name,stamp in state.sources.items():
        path=Path(name);_need(path.resolve(strict=True)==path and _stamp(path.stat())==stamp,'source media changed')
    for name,stamp in state.directories.items():
        path=Path(name)
        native=str(path/'Info.fcpxml') in state.anchors and _native_package_path(path)
        _need(_directory(path,native_package=native)==stamp,'evidence directory changed')
    _need(_owned_bytes(owner.directory/'capture-publication.prepared.json')==state.prepared
          and canonical(owner.capture_publication)==canonical(decode_json(state.prepared[0])),
          'capture preparation replaced')
    if published:
        _need(state.published_receipt is not None and state.published_pointer is not None
              and _owned_bytes(state.receipt_path)==state.published_receipt
              and _owned_bytes(state.pointer_path)==state.published_pointer,'published capture identity changed')
    else:
        _need(_owned_bytes(state.receipt_path)==state.old_receipt,'initial capture receipt changed')
        _need((_owned_bytes(state.pointer_path) if os.path.lexists(state.pointer_path) else None)==state.old_pointer,
              'initial current pointer changed')
    return owner


def _swap(source,target):
    libc=ctypes.CDLL(None,use_errno=True)
    if sys.platform=='darwin':call=libc.renameatx_np;cwd=-2
    elif sys.platform.startswith('linux'):call=libc.renameat2;cwd=-100
    else:raise ValueError('atomic file exchange unavailable')
    call.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint];call.restype=ctypes.c_int
    if call(cwd,os.fsencode(source),cwd,os.fsencode(target),2):
        error=ctypes.get_errno();raise OSError(error,os.strerror(error),str(source))


def _exchange(stage,target,old):
    from scripts.resolve_delivery_restart import _rename_exclusive
    if old is None:
        _rename_exclusive(stage,target)
    else:
        _swap(stage,target)
        displaced=_owned_bytes(stage)
        _need(displaced[0]==old[0] and displaced[1][:8]==old[1][:8],
              'file changed between last check and atomic exchange; displaced evidence retained')


def _failed(owner,error):
    from scripts.resolve_production_backend import _event
    from scripts.resolve_internal_instance import _validate_host_lease
    _validate_host_lease(owner._host_lease,owner.workspace)
    owner.unknown=True
    path=owner.directory/'owned-capture-publication.unknown.json'
    if not os.path.lexists(path):
        _event(path,{'format':'montage-owned-capture-publication-failure-1','job_id':owner.job.name,
            'plan_sha256':owner.digest,'exception_type':type(error).__name__,'automatic_retry_allowed':False})


def _stage(path,body):
    _need(0<len(body)<=1024**2,'capture publication exceeds bounded receipt size')
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        with os.fdopen(fd,'wb',closefd=False) as stream:
            stream.write(body);stream.flush();os.fsync(fd)
    finally:os.close(fd)
    _need(_owned_bytes(path)[0]==body,'staged capture bytes changed')


def publish_owned_capture(ticket,result,proposed):
    from scripts.resolve_production_backend import _event
    from scripts.resolve_pending_quarantine import _sync
    _need(type(ticket) is _Ticket,'unrecognized publication ticket')
    state=_TICKETS.get(ticket);_need(state is not None,'expired or consumed publication ticket')
    owner=_owner(state)
    _need(_TICKETS.pop(ticket,None) is state,'expired or consumed publication ticket')
    try:
        _need(canonical(result)+b'\n'==state.result and canonical(proposed)+b'\n'==state.pointer,
              'publisher changed the frozen result')
        _unchanged(state)
        receipt_stage=owner.directory/'owned-capture-receipt.stage.json'
        pointer_stage=owner.directory/'owned-capture-pointer.stage.json'
        _stage(receipt_stage,state.result);_stage(pointer_stage,state.pointer)
        _unchanged(state)
        _exchange(receipt_stage,state.receipt_path,state.old_receipt)
        _exchange(pointer_stage,state.pointer_path,state.old_pointer)
        _sync(owner.directory);_sync(owner.job);_sync(state.receipt_path.parent)
        receipt_pin=_owned_bytes(state.receipt_path);pointer_pin=_owned_bytes(state.pointer_path)
        _need(receipt_pin[0]==state.result and pointer_pin[0]==state.pointer,'published capture bytes differ')
        state=replace(state,published_receipt=receipt_pin,published_pointer=pointer_pin)
        _unchanged(state,published=True)
        owner.anchors[str(state.pointer_path)]=hashlib.sha256(state.pointer).hexdigest()
        owner._check_anchors()
        _unchanged(state,published=True,rotated=True)
        _event(owner.directory/'owned-capture-publication.verified.json',{
            'format':'montage-owned-capture-publication-1','job_id':owner.job.name,'plan_sha256':owner.digest,
            'receipt_sha256':hashlib.sha256(state.result).hexdigest(),'pointer_sha256':hashlib.sha256(state.pointer).hexdigest(),
            'picture_approved':False,'automatic_retry_allowed':False})
        owner._owned_capture_commit=state
    except BaseException as error:
        _failed(owner,error);raise


def verify_owned_capture(owner,result):
    state=getattr(owner,'_owned_capture_commit',None)
    _need(isinstance(state,_Publication) and state.owner() is owner,'capture has no owned publication')
    _owner(state)
    try:
        _need(_owner(state) is owner and canonical(result)+b'\n'==state.result,'capture result changed after publication')
        _unchanged(state,published=True,rotated=True)
        _need(_owned_bytes(state.receipt_path)[0]==state.result and _owned_bytes(state.pointer_path)[0]==state.pointer,
              'capture publication changed after commit')
    except BaseException as error:
        _failed(owner,error);raise
