"""Pure-file attachment proof for a completed official source-color child.

This module grants no native capability and does not approve its pictures. The
initial assembly backend deliberately continues to reject variant receipts.
"""
from __future__ import annotations

import copy
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import re
import stat
import threading
import weakref

from scripts.resolve_backend import canonical
from scripts.resolve_color_execution_backend import OfficialColorExecutionBackend
from scripts.resolve_color_apply_backend import duplicate_shape
from scripts.resolve_internal_instance import ACTIVE_NATIVE_WRITE, OFFICIAL_NATIVE_SESSION, DELIVERY_RETIREMENT_BLOCKER
from scripts.resolve_official_mcp import decode_json
from scripts.resolve_task_backend import OFFICIAL, PIN, _binding, _plan, task_backend


SUCCESS = 'source_color_applied_pending_picture_review'
STAGES = (('parent','original'),('child','duplicate'),('child','applied'),
          ('child','final'),('parent','parent'),('child','captured'))
SHA = re.compile(r'[0-9a-f]{64}')
JOB = re.compile(r'openmontage-app-[0-9a-f]{32}')
ALLOWED = {('resolve_control','open_page'),('timeline','select_owned_timeline'),('timeline','select_owned_color_source'),
    ('timeline','duplicate_color_child'),('timeline','export'),('timeline','capture_frame'),
    ('timeline_markers','seek_bound_frame'),('gallery_stills','export_grade'),
    ('project_manager','export_recovery_project'),('project_manager','save'),
    ('timeline_item_color','add_bound_local_version'),('timeline_item_color','apply_bound_drx')}


def _require(ok, message):
    if not ok:
        raise ValueError('completed color child: '+message)


def _directory(path):
    path=Path(path)
    _require(path.is_absolute() and path.resolve(strict=True)==path and path.is_dir(),
             'directory is not canonical')
    return path


def _native_data(path):
    return Path(path).suffix.lower() in {'.drp','.drx','.png','.fcpxml'}


_CANONICAL_HASHES = ContextVar('completed_color_canonical_hashes', default=None)
_OPEN_CANONICAL_HASHES = weakref.WeakSet()


def _read_task():
    try:return asyncio.current_task()
    except RuntimeError:return None


def _pending_read_authority(root):
    return any(os.path.lexists(root/'work'/name) for name in
               (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER))


class _CanonicalHashes:
    """One read's content hashes, never lineage, approval or write authority.

    Every attachment still runs all its normal structural/negative checks.
    Reads keep opening/checking the exact file; scope exit hashes every input
    again, then sweeps all identities and evidence-parent directory stamps.
    """
    def __init__(self, root):
        self.root=root;self.owner=(os.getpid(),threading.get_ident(),_read_task())
        self.files={};self.parents={};self.closed=False

    def __reduce__(self):raise TypeError('canonical hash scopes cannot be serialized')

    def guard(self):
        _require(not self.closed and self in _OPEN_CANONICAL_HASHES
                 and _CANONICAL_HASHES.get() is self
                 and self.owner==(os.getpid(),threading.get_ident(),_read_task()),
                 'canonical hash scope has another owner or has ended')
        _require(not _pending_read_authority(self.root),'native authority changed during canonical read')

    def parent(self,path):
        # Source/media siblings outside work are not publication evidence.
        parent=path.parent
        if not parent.is_relative_to(self.root/'work'):return
        _require(parent.resolve(strict=True)==parent,'canonical evidence parent is linked')
        stamp=_Files.stamp(parent.lstat());name=str(parent)
        _require(name not in self.parents or self.parents[name]==stamp,
                 'canonical evidence directory changed')
        self.parents[name]=stamp
        _require(len(self.parents)<=8192,'canonical directory inventory exceeds bound')

    def known(self,path,stamp):
        self.guard();self.parent(path);old=self.files.get(str(path))
        _require(old is None or old[1]==stamp,'input identity changed during canonical read')
        return None if old is None else old[0]

    def remember(self,path,digest,stamp):
        old=self.known(path,stamp)
        _require(old is None or old==digest,'input content changed during canonical read')
        self.files[str(path)]=(digest,stamp)
        _require(len(self.files)<=16384,'canonical file inventory exceeds bound')

    def sweep(self):
        self.guard()
        for name,(_,stamp) in self.files.items():
            path=Path(name)
            _require(path.resolve(strict=True)==path and _Files.stamp(path.stat())==stamp,
                     'input changed before canonical read completed')
        for name,stamp in self.parents.items():
            path=Path(name)
            _require(path.resolve(strict=True)==path and _Files.stamp(path.lstat())==stamp,
                     'evidence inventory changed before canonical read completed')
        self.guard()

    def finish(self):
        self.sweep()
        for name,(digest,stamp) in self.files.items():
            path=Path(name);descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            try:
                _require(_Files.stamp(os.fstat(descriptor))==stamp,'canonical input changed while reopening')
                with os.fdopen(descriptor,'rb',closefd=False) as stream:
                    actual=hashlib.file_digest(stream,'sha256').hexdigest()
                _require(actual==digest and _Files.stamp(os.fstat(descriptor))==stamp
                         and _Files.stamp(path.stat())==stamp,'canonical input content changed')
            finally:os.close(descriptor)
        self.sweep()


