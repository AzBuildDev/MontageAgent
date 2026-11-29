"""Closed color-capture binding shared by ordinary and recovered reviews.

A private read scope rechecks already verified immutable inputs while the
review's own native operation is active. It confers no execution capability.
"""
import asyncio
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import threading
import weakref

from scripts.resolve_backend import canonical
from scripts.resolve_internal_instance import _owned_bytes,_stamp,_validate_host_lease
from scripts.resolve_official_mcp import decode_json
from scripts.resolve_production_backend import _sha


def _need(ok,message):
    if not ok:raise ValueError('color review binding: '+message)


def _task():
    try:return asyncio.current_task()
    except RuntimeError:return None


def _check_borrow(lease,job,digest):
    if lease is not None:
        from scripts.resolve_color_lineage import validate_color_read_lease
        validate_color_read_lease(lease,Path(job).parent.parent,Path(job).name,digest)


def bind_color_capture_for_review(workspace,plan_path,digest,*,_lease=None):
    from scripts.openmontage_preview import load_job
    from scripts.resolve_color_lineage import bind_color_lineage
    root=Path(workspace);job,plan,receipt=load_job(root,str(plan_path),digest)
    lineage=bind_color_lineage(root,job,plan,digest,receipt,_lease=_lease)
    if lineage['format']=='montage-recovered-color-child-binding-1':
        from scripts.resolve_recovered_timeline_backend import bind_recovered_capture_for_review
        result=bind_recovered_capture_for_review(job,digest)
        _check_borrow(_lease,job,digest)
        return result
    _need(lineage['format']=='montage-completed-color-child-binding-1','unsupported color lineage')
    pointer_path=job/'preview-current.json';pointer_bytes,pointer_stamp=_owned_bytes(pointer_path)
    _need(hashlib.sha256(pointer_bytes).hexdigest()==lineage['anchors'].get(str(pointer_path)),
          'current capture pointer changed after lineage validation')
    pointer=decode_json(pointer_bytes);path=Path(pointer.get('frame_capture_receipt',''))
    _need(path.is_absolute() and path.parent.parent==job and path.name=='operation.json'
          and re.fullmatch(r'preview-[0-9a-f]{32}',path.parent.name),'capture receipt left its task')
    raw,stamp=_owned_bytes(path);capture=decode_json(raw)
    frames=capture.get('frames')
    _need(hashlib.sha256(raw).hexdigest()==lineage['anchors'].get(str(path))
          and capture.get('job_id')==job.name and capture.get('plan_sha256')==digest
          and capture.get('operation')=='frames' and capture.get('status')=='frames_ready_for_review'
          and capture.get('final_film') is False and isinstance(frames,list)
          and len(frames)==3*len(plan['shots']),'capture does not cover the validated color child')
    for frame in frames:
        image=Path(frame['path'])
        _need(image.parent==path.parent/'frames' and image.resolve(strict=True)==image
              and lineage['anchors'].get(str(image))==_sha(image),'capture image changed')
    _need(_owned_bytes(pointer_path)==(pointer_bytes,pointer_stamp) and _owned_bytes(path)==(raw,stamp),
          'capture changed while binding review')
    proof={**lineage['current_capture'],'receipt_path':str(path),'frame_count':len(frames),
           'picture_approved':False}
    proof.setdefault('journal_directory',lineage['publication_journal'])
    _check_borrow(_lease,job,digest)
    return {'format':'montage-color-review-capture-binding-1','lineage_kind':'completed_color',
        'job_id':job.name,'plan_sha256':digest,'context':lineage['context'],
        'capture_proof':proof,'anchors':dict(lineage['anchors']),'sources':dict(lineage['sources']),
        'picture_approved':False}


