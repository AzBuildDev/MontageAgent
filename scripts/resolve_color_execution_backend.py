"""Separate source/parent state and full recovery backup for color execution.

The initial assembly attachment stays immutable. Child duplication and grading
are deliberately unavailable until their separate execution gates are present.
"""
from __future__ import annotations

import asyncio
import copy
import os
from pathlib import Path
import re
import uuid

from scripts.resolve_gallery_backend import OfficialGalleryBackend
from scripts.resolve_timeline_backend import OfficialTimelineBackend
from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _sha, _drp_artifact, MAX_EVENT
from scripts.resolve_task_backend import _read, task_backend, OFFICIAL

COLOR_TIMELINE_SELECTIONS = {
    ('timeline', 'select_owned_timeline'), ('timeline', 'select_owned_color_source')
}


class OfficialColorExecutionBackend(OfficialGalleryBackend):
    def __init__(self,workspace,plan_path,digest,prepared_path, *, retained_template_root=None):
        from scripts.openmontage_source_color_execution import load_prepared
        if task_backend(workspace,plan_path,digest)['backend']!=OFFICIAL:
            raise ValueError('color execution context requires the immutable official task route')
        job=Path(plan_path).parent
        prepared,prepared_sha=load_prepared(job,digest,str(prepared_path), retained_template_root=retained_template_root)
        super().__init__(workspace,plan_path,digest,prepared['inspection_receipt_path'])
        self.purpose='source_color_execution_context'
        self.directory=self.job/('native-official-color-execution-'+uuid.uuid4().hex)
        self.prepared_path=Path(prepared_path);self.prepared=copy.deepcopy(prepared);self.prepared_sha=prepared_sha
        self._bind_preparation()
        self.parent_id=self.work_id
        self.role_ids={'parent':self.parent_id,'source':self.source_id}
        self.role_states={};self.selection_intent=None;self.backup_intent=None;self.claimed_child=None

    def _bind_preparation(self):
        required_anchors={**self.anchors,**self.inputs}
        pointer=self._bound(self.job/'source-color-preparation-current.json')
        self._bound_file(self.prepared_path,self.prepared_sha)
        if (pointer!={'receipt_path':str(self.prepared_path),'receipt_sha256':self.prepared_sha}
                or self._bound(self.prepared_path)!=self.prepared
                or self.prepared.get('job_id')!=self.job.name or self.prepared.get('plan_sha256')!=self.digest
                or self.prepared.get('grade_applied') is not False or self.prepared.get('visual_verified') is not False):
            raise ValueError('color execution requires its exact current unexecuted preparation')
        journals=list(self.job.glob('native-official-color-preparation-*/business-result.json'))
        if len(journals)>64:raise ValueError('color preparation journal inventory exceeds bound')
        matches=[]
        wanted={'path':str(self.prepared_path),'sha256':self.prepared_sha}
        for path in journals:
            result=_read(path,MAX_EVENT)
            if result.get('preparation_receipt')==wanted:matches.append((path.parent,result))
        if len(matches)!=1:raise ValueError('color execution needs one closed official preparation')
        journal,result=matches[0];self._bound(journal/'business-result.json')
        binding=self._bound(journal/'binding.json');retired=self._bound(journal/'retired-authority.json')
        count=result.get('native_operations')
        if (binding.get('backend')!=OFFICIAL or binding.get('purpose')!='prepare_source_color'
                or binding.get('job_id')!=self.job.name or binding.get('plan_sha256')!=self.digest
                or retired.get('journal_directory')!=str(journal) or retired.get('job_id')!=self.job.name
                or retired.get('plan_sha256')!=self.digest or list(journal.glob('*.unknown.json'))
                or result.get('status')!='source_color_preparation_verified' or result.get('plan_sha256')!=self.digest
                or result.get('grade_applied') is not False or result.get('visual_verified') is not False
                or result.get('pointer_sha256')!=self.inputs[str(self.job/'source-color-preparation-current.json')]
                or type(count) is not int or count!=(2 if self.plan.get('source_index_kind')=='local_verified' else 0)):
            raise ValueError('color preparation is not a closed metadata-only operation')
        expected={f'operation-{i:04d}.{suffix}.json' for i in range(1,count+1)
            for suffix in ('prepared','dispatched','observed','verified','authority')}
        if {p.name for p in journal.glob('operation-*.json')}!=expected:
            raise ValueError('color preparation journal has unresolved or missing operations')
        artifacts=[]
        for i in range(1,count+1):
            records={suffix:self._bound(journal/f'operation-{i:04d}.{suffix}.json')
                for suffix in ('prepared','dispatched','observed','verified','authority')}
            p,v,o=records['prepared'],records['verified'],records['observed']
            artifact=v.get('artifact',{})
            exported=Path(p.get('params',{}).get('path',''))
            artifact_path=exported/'Info.fcpxml' if exported.is_dir() else exported
            if ((p.get('tool'),p.get('action'))!=('timeline','export')
                    or p.get('operation_id')!=f'operation-{i:04d}' or p.get('expected_context')!=self.expected_context
                    or any(p.get(k)!=value for k,value in binding.items())
                    or any(records['dispatched'].get(k)!=value or v.get(k)!=value for k,value in p.items())
                    or v.get('status')!='verified' or v.get('value')!=o.get('value') or v.get('readback')!=o.get('snapshot')
                    or any(records['authority'].get(k)!=value for k,value in {'job_id':self.job.name,'plan_sha256':self.digest,'operation_id':p['operation_id']}.items())
                    or artifact.get('format')!='fcpxml' or p.get('params',{}).get('format')!='fcpxml'
                    or exported.parent!=self.job/'live-source-clock-evidence'
                    or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',exported.name)
                    or str(artifact_path)!=artifact.get('path') or v.get('value',{}).get('success') is not True):
                raise ValueError('color preparation operations contradict their native readbacks')
            self._bound_file(Path(artifact['path']),artifact['sha256'])
            artifacts.append(artifact)
        anchors=result.get('input_anchors')
        if anchors!=required_anchors or result.get('artifacts')!=artifacts:
            raise ValueError('closed preparation has no input lineage')
        for path,sha in anchors.items():self._bound_file(path,sha)

    def _role(self,snapshot):
        found=[name for name,identifier in self.role_ids.items() if identifier==snapshot['context']['timeline_id']]
        if len(found)!=1 or snapshot['context']['project_id']!=self.owned_project_id:
            raise ValueError('color context is outside the exact registered source and parent')
        return found[0]

    @staticmethod
    def _without_view(snapshot):
        return {k:v for k,v in snapshot.items() if k!='view'}

    def _assert_live(self,snapshot):
        if not getattr(self,'role_states',None):
            return OfficialTimelineBackend._assert_live(self,snapshot)
        role=self._role(snapshot);known=self.role_states.get(role)
        self._check_scope(snapshot)
        if (snapshot.get('rendering') is not False or known is None
                or self._without_view(snapshot)!=self._without_view(known)):
            raise ValueError('registered color timeline state changed outside a verified operation')

    async def _snapshot(self, **kwargs):
        snapshot = await super()._snapshot(**kwargs)
        expected = kwargs.get('expected')
        source = {'project_id': self.owned_project_id, 'timeline_id': self.source_id}
        if expected != source or self.context == source or snapshot['view']['page'] != 'color':
            return snapshot

        # The shorter Source timeline can report its exclusive end first.
        # Resolve then clamps to the last actual Color frame without a seek.
        from scripts.resolve_capture_backend import color_page_intent
        last_frame = color_page_intent(snapshot).get('timecode')
        if last_frame is None:
            return snapshot
        settled = {**snapshot, 'view': {**snapshot['view'], 'timecode': last_frame}}
        for _ in range(6):
            await asyncio.sleep(.08)
            observed = await super()._snapshot(**kwargs)
            if observed == settled:
                return observed
            if observed != snapshot:
                raise ValueError('source timeline changed beyond its exclusive-end playhead clamp')
        raise ValueError('source timeline did not settle on its last valid Color frame')

    async def _script(self,tool,action,params,**kwargs):
        value=await super()._script(tool,action,params,**kwargs)
        if (tool,action)==('project_manager','export_recovery_project') and value[0].get('success') is True:
            path=Path(params['path']);previous=None;stable=0
            for _ in range(50):
                current=(path.stat().st_size,path.stat().st_mtime_ns) if path.is_file() else None
                stable=stable+1 if current is not None and current==previous else 0
                if stable>=2:break
                previous=current;await asyncio.sleep(.1)
            else:raise ValueError('full recovery backup did not settle within the bounded wait')
        return value

    def _validate(self,tool,action,params,snapshot,*,parent_export=False):
        key=tool,action
        if key not in COLOR_TIMELINE_SELECTIONS | {('project_manager','export_recovery_project')}:
            return super()._validate(tool,action,params,snapshot,parent_export=parent_export)
        self._check_anchors();self._assert_live(snapshot)
        if parent_export or snapshot!=self.metadata:
            raise ValueError('color context changed after its bound native read')
        if key in COLOR_TIMELINE_SELECTIONS:
            if params!=self.selection_intent:raise ValueError('color selection differs from its explicit native identity')
            target=next((row for row in snapshot['timelines'] if row['index']==params['index']),None)
            current=self._role(snapshot)
            if (target is None or target['id']!=params['timeline_id']
                    or {current,next((r for r,i in self.role_ids.items() if i==target['id']),None)}!={'source','parent'}):
                raise ValueError('color selection permits only an exact source/parent transition')
            if action=='select_owned_color_source' and target['id']!=self.source_id:
                raise ValueError('source-only selection cannot target the assembly timeline')
        else:
            if self._role(snapshot)!='parent' or params!=self.backup_intent:
                raise ValueError('full recovery backup requires the exact parent intent')
            path=Path(params['path']);owned=(path==self.directory/'RecoveryProject.drp'
                or self.claimed_child is not None and path==self.claimed_child/'BeforeTechnicalColor.drp')
            if (not owned or path.resolve()!=path or path.parent.resolve(strict=True)!=path.parent or os.path.lexists(path)):
                raise ValueError('full recovery backup target must be new and owned')
            if self.claimed_child is not None:self._check_claim(require_pristine=True)

    def _verify(self,tool,action,params,value,before,after,*,parent_export=False):
        if (tool,action) in COLOR_TIMELINE_SELECTIONS:
            if (value.get('success') is not True or value.get('timeline_id')!=params['timeline_id']
                    or after['context']!={'project_id':self.owned_project_id,'timeline_id':params['timeline_id']}
                    or after['view']['page']!=before['view']['page']
                    or (action!='select_owned_color_source' and after['view']['timecode']!=value.get('timecode'))
                    or (action=='select_owned_color_source' and not all(
                        isinstance(tc,str) and re.fullmatch(r'\d{2}:\d{2}:\d{2}[:;]\d{2}',tc)
                        for tc in (after['view']['timecode'],value.get('timecode'))))
                    or 'timecode' in params and after['view']['timecode']!=params['timecode']):
                raise ValueError('owned color selection did not roundtrip exact identity/playhead')
            role=self._role(after);known=self.role_states.get(role)
            if known is not None:
                if self._without_view(after)!=self._without_view(known):
                    raise ValueError('selected color timeline differs from its independent saved state')
            elif (role!='source' or after['structure']!=self.source_baseline
                    or any(after.get(k)!=before.get(k) for k in ('project','rendering','settings','inventory','timelines','gallery'))
                    or after['source_color']['media_properties']!=before['source_color']['media_properties']):
                raise ValueError('first source read differs from the original assembly source baseline')
            return None
        if (tool,action)==('project_manager','export_recovery_project'):
            if (after!=before or value.get('success') is not True or value.get('project_id')!=self.owned_project_id
                    or value.get('with_stills_and_luts') is not True):
                raise ValueError('full recovery backup changed native state or lacks its explicit full-export acknowledgement')
            path=Path(params['path']);info=path.stat()
            if (path.resolve(strict=True)!=path or path.is_symlink() or not path.is_file()
                    or info.st_uid!=os.getuid() or info.st_nlink!=1 or not 0<info.st_size<=128*1024*1024):
                raise ValueError('full recovery backup is not one bounded original local artifact')
            artifact=_drp_artifact(path,self.owned_project_id)
            return {**artifact,'kind':'full_native_project_recovery_export','with_stills_and_luts':True,
                'size_bytes':info.st_size,
                'restore_import_tested':False,
                'gallery_inventory':copy.deepcopy(before['gallery']),
                'content_scope':'native full-export flag plus project identity/CRC; no invented stills or LUT presence'}
        return super()._verify(tool,action,params,value,before,after,parent_export=parent_export)

    async def _write(self,*args,**kwargs):
        value=await super()._write(*args,**kwargs)
        self.role_states[self._role(self.metadata)]=copy.deepcopy(self.metadata)
        self.expected_context=copy.deepcopy(self.context)
        if args[:2] in COLOR_TIMELINE_SELECTIONS:
            self.selected_item_index=None;self.seek_intent=None
        return value

    def _check_claim(self,*,require_pristine=False):
        from scripts.openmontage_source_color_execution import FORMAT
        if (self.claimed_child is None or self.claimed_child.parent!=self.job.parent
                or not re.fullmatch(r'openmontage-app-[0-9a-f]{32}',self.claimed_child.name)
                or self.claimed_child==self.job or self.claimed_child.resolve(strict=True)!=self.claimed_child
                or not self.claimed_child.is_dir()):
            raise ValueError('color execution child must be a canonical claimed sibling directory')
        claim=self._bound(self.job/'source-color-execution-claim.json')
        if claim!={'child_job_id':self.claimed_child.name,'prepared_sha256':self.prepared_sha}:
            raise ValueError('color execution child differs from its immutable claim')
        operation=self.claimed_child/'source-color-operation.json'
        value=_read(operation,MAX_EVENT);pointer=_read(self.job/'source-color-execution-current.json')
        if (pointer!={'receipt_path':str(operation),'receipt_sha256':_sha(operation)}
                or value.get('format')!=FORMAT or value.get('status')!='started'
                or value.get('parent_job_id')!=self.job.name or value.get('plan_sha256')!=self.digest
                or value.get('receipt_path')!=str(operation) or value.get('prepared_receipt_path')!=str(self.prepared_path)
                or value.get('prepared_sha256')!=self.prepared_sha or value.get('visual_verified') is not False
                or self.claimed_child.resolve(strict=True)!=self.claimed_child):
            raise ValueError('color execution has no exact current started child operation')
        if require_pristine and (value.get('grade_applied') is not False or value.get('applied')!=[]
                or value.get('mutation_attempted') is True or 'working_timeline' in value):
            raise ValueError('recovery backup must precede child duplication or grade mutation')

    async def export_recovery_backup(self):
        if self.context!=self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('full recovery backup has no verified parent connection')
        self.backup_intent={'name':self.metadata['project']['name'],'path':str(self.directory/'RecoveryProject.drp'),
            'expected_project_id':self.owned_project_id}
        return await self._write('project_manager','export_recovery_project',self.backup_intent)

    async def __call__(self,tool,action,params=None):
        key=tool,action
        if key==('resolve_control','launch'):
            value=await super().__call__(tool,action,params)
            if not self.role_states:self.role_states['parent']=copy.deepcopy(self.metadata)
            return value
        if self.metadata is None or self.context!=self.expected_context or self.unknown:
            raise ValueError('color execution context is unverified or has an unknown outcome')
        if key==('timeline','list'):
            compile_production_action(tool,action,{} if params is None else params,self.context)
            return {'timelines':copy.deepcopy(self.metadata['timelines'])}
        if key==('timeline','set_current'):
            compile_production_action(tool,action,params,self.context,preflight={})
            rows=[r for r in self.metadata['timelines'] if r['index']==params['index']]
            if len(rows)!=1 or rows[0]['id'] not in self.role_ids.values():
                raise ValueError('requested color timeline index is outside the registered identities')
            target=rows[0];role=next(r for r,i in self.role_ids.items() if i==target['id'])
            self.selection_intent={'index':target['index'],'timeline_id':target['id']}
            selection='select_owned_timeline'
            if role=='source':
                start=self.source_baseline.get('start_timecode')
                if not isinstance(start,str) or not re.fullmatch(r'\d{2}:\d{2}:\d{2}[:;]\d{2}',start):
                    raise ValueError('source timeline has no verified start timecode')
                # Resolve can clamp the outgoing assembly playhead to the
                # shorter Source timeline. Its export needs no seek.
                selection='select_owned_color_source'
            elif role in self.role_states:
                self.selection_intent['timecode']=self.role_states[role]['view']['timecode']
            compile_production_action('timeline',selection,self.selection_intent,self.context,preflight={})
            return await self._write('timeline',selection,self.selection_intent)
        if key==('project_manager','export_project'):
            if (not isinstance(params,dict) or set(params)!={'name','path','with_stills_and_luts'}
                    or params['with_stills_and_luts'] is not True or params['name']!=self.metadata['project']['name']):
                raise ProductionActionError('color execution requires its exact full-stills recovery backup')
            path=Path(params['path']);child=path.parent
            if (child.parent!=self.job.parent or not re.fullmatch(r'openmontage-app-[0-9a-f]{32}',child.name)
                    or child==self.job or path.name!='BeforeTechnicalColor.drp'):
                raise ValueError('color backup path must match the exact claimed child')
            self.claimed_child=child;self._check_claim(require_pristine=True)
            self.backup_intent={'name':params['name'],'path':str(path),'expected_project_id':self.owned_project_id}
            return await self._write('project_manager','export_recovery_project',self.backup_intent)
        return await super().__call__(tool,action,params)