@contextmanager
def canonical_color_file_read(workspace):
    """Private request-local optimization for the canonical job-list reader."""
    _require(_CANONICAL_HASHES.get() is None,'nested canonical hash scope')
    root=Path(workspace).resolve()
    if _pending_read_authority(root):
        # Recovery/pending observations retain their existing reader semantics.
        yield
        return
    scope=_CanonicalHashes(root);_OPEN_CANONICAL_HASHES.add(scope);token=_CANONICAL_HASHES.set(scope)
    try:
        yield
        scope.finish()
    finally:
        scope.closed=True;_OPEN_CANONICAL_HASHES.discard(scope);_CANONICAL_HASHES.reset(token)


def _canonical_hash_scope():
    scope=_CANONICAL_HASHES.get()
    _require(scope is None or type(scope) is _CanonicalHashes,'invalid canonical hash scope')
    return scope


def _canonical_checkpoint_equal(current,saved,job):
    """Read-list-only mount projection after a fresh complete checkpoint check."""
    if canonical(current)==canonical(saved):return True
    scope=_canonical_hash_scope()
    if scope is None:return False
    scope.guard();job=Path(job)
    _require(job.parent==scope.root/'work','foreign checkpoint mount observation')
    stamps=current.get('input_stamps',{});old=saved.get('input_stamps',{})
    if (not stamps or set(stamps)!=set(old) or set(stamps)!=set(current.get('input_sha256',{}))
            or current.get('input_sha256')!=saved.get('input_sha256')):return False
    normalized=copy.deepcopy(current);mapping=None
    for name,stamp in stamps.items():
        path=Path(name);expected=old[name]
        if stamp==expected:continue
        if (not isinstance(stamp,list) or not isinstance(expected,list) or len(stamp)!=8 or len(expected)!=8
                or not all(type(x) is int for x in stamp+expected) or stamp[1:]!=expected[1:]
                or stamp[0]==expected[0] or stamp[0]!=scope.root.stat().st_dev
                or not path.is_relative_to(job) or _Files.stamp(path.stat())!=tuple(stamp)):return False
        pair=(expected[0],stamp[0])
        if mapping is not None and pair!=mapping:return False
        mapping=pair
        _Files().read(path,root=job,expected=current['input_sha256'][name],native_artifact=True)
        normalized['input_stamps'][name][0]=expected[0]
    scope.guard()
    return canonical(normalized)==canonical(saved)


class _Files:
    def __init__(self):
        self.hashes={};self.stamps={};self.directories={};self.native_directories=set();self.transient_caches=set()

    @staticmethod
    def stamp(info):
        return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,
                info.st_mode,info.st_nlink,info.st_uid)

    def read(self,path,*,root=None,expected=None,json_object=False,source=False,native_artifact=False,large_artifact=False):
        path=Path(path)
        _require(path.is_absolute() and path.resolve(strict=True)==path
                 and (root is None or path.is_relative_to(root)), 'file left its bound directory')
        _require(expected is None or isinstance(expected,str) and SHA.fullmatch(expected), 'invalid file SHA')
        if native_artifact:
            _require(not json_object and root is not None and expected is not None and _native_data(path),
                     'native artifact exception requires a bound raw export')
        before=path.stat();limit=(1024**2 if json_object else 512*1024**3 if source or large_artifact else 128*1024**2)
        _require(stat.S_ISREG(before.st_mode) and (source or before.st_uid==os.getuid())
                 and before.st_nlink==1 and (source or native_artifact or not before.st_mode&0o022) and 0<before.st_size<=limit,
                 'unsafe, shared or oversized file')
        descriptor=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        try:
            _require(self.stamp(os.fstat(descriptor))==self.stamp(before),'file changed while opening')
            scope=_canonical_hash_scope()
            known=None if scope is None else scope.known(path,self.stamp(before))
            with os.fdopen(descriptor,'rb',closefd=False) as stream:
                if json_object:
                    raw=stream.read(limit+1);digest=hashlib.sha256(raw).hexdigest()
                else:
                    digest=known if known is not None else hashlib.file_digest(stream,'sha256').hexdigest()
            _require(self.stamp(os.fstat(descriptor))==self.stamp(before)
                     and self.stamp(path.stat())==self.stamp(before),'file changed during read')
        finally:
            os.close(descriptor)
        key=str(path)
        _require(expected is None or digest==expected,'bound file checksum changed')
        _require(key not in self.hashes or (self.hashes[key]==digest and self.stamps[key]==self.stamp(before)),
                 'file changed during binding')
        self.hashes[key]=digest;self.stamps[key]=self.stamp(before)
        _require(len(self.hashes)<=8192,'file inventory exceeds bound')
        if scope is not None:scope.remember(path,digest,self.stamp(before))
        if json_object:
            value=decode_json(raw)
            _require(isinstance(value,dict),'JSON evidence must be an object')
            return value
        return digest

    def obj(self,path,root=None,expected=None):
        return self.read(path,root=root,expected=expected,json_object=True)

    def directory(self,path,*,native_artifact=False):
        path=Path(path);info=path.lstat()
        if native_artifact:
            from scripts.resolve_owned_capture import _native_package_path
            _require(_native_package_path(path),'native directory exception left its verified export namespace')
        _require(path.resolve(strict=True)==path and stat.S_ISDIR(info.st_mode)
                 and info.st_uid==os.getuid() and (native_artifact or not info.st_mode&0o022),'unsafe evidence directory')
        stamp=self.stamp(info);name=str(path)
        _require(name not in self.directories or self.directories[name]==stamp,
                 'evidence directory changed while binding')
        self.directories[name]=stamp
        if native_artifact:self.native_directories.add(name)
        return stamp

    def finish(self):
        for name in self.directories:self.directory(Path(name),native_artifact=name in self.native_directories)
        for name,stamp in self.stamps.items():
            path=Path(name)
            _require(path.resolve(strict=True)==path and self.stamp(path.stat())==stamp,
                     'input changed before binding completed')