def check_color_capture_for_review(job,digest,binding,*,_lease=None):
    _check_borrow(_lease,job,digest)
    _need(isinstance(binding,dict) and binding.get('picture_approved') is False,'invalid capture binding')
    if binding.get('format')=='montage-recovered-review-capture-binding-1':
        from scripts.resolve_recovered_timeline_backend import check_recovered_capture_for_review
        check_recovered_capture_for_review(job,digest,binding)
        _check_borrow(_lease,job,digest)
        return
    _need(binding.get('format')=='montage-color-review-capture-binding-1'
          and binding.get('job_id')==Path(job).name and binding.get('plan_sha256')==digest,
          'capture binding identifies another task')
    fresh=bind_color_capture_for_review(Path(job).parent.parent,Path(job)/'assembly-plan.json',digest,_lease=_lease)
    _need(canonical(fresh)==canonical(binding),'current capture changed during picture review')
    _check_borrow(_lease,job,digest)


class _ReadScope:
    __slots__=('__weakref__',)
    def __reduce__(self):raise TypeError('color capture read scopes cannot be serialized')


@dataclass(frozen=True)
class _ScopeState:
    owner: object
    job: Path
    digest: str
    binding: bytes
    anchors: dict
    sources: dict
    roots: dict
    directories: dict
    clock: dict
    pid: int
    thread: int
    task: object


_SCOPES=weakref.WeakKeyDictionary()


def _inventory(root):
    _need(root.resolve(strict=True)==root and root.is_dir(),'unsafe closed capture directory')
    names=[];dirs={str(root):_stamp(root.lstat())}
    for index,path in enumerate(root.rglob('*')):
        _need(index<8192 and not path.is_symlink() and path.resolve(strict=True)==path,
              'closed capture inventory is unsafe or exceeds bound')
        names.append(str(path))
        if path.is_dir():dirs[str(path)]=_stamp(path.lstat())
    _need(not any(root.rglob('*.unknown.json')),'closed capture has a new unknown operation')
    return tuple(sorted(names)),dirs


def _closed_roots(owner,binding):
    roots={Path(binding['capture_proof']['receipt_path']).parent}
    journal=binding['capture_proof'].get('journal_directory')
    if journal:roots.add(Path(journal))
    for name in binding['anchors']:
        for parent in Path(name).parents:
            if re.fullmatch(r'native-official-[a-z-]+-[0-9a-f]{32}',parent.name):
                roots.add(parent);break
    result={};dirs={}
    for root in roots:
        entries,found=_inventory(root);result[str(root)]=entries;dirs.update(found)
    return result,dirs


def _clock_check(owner,clock):
    from scripts.resolve_owned_capture import _inventory as inventory,_file
    root=owner.job/'live-source-clock-evidence';expected=set(clock['entries'])
    pins={name:stamp for name,(_,stamp) in clock['files'].items()}
    for name,(sha,stamp) in clock['files'].items():
        _need(_file(Path(name),sha)==stamp,'old clock cache changed during review')
    directory=Path(owner.directory)
    for index,path in enumerate(directory.glob('operation-*.verified.json')):
        _need(index<512,'review operation inventory exceeds bound')
        raw,stamp=_owned_bytes(path);record=decode_json(raw)
        if (record.get('tool'),record.get('action'))!=('timeline','export'):continue
        artifact=record.get('artifact',{});target=Path(artifact.get('path',''))
        _need(record.get('status')=='verified' and record.get('job_id')==owner.job.name
              and record.get('plan_sha256')==owner.digest and record.get('expected_context')==owner.expected_context
              and artifact.get('format')=='fcpxml' and target.is_relative_to(root),'foreign review clock export')
        pins[str(path)]=stamp;pins[str(target)]=_file(target,artifact['sha256']);expected.add(str(target))
        for parent in target.parents:
            if parent==root:break
            _need(parent.is_relative_to(root),'review clock escaped its root');expected.add(str(parent))
    if not root.exists():
        _need(not expected and not clock['directories'],'clock cache disappeared');return pins,{}
    info=_stamp(root.lstat());identity=clock.get('identity')
    if identity is None:
        from scripts.resolve_internal_instance import _validate_native_lease
        state=_validate_native_lease(getattr(owner,'_native_lease',None),owner.workspace,owner.job.name,owner.digest,
            journal=owner.directory,purpose='prepare_recovered_picture_review',context=owner.expected_context)
        _need(state.backend() is owner,'clock cache needs its exact review owner')
        _need(not expected,'unexpected clock cache appeared');clock['identity']=info[:5]
    _need(root.resolve(strict=True)==root and info[:5]==clock['identity'],'clock cache directory changed')
    _need(set(inventory(root))==expected,'clock cache inventory changed outside verified review exports')
    dirs={str(root):info}
    for name,stamp in clock['directories'].items():
        now=_stamp(Path(name).lstat())
        _need(now[:5]==stamp[:5] if Path(name)==root else now==stamp,'old clock directory changed')
    for name in expected:
        path=Path(name)
        if path.is_dir():dirs[name]=_stamp(path.lstat())
    return pins,dirs