def _rows(state):
    return [row for track in state['structure']['tracks']['video']['tracks'] for row in track['items']]


def _journal(files,parent,child,digest,publication):
    matches=[]
    journals=list(parent.glob('native-official-color-execution-*'))
    _require(len(journals)<=64,'execution journal inventory exceeds bound')
    for path in journals:
        _directory(path)
        _require(re.fullmatch(r'native-official-color-execution-[0-9a-f]{32}',path.name),'unknown journal path')
        verified=path/'publication.verified.json'
        if verified.exists():
            value=files.obj(verified,parent)
            if value.get('child_job_id')==child.name:matches.append((path,value))
    _require(len(matches)==1,'child needs one completed publication journal')
    directory,verified=matches[0]
    _require(not (directory/'business-failed.json').exists() and not list(directory.glob('*.unknown.json')),
             'failed or unknown execution cannot attach')
    prepared=files.obj(directory/'publication.prepared.json',parent,verified.get('prepared_sha256'))
    _require(prepared==publication,'publication changed during journal selection')
    binding=files.obj(directory/'binding.json',parent)
    retired=files.obj(directory/'retired-authority.json',parent)
    business=files.obj(directory/'business-result.json',parent)
    _require(binding.get('format')=='montage-official-timeline-1' and binding.get('backend')==OFFICIAL
             and binding.get('purpose')=='apply_source_color' and binding.get('job_id')==parent.name
             and binding.get('plan_path')==str(parent/'assembly-plan.json') and binding.get('plan_sha256')==digest
             and all(isinstance(binding.get(k),str) and SHA.fullmatch(binding[k]) for k in
                     ('client_code_sha256','official_binary_sha256','assembly_evidence_sha256','source_bindings_sha256')),
             'execution binding differs from its parent')
    _require(retired.get('format')=='montage-official-native-session-1'
             and retired.get('job_id')==parent.name and retired.get('plan_sha256')==digest
             and retired.get('journal_directory')==str(directory)
             and type(retired.get('owner_pid')) is int and retired['owner_pid']>0,'native session is not closed')
    _require(business.get('status')==SUCCESS and business.get('plan_sha256')==digest
             and business.get('child_job_id')==child.name and business.get('grade_applied') is True
             and business.get('visual_verified') is False and business.get('final_film') is False
             and business.get('registered_timeline_ids')==publication.get('registered_timeline_ids')
             and business.get('execution_files')==publication.get('file_sha256'),'business completion is incomplete')
    result=business.get('result',{})
    _require(result.get('source_color_execution_status')==SUCCESS
             and result.get('source_color_child_plan_path')==str(child/'assembly-plan.json')
             and result.get('visual_verified') is False,'business result does not identify this child')
    _require(verified=={'status':'verified','child_job_id':child.name,
        'prepared_sha256':files.hashes[str(directory/'publication.prepared.json')],
        'operation_sha256':files.hashes[str(child/'source-color-operation.json')],
        'plan_sha256':digest,'backend_binding_sha256':files.hashes[str(child/PIN)],'visual_verified':False},
        'publication receipt differs from its exact child files')
    return directory,binding,business


def _operation_segment(files,directory,binding,count,roles,child,project_id,*,prior=None,pending_tail=()):
    _require(type(count) is int and 1<=count<=512,'invalid native operation count')
    expected={f'operation-{i:04d}.{suffix}.json' for i in range(1,count+1)
              for suffix in ('prepared','dispatched','observed','verified','authority')}
    actual={p.name for p in directory.glob('operation-*.json') if not p.name.endswith('.image-health.json')}
    _require(actual==expected|set(pending_tail),'native operation ledger is partial or unresolved')
    records, last, previous = ({}, {}, None) if prior is None else copy.deepcopy(prior)
    offset = len(records)
    for i in range(1,count+1):
        prefix=f'operation-{i:04d}'
        rows={suffix:files.obj(directory/f'{prefix}.{suffix}.json',directory)
              for suffix in ('prepared','dispatched','observed','verified','authority')}
        p,o,v,a=rows['prepared'],rows['observed'],rows['verified'],rows['authority']
        key=(p.get('tool'),p.get('action'));before=p.get('preflight');after=o.get('snapshot')
        _require(key in ALLOWED and p.get('operation_id')==prefix
                 and all(p.get(k)==value for k,value in binding.items())
                 and all(rows['dispatched'].get(k)==value and v.get(k)==value for k,value in p.items())
                 and v.get('status')=='verified' and v.get('value')==o.get('value') and v.get('readback')==after
                 and isinstance(p.get('template_sha256'),str) and SHA.fullmatch(p['template_sha256'])
                 and all(a.get(k)==value for k,value in {'format':'montage-active-native-write-1',
                    'backend':OFFICIAL,'job_id':binding['job_id'],'plan_sha256':binding['plan_sha256'],
                    'operation_id':prefix,'journal_directory':str(directory),'expected_context':p.get('expected_context')}.items()),
                 'native records contradict their verified operation')
        _require(isinstance(before,dict) and isinstance(after,dict) and p['expected_context']==before.get('context')
                 and (previous is None or previous==before),'native operation chain is discontinuous')
        for state in (before,after):
            context=state.get('context',{})
            _require(context.get('project_id')==project_id and context.get('timeline_id') in roles.values()
                     and state.get('project',{}).get('id')==project_id
                     and state.get('structure',{}).get('id')==context.get('timeline_id')
                     and state.get('rendering') is False,'native state belongs to another context')
        role=next(name for name,value in roles.items() if value==after['context']['timeline_id'])
        # Duplicate creation updates the timeline inventory in every saved role.
        for old in last.values():old['timelines']=copy.deepcopy(after['timelines'])
        last[role]=copy.deepcopy(after);previous=after;records[offset+i]=v
        artifact=v.get('artifact') or {}
        artifacts=artifact.get('artifacts',[]) if key==('gallery_stills','export_grade') else [artifact]
        if key==('timeline','capture_frame'):artifacts=[artifact.get('output',{}),artifact.get('settle',{})]
        if key==('gallery_stills','export_grade'):
            health=files.obj(directory/f'{prefix}.image-health.json',directory)
            _require(health.get('status')=='known_placeholder_not_detected','missing or rejected native image health')
        for item in artifacts:
            if isinstance(item,dict) and 'path' in item and 'sha256' in item:
                files.read(item['path'],root=child if Path(item['path']).is_relative_to(child) else directory.parent,
                           expected=item['sha256'],native_artifact=_native_data(item['path']))
    return records, last, previous


def _operations(files,directory,binding,business,publication,child,project_id,*,prior=None):
    records,last,previous = _operation_segment(files,directory,binding,business.get('native_operations'),
        publication['registered_timeline_ids'],child,project_id,prior=prior)
    _require(last==publication['role_states'] and previous==publication['role_states']['child'],
             'published role states differ from final native readbacks')
    return records


def _check_attachment_authority(workspace,child,digest,lease,*,context=None):
    from scripts.resolve_internal_instance import DELIVERY_RETIREMENT_BLOCKER
    if lease is None:
        _require(not any(os.path.lexists(workspace/'work'/name) for name in
                         (ACTIVE_NATIVE_WRITE,OFFICIAL_NATIVE_SESSION,DELIVERY_RETIREMENT_BLOCKER)),
                 'native authority or session is pending')
    else:
        from scripts.resolve_color_lineage import validate_color_read_lease
        validate_color_read_lease(lease,workspace,child.name,digest,context=context)