def _finish(state,pins,dirs):
    for name,entries in state.roots.items():
        actual,_=_inventory(Path(name));_need(actual==entries,'closed capture inventory changed')
    for name,(_,stamp) in state.anchors.items():
        _need(_stamp(Path(name).lstat())==stamp,'capture evidence changed before scope check finished')
    for name,stamp in {**state.sources,**pins,**state.directories,**dirs}.items():
        _need(Path(name).resolve(strict=True)==Path(name) and _stamp(Path(name).lstat())==stamp,
              'capture source, artifact or directory changed before scope check finished')


def open_color_capture_scope(owner):
    """Only a fresh full bind can issue an internal immutable-input read scope."""
    from scripts.resolve_production_backend import OfficialProductionBackend
    _need(isinstance(owner,OfficialProductionBackend),'scope needs its native backend owner')
    binding=bind_color_capture_for_review(owner.workspace,owner.plan_path,owner.digest)
    anchors={}
    for name,sha in binding['anchors'].items():
        path=Path(name);before=_stamp(path.lstat())
        _need(path.resolve(strict=True)==path and _sha(path)==sha and _stamp(path.lstat())==before,
              'input changed while opening read scope')
        anchors[name]=(sha,before)
    sources={name:_stamp(Path(name).lstat()) for name in owner.sources}
    roots,dirs=_closed_roots(owner,binding)
    from scripts.resolve_owned_capture import capture_origin
    clock=capture_origin(owner)
    root=owner.job/'live-source-clock-evidence'
    clock['identity']=clock['directories'].get(str(root),())[:5] or None
    _need(len(anchors)<=8192,'capture anchor inventory exceeds bound')
    state=_ScopeState(weakref.ref(owner),owner.job,owner.digest,canonical(binding),anchors,sources,
        roots,dirs,clock,os.getpid(),threading.get_ident(),_task())
    _finish(state,{}, {})
    token=_ReadScope();_SCOPES[token]=state
    return binding,token


def check_color_capture_scope(owner,token):
    _need(type(token) is _ReadScope,'invalid capture read scope')
    state=_SCOPES.get(token)
    _need(state is not None and state.owner() is owner and owner.job==state.job and owner.digest==state.digest,
          'capture read scope has another owner or task')
    _need(state.pid==os.getpid() and state.thread==threading.get_ident() and state.task is _task(),
          'capture read scope crossed its process, thread or async task')
    if hasattr(owner,'_host_lease'):_validate_host_lease(owner._host_lease,owner.workspace)
    _need(canonical(owner.review_capture_binding)==state.binding,'bound capture metadata changed')
    for name,(sha,stamp) in state.anchors.items():
        path=Path(name)
        _need(path.resolve(strict=True)==path and _stamp(path.lstat())==stamp and _sha(path)==sha
              and _stamp(path.lstat())==stamp,'capture evidence changed during picture review')
    for name,stamp in state.sources.items():
        path=Path(name)
        _need(path.resolve(strict=True)==path and _stamp(path.lstat())==stamp,'source changed during picture review')
    pins,dirs=_clock_check(owner,state.clock)
    _finish(state,pins,dirs)