def _bind_completed_color_child(workspace,plan_path,digest,*,_lease=None):
    """Return a pinned continuation basis, never a visual or write approval."""
    workspace=_directory(workspace);files=_Files();path=Path(plan_path)
    _require(path.is_absolute() and path.name=='assembly-plan.json' and path.parent.parent==workspace/'work'
             and JOB.fullmatch(path.parent.name),'child plan must be an exact generated task')
    child=_directory(path.parent)
    _check_attachment_authority(workspace,child,digest,_lease)
    plan=files.obj(path,child);_,validated=_plan(workspace,path,digest)
    _require(plan==validated and task_backend(workspace,str(path),digest)['backend']==OFFICIAL,'child plan route changed')
    pin=files.obj(child/PIN,child);receipt=files.obj(child/'resolve-receipt.json',child)
    variant=receipt.get('source_color_variant',{})
    _require(isinstance(variant,dict) and JOB.fullmatch(str(variant.get('parent_job_id','')))
             and {k for k in receipt if k.endswith('_variant')}=={'source_color_variant'},'unsupported child lineage')
    parent=_directory(workspace/'work'/variant['parent_job_id'])
    _require(parent!=child,'child cannot be its parent')
    parent_plan=files.obj(parent/'assembly-plan.json',parent)
    _require(parent_plan==plan,'parent and child plans differ')
    operation=files.obj(child/'source-color-operation.json',child)
    _require(variant.get('operation_receipt_path')==str(child/'source-color-operation.json')
             and operation.get('format')=='openmontage-source-color-execution-1'
             and operation.get('status')==SUCCESS and operation.get('parent_job_id')==parent.name
             and operation.get('plan_sha256')==digest and operation.get('grade_applied') is True
             and operation.get('visual_verified') is False and operation.get('canonical_job_created') is True
             and operation.get('child_plan_path')==str(path)
             and operation.get('receipt_path')==str(child/'source-color-operation.json'), 'child operation is not completed')
    preparation=Path(operation.get('prepared_receipt_path',''))
    files.obj(preparation,parent,operation.get('prepared_sha256'))
    # Constructor only: this reuses the closed assembly/picture/inspection/
    # preparation validation without entering a client or creating a journal.
    retained_templates=workspace/'scripts/resources/source-color/native-cst-v2'
    base=OfficialColorExecutionBackend(workspace,str(parent/'assembly-plan.json'),digest,str(preparation),
                                       retained_template_root=retained_templates)
    base._check_anchors()
    claim=files.obj(parent/'source-color-execution-claim.json',parent)
    _require(claim=={'child_job_id':child.name,'prepared_sha256':base.prepared_sha},'parent claim differs')
    pointer=files.obj(parent/'source-color-execution-current.json',parent)
    _require(pointer=={'receipt_path':str(child/'source-color-operation.json'),
                      'receipt_sha256':files.hashes[str(child/'source-color-operation.json')]},'execution pointer changed')
    candidates=list(parent.glob('native-official-color-execution-*/publication.prepared.json'))
    _require(len(candidates)<=64,'publication inventory exceeds bound')
    matches=[]
    for candidate in candidates:
        value=files.obj(candidate,parent)
        if value.get('operation',{}).get('receipt_path')==str(child/'source-color-operation.json'):matches.append(value)
    _require(len(matches)==1,'child needs one exact prepared publication')
    publication=matches[0]
    current_capture=files.obj(child/'preview-current.json',child)
    capture=publication.get('capture')
    _require(publication.get('plan')==plan and publication.get('receipt')==receipt
             and publication.get('operation')==operation and isinstance(capture,dict)
             and publication.get('backend_binding')==pin==_binding(path,digest,OFFICIAL),'publication body changed')
    outputs=publication.get('file_sha256')
    _require(isinstance(outputs,dict) and 1<=len(outputs)<=4096,'publication has no bounded outputs')
    historical_receipt=Path(capture.get('frame_capture_receipt',''))
    _require(historical_receipt.is_absolute() and historical_receipt.parent.parent==child
             and historical_receipt.name=='operation.json','historical capture receipt left its task')
    _require(files.obj(historical_receipt,child,outputs.get(str(historical_receipt)))==capture,
             'historical capture differs from its immutable publication')
    historical_pointer_sha=outputs.get(str(child/'preview-current.json'))
    _require(historical_pointer_sha==files.hashes[str(historical_receipt)],
             'historical pointer bytes differ from the immutable capture receipt')
    for name,sha in outputs.items():
        if name!=str(child/'preview-current.json'):files.read(name,root=child,expected=sha,native_artifact=_native_data(name))
    if current_capture==capture:
        _require(files.hashes[str(child/'preview-current.json')]==historical_pointer_sha,
                 'original current pointer bytes changed')
    directory,binding,business=_journal(files,parent,child,digest,publication)
    required={**base.anchors,**base.inputs,str(parent/'source-color-execution-claim.json'):files.hashes[str(parent/'source-color-execution-claim.json')]}
    anchors=business.get('input_anchors')
    _require(isinstance(anchors,dict) and required.items()<=anchors.items(),'completed execution lost its input lineage')
    for name,sha in anchors.items():files.read(name,root=parent,expected=sha,native_artifact=_native_data(name))
    for name,sha in base.sources.items():files.read(name,expected=sha,source=True)
    _require(binding['assembly_evidence_sha256']==hashlib.sha256(canonical(base.anchors)).hexdigest()
             and binding['source_bindings_sha256']==hashlib.sha256(canonical(base.sources)).hexdigest(),'execution input binding changed')
    roles=publication.get('registered_timeline_ids');states=publication.get('role_states')
    _require(isinstance(roles,dict) and set(roles)=={'source','parent','child'}
             and roles['source']==base.source_id and roles['parent']==base.parent_id
             and len(set(roles.values()))==3 and isinstance(states,dict) and set(states)==set(roles),'registered role identities differ')
    context={'project_id':base.owned_project_id,'timeline_id':roles['child']}
    _require(receipt.get('project')==base.receipt['project'] and receipt.get('openmontage_plan_sha256')==digest
             and receipt.get('shots')==plan['shots'] and receipt.get('source_timeline',{}).get('id')==roles['parent']
             and receipt.get('working_timeline',{}).get('id')==roles['child']
             and operation.get('working_timeline')==receipt['working_timeline']
             and receipt.get('project_export')==str(child/'BeforeTechnicalColor.drp'),'child receipt context differs')
    timeline_rows=states['child']['timelines']
    _require(len(timeline_rows)==3 and {r['id'] for r in timeline_rows}==set(roles.values())
             and all(s['timelines']==timeline_rows for s in states.values())
             and receipt['source_timeline']==next(r for r in timeline_rows if r['id']==roles['parent'])
             and receipt['working_timeline']==next(r for r in timeline_rows if r['id']==roles['child'])
             and states['source']['structure']==base.source_baseline
             and states['parent']['structure']==base.baseline['structure']
             and duplicate_shape(states['child']['structure'])==duplicate_shape(states['parent']['structure']),
             'published layout differs from its original source/parent')
    child_rows=_rows(states['child']);parent_rows=_rows(states['parent'])
    _require({r['timeline_item_id'] for r in child_rows}.isdisjoint({r['timeline_item_id'] for r in parent_rows})
             and receipt.get('timeline_items')==[{'id':r['timeline_item_id'],**{k:r[k] for k in ('name','start','end','duration')}} for r in child_rows]
             and variant.get('grade_readback')==[states['child']['grades'][r['timeline_item_id']]['item'] for r in child_rows],
             'child item/grade receipt differs from its final native state')
    prior = None
    clock_journals = [str(directory)]
    original_checkpoint = None
    checkpoint_sha = publication.get('original_checkpoint_sha256')
    if 'direct_applied_checkpoint_sha256' in publication:
        _require(checkpoint_sha is None,'direct recovery cannot mix with an original checkpoint')
        from scripts.resolve_applied_color_continuation import bind_applied_color_prefix
        direct = bind_applied_color_prefix(base,files=files,continuation_directory=directory,
            continuation_sha=publication['direct_applied_checkpoint_sha256'])
        _require(direct['roles']==roles and direct['direct_backup'], 'direct continuation lost its original roles or backup')
        prior=direct['segment']
        clock_journals.append(str(direct['directory']))
    if checkpoint_sha is not None:
        from scripts.resolve_original_color_checkpoint import verify_original_color_checkpoint
        original_directory = directory
        if 'applied_checkpoint_sha256' in publication:
            from scripts.resolve_applied_color_continuation import bind_applied_color_prefix
            applied_prefix = bind_applied_color_prefix(base, files=files, continuation_directory=directory,
                continuation_sha=publication['applied_checkpoint_sha256'])
            original_directory = applied_prefix['directory']
            prior = applied_prefix['segment']
            clock_journals.append(str(original_directory))
            if 'navigation_directory' in applied_prefix:
                clock_journals.append(str(applied_prefix['navigation_directory']))
            _require(applied_prefix['roles']==publication['registered_timeline_ids'], 'applied checkpoint timeline ids changed')
        adoption = files.obj(original_directory/'original-color-continuation.json', parent, checkpoint_sha)
        retained = original_directory/'retained-failed-color-operation.json'
        files.obj(retained, parent, adoption['retained_operation_sha256'])
        marker = files.obj(parent/'source-color-original-continuation.json', parent)
        _require(marker == {'journal_directory':str(original_directory), 'adoption_sha256':checkpoint_sha},
                 'original checkpoint consumption differs from publication')
        original_checkpoint = verify_original_color_checkpoint(parent, digest, adoption['archive_path'],
            adoption['reads'], retained_operation=retained, files=files)
    records=_operations(files,directory,binding,business,publication,child,base.owned_project_id,prior=prior)
    if original_checkpoint is not None:
        duplicate = next((rec for rec in records.values() if rec['action']=='duplicate_color_child'), None)
        _require(original_checkpoint['failed_child_job_id']==child.name and original_checkpoint['prepared_sha256']==base.prepared_sha
                 and duplicate is not None and base._without_view(duplicate['preflight'])==base._without_view(original_checkpoint['snapshot']),
                 'duplicate preceded verification or its original native state changed')
    _validate_outputs(files,child,publication,records,base.prepared,outputs,original_checkpoint=original_checkpoint)
    for role,state in states.items():
        _require(state['context']=={'project_id':base.owned_project_id,'timeline_id':roles[role]}
                 and state['structure']['id']==roles[role],'saved role state identity differs')
    ids=[r['timeline_item_id'] for r in child_rows]
    versions=[states['child']['grades'][i]['item']['versions']['current'] for i in ids]
    _require(versions and all(v==versions[0] and type(v.get('versionType')) is int
                             and v['versionType']==0 for v in versions)
             and isinstance(versions[0].get('versionName'),str) and versions[0]['versionName'],
             'completed child needs one common local grade version')
    exports={e['cut_index']:e for e in publication['grade_exports']
             if e['role']=='child' and e['stage']=='captured'}
    backup=str(child/'BeforeTechnicalColor.drp')
    grade_inputs={'original_backup':{'path':backup,'sha256':outputs[backup]},
        'project_id':base.owned_project_id,'timeline_ids':copy.deepcopy(roles),
        'expected_items':ids,'expected_version_name':versions[0]['versionName'],
        'grade_exports':[{'path':exports[i]['drx'],'sha256':outputs[exports[i]['drx']],
                          'timeline_item_id':item} for i,item in enumerate(ids,1)]}
    from scripts.resolve_color_capture_binding import bind_current_color_capture
    # All parent operations/outputs have been independently checked above.
    # Pass their existing pins without constructing a backend or recursing into
    # child binding while validating the new capture's inherited clock cache.
    parent_binding={'format':'montage-completed-color-child-binding-1',
        'job_id':child.name,'plan_sha256':digest,'context':context,
        'parent_job_id':parent.name,'publication_journal':str(directory),'clock_journals':clock_journals,
        'anchors':dict(files.hashes),'file_stamps':dict(files.stamps),
        'directory_stamps':dict(files.directories)}
    current_proof=bind_current_color_capture(files,child,digest,current_capture,capture,
                                            grade_inputs,states['child'],plan,parent_binding=parent_binding)
    files.finish()
    _check_attachment_authority(workspace,child,digest,_lease,context=context)
    return {'format':'montage-completed-color-child-binding-1','backend':OFFICIAL,'job_id':child.name,
        'parent_job_id':parent.name,'plan_path':str(path),'plan_sha256':digest,'context':context,
        'plan':copy.deepcopy(plan),'receipt':copy.deepcopy(receipt),'baseline':copy.deepcopy(states['child']),
        'source_baseline':copy.deepcopy(states['parent']),'registered_timeline_ids':copy.deepcopy(roles),
        'role_states':copy.deepcopy(states),'anchors':{k:v for k,v in files.hashes.items() if k not in base.sources and k not in files.transient_caches},
        'sources':copy.deepcopy(base.sources),'file_stamps':copy.deepcopy(files.stamps),
        'directory_stamps':copy.deepcopy(files.directories),
        'publication_journal':str(directory),'clock_journals':clock_journals,'grade_inputs':grade_inputs,'grade_applied':True,
        'historical_pointer_sha256':historical_pointer_sha,'current_capture':current_proof,
        'current_live_verified':False,'visual_verified':False,'write_authorized':False}


def _validate_outputs(files,child,publication,records,prepared,outputs,*,original_checkpoint=None):
    from scripts.source_color_registry import TECHNICAL_LOOK
    operation=publication['operation'];capture=publication['capture'];states=publication['role_states']
    is_baseline = prepared.get('look') == TECHNICAL_LOOK
    if is_baseline or 'technical_baseline' in operation or 'technical_baseline' in publication['receipt']['source_color_variant']:
        variant = publication['receipt']['source_color_variant']
        _require(is_baseline and operation.get('technical_baseline') is True and variant.get('technical_baseline') is True,
                 'technical baseline differs from preparation')
    rows=_rows(states['child']);n=len(publication['plan']['shots'])
    _require(len(rows)==n and len(operation.get('applied',[]))==n
             and len(operation.get('parent_grade_readback',[]))==n,'incomplete cut coverage')
    exports=publication.get('grade_exports');wanted={(r,s,i) for r,s in STAGES for i in range(1,n+1)}
    _require(isinstance(exports,list) and len(exports)==len(wanted),'incomplete stage exports')
    index={};export_ops=set()
    for entry in exports:
        key=(entry.get('role'),entry.get('stage'),entry.get('cut_index'))
        _require(key in wanted and key not in index,'duplicate or foreign grade stage')
        if original_checkpoint is not None and key[:2] == ('parent','original'):
            retained=original_checkpoint['originals'][key[2]-1]['artifacts']
            _require(entry.get('operation') is None and all(entry.get(item['format'])==item['path']
                     and outputs.get(item['path'])==item['sha256'] for item in retained),
                     'original grade was not adopted from the verified checkpoint')
            index[key]=entry
            continue
        record=records.get(entry.get('operation'),{});params=record.get('params',{})
        artifacts={a.get('format'):a for a in (record.get('artifact') or {}).get('artifacts',[])}
        _require((record.get('tool'),record.get('action'))==('gallery_stills','export_grade')
                 and params.get('item_index')==key[2]-1 and params.get('folder_path')==str(child/f'{key[1]}-grade-{key[2]}')
                 and record['expected_context']['timeline_id']==publication['registered_timeline_ids'][key[0]]
                 and set(artifacts)=={'drx','png'} and entry['operation'] not in export_ops,'grade stage is not a distinct verified export')
        for kind in ('drx','png'):
            _require(entry.get(kind)==artifacts[kind].get('path') and entry[kind] in outputs
                     and outputs[entry[kind]]==artifacts[kind].get('sha256'),'grade artifact is missing or changed')
        index[key]=entry;export_ops.add(entry['operation'])
    _require(export_ops=={number for number,record in records.items()
                         if (record['tool'],record['action'])==('gallery_stills','export_grade')},
             'unbound extra grade export')
    versions={};applications={};captures=[];backups=[];duplicates=[]
    for number,record in records.items():
        key=(record['tool'],record['action']);params=record['params'];value=record['value']
        if key in {('timeline_item_color','add_bound_local_version'),('timeline_item_color','apply_bound_drx')}:
            i=params.get('item_index');target=versions if key[1]=='add_bound_local_version' else applications
            _require(type(i) is int and 0<=i<n and i not in target and params.get('timeline_item_id')==rows[i]['timeline_item_id']
                     and value.get('success') is True and record['expected_context']==states['child']['context'], 'grade operation coverage differs')
            target[i]=record
        elif key==('timeline','capture_frame'):captures.append(record)
        elif key==('project_manager','export_recovery_project'):backups.append(record)
        elif key==('timeline','duplicate_color_child'):duplicates.append(record)
    _require(len(versions)==len(applications)==n and len(duplicates)==1
             and len(backups)==(1 if original_checkpoint is None else 0),'missing version/apply/backup/duplicate proof')
    record_numbers={id(record):index for index,record in records.items()}
    number=lambda record:record_numbers[id(record)]
    duplicate_number=number(duplicates[0]);last_apply=max(number(r) for r in applications.values())
    _require((original_checkpoint is not None or (number(backups[0])<duplicate_number
             and all(index['parent','original',i]['operation']<duplicate_number for i in range(1,n+1))))
             and all(duplicate_number<index['child','duplicate',i+1]['operation']<number(versions[i])<number(applications[i])
                     <index['child','applied',i+1]['operation'] for i in range(n))
             and all(index[role,stage,i]['operation']>last_apply for role,stage in
                     (('child','final'),('parent','parent'),('child','captured')) for i in range(1,n+1)),
             'backup/duplicate/version/application stages are out of order')
    backup=str(child/'BeforeTechnicalColor.drp')
    backup_proof = (original_checkpoint['project_backup']=={'path':backup,'sha256':outputs.get(backup)}
                    if original_checkpoint is not None else backups[0]['params'].get('path')==backup
                    and backups[0].get('artifact',{}).get('sha256')==outputs.get(backup)
                    and backups[0]['value'].get('with_stills_and_luts') is True)
    _require(backup in outputs and backup_proof
             and duplicates[0]['value'].get('id')==states['child']['structure']['id'], 'recovery/duplicate artifact differs')
    for i,row in enumerate(rows):
        applied=operation['applied'][i];proof=operation['parent_grade_readback'][i]
        original=index['parent','original',i+1]['drx'];parent=index['parent','parent',i+1]['drx']
        native=index['child','applied',i+1]['drx'];record=applications[i];template=record['params'].get('path')
        _require(applied.get('cut_index')==i+1 and applied.get('timeline_item_id')==row['timeline_item_id']
                 and applied.get('status')=='native_readback_verified' and applied.get('recipe')==prepared['cuts'][i]['recipe']
                 and applied.get('native_export')==native and template in outputs
                 and applied.get('proof',{}).get('template_sha256')==outputs[template]
                 and applied.get('grade_version')==versions[i]['params'].get('name')
                 and states['child']['grades'][row['timeline_item_id']]['item']['versions']['current']==
                     {'versionName':applied['grade_version'],'versionType':0},'applied cut/template/version proof differs')
        _require(proof.get('cut_index')==i+1 and proof.get('original_export')==original and proof.get('parent_export')==parent
                 and proof.get('original_sha256')==outputs[original] and proof.get('parent_sha256')==outputs[parent]
                 and isinstance(proof.get('canonical_grade_sha256'),str) and SHA.fullmatch(proof['canonical_grade_sha256']),
                 'parent grade preservation proof differs')
        if is_baseline:
            neutral = prepared['cuts'][i]['recipe'].get('preserve_neutral_grade') is True
            if neutral:
                _require(outputs[template] == outputs[original], 'neutral technical template differs from the original')
            for stage,entries in (('applied', operation['applied']), ('final', operation['final_grade_readback']),
                                  ('captured', operation['captured_grade_readback'])):
                entry = entries[i]
                path = index['child',stage,i+1]['drx']
                result = entry['proof']
                _require(entry['cut_index'] == i+1 and entry['native_export'] == path
                         and entry['timeline_item_id'] == row['timeline_item_id']
                         and result['template_sha256'] == outputs[template]
                         and result['native_export_sha256'] == outputs[path]
                         and result['native_readback_verified'] is True
                         and result['source_conversion_applied'] is (not neutral), 'technical stage readback differs from its bound export')
                recipe=prepared['cuts'][i]['recipe']
                if 'lut_sha256' in recipe:
                    _require(result.get('native_comparison')=='strict_dji_lut' and result.get('lut_sha256')==recipe['lut_sha256'],
                             'DJI native stage readback does not bind its technical LUT')
    frames=capture.get('frames');preview=Path(capture.get('frame_capture_receipt',''))
    _require(isinstance(frames,list) and len(frames)==3*n and operation.get('after_frames')==frames
             and capture.get('job_id')==child.name and capture.get('plan_sha256')==operation['plan_sha256']
             and capture.get('operation')=='frames' and capture.get('status')=='frames_ready_for_review'
             and capture.get('picture_verification')=='pending' and capture.get('final_film') is False
             and capture.get('picture_preview') is None and preview.parent.parent==child and preview.name=='operation.json'
             and str(preview) in outputs and str(child/'preview-current.json') in outputs
             and files.obj(preview,child)==capture,'capture receipt is incomplete')
    expected_frames=[{'path':r['artifact']['output']['path'],'cut_index':r['params']['item_index']+1,
                      'record_frame':r['params']['record_frame']} for r in captures]
    _require(frames==expected_frames and len({f['path'] for f in frames})==3*n
             and all(f['path'] in outputs and Path(f['path']).parent==preview.parent/'frames' for f in frames),
             'capture frames differ from verified native outputs')
    for i,row in enumerate(rows,1):
        _require([f['record_frame'] for f in frames if f['cut_index']==i]==
                 [row['start'],row['start']+row['duration']//2,row['start']+row['duration']-1], 'capture timing coverage differs')
    from scripts.openmontage_dji_color import require_technical_pixel_proofs
    require_technical_pixel_proofs(operation, prepared['cuts'], frames,
        [index['parent','original',i]['png'] for i in range(1,n+1)], outputs)
    _require(capture.get('review_timeline')=={k:states['child']['structure'][k] for k in ('id','name','start_frame','end_frame','start_timecode')}
             and capture.get('review_geometry')==[states['child']['inspection']['geometry'][r['timeline_item_id']] for r in rows]
             and len(capture.get('review_candidates',[]))==n,'capture geometry/candidate coverage differs')
    for batch in range(1,(n+14)//15+1):
        path=preview.parent/f'capture-{batch}.json'
        _require(str(path) in outputs,'missing native capture batch')
        files.obj(path,child,outputs[str(path)])


def bind_completed_color_child(workspace,plan_path,digest,*,_lease=None):
    """Validate closed file evidence without creating a client, files or approval."""
    try:
        return _bind_completed_color_child(workspace,plan_path,digest,_lease=_lease)
    except (OSError,KeyError,TypeError,IndexError,StopIteration) as error:
        raise ValueError('completed color child: incomplete or unsafe evidence') from error
