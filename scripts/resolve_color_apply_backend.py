"""Claim-bound source-color execution on one recoverable owned duplicate.

The public source-color route uses this exact claim-bound adapter. Execution
never approves the resulting picture or reuses an initial assembly attachment
for a derived child.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import os
from pathlib import Path
import re
import stat
import uuid

from scripts.resolve_color_execution_backend import OfficialColorExecutionBackend
from scripts.resolve_capture_backend import OfficialCaptureBackend
from scripts.resolve_official_mcp import OfficialProtocolError, operation_failure_evidence
from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _event, _sha, MAX_EVENT
from scripts.resolve_task_backend import _read, _binding, PIN, OFFICIAL, task_backend
from scripts.resolve_backend import _create, canonical


EMPTY_NATIVE_VERSION_REPLY = {
    'kind': 'official_protocol_error',
    'diagnostic': {'reason': 'official_script_error', 'exception_type': None,
                   'error_sha256': hashlib.sha256(b'').hexdigest(), 'reported_fixed_assertion': None},
}


def verify_added_local_version(before, after, params):
    """Prove only the bound timeline item acquired its requested version."""
    identity = params['timeline_item_id']
    index = params['item_index']
    rows = _video_rows(before)
    if (params.get('track_type') != 'video' or type(params.get('track_index')) is not int
            or params['track_index'] != 1 or type(index) is not int or not 0 <= index < len(rows)
            or rows[index]['timeline_item_id'] != identity
            or rows[index]['media_pool_item_id'] != params['media_pool_item_id']):
        raise ValueError('new local grade version target differs from its bound item')
    current = {'versionName': params['name'], 'versionType': 0}
    prior = before['grades'][identity]['item']['versions']
    actual = after['grades'][identity]['item']['versions']
    old_names, names = prior['local'], actual['local']
    if (not isinstance(old_names, list) or not isinstance(names, list)
            or params['expected_version'] != prior['current'] or params['name'] in old_names
            or type(prior['current'].get('versionType')) is not int
            or type(actual['current'].get('versionType')) is not int
            or any(not isinstance(name,str) or not name for name in old_names+names)
            or len(names) != len(old_names) + 1 or len(names) != len(set(names))
            or set(names) != set(old_names) | {params['name']}
            or actual != {**prior, 'local': names, 'current': current}):
        raise ValueError('new local grade version was not uniquely selected')
    expected = copy.deepcopy(before)
    expected['grades'][identity]['item']['versions'] = actual
    if after != expected:
        raise ValueError('grade operation changed another grade/group/layout/timeline field')
    return current


def _video_rows(snapshot):
    return [row for track in snapshot['structure']['tracks']['video']['tracks'] for row in track['items']]


def duplicate_shape(structure):
    if not isinstance(structure,dict) or not {'id','name','tracks'}<=set(structure) or not isinstance(structure['tracks'],dict):
        raise ValueError('color duplicate has no complete native structure')
    value=copy.deepcopy(structure);value.pop('id');value.pop('name')
    for group in value['tracks'].values():
        for track in group['tracks']:
            for row in track['items']:row.pop('timeline_item_id')
    return value


class OfficialColorApplyBackend(OfficialColorExecutionBackend):
    async def dci_roundtrip_basis(self, cut_index, candidate, stage, native_export, native_sha256):
        """Derive DCI evidence only from this owned child and prepared cut."""
        from scripts.resolve_source_color_backend import derive_dci_basis
        if (type(cut_index) is not int or cut_index < 1 or not isinstance(candidate, dict)
                or self.metadata is None or self.unknown or self.context != self.expected_context
                or self._role(self.metadata) != 'child' or cut_index > len(self.prepared['cuts'])):
            raise ValueError('DCI roundtrip requires the current owned color child')
        self._check_claim(); self._check_anchors()
        cut = self.prepared['cuts'][cut_index - 1]
        if cut.get('cut_index') != cut_index or candidate.get('item_index', cut_index - 1) != cut_index - 1:
            raise ValueError('DCI roundtrip cut locator differs from its prepared position')
        export = self.exports.get(('child', stage, cut_index - 1)) if stage in {'applied', 'final', 'captured'} else None
        pinned = self.execution_files.get(native_export)
        if (not export or export['drx'] != native_export or not pinned
                or pinned['sha256'] != native_sha256 or _sha(Path(native_export)) != native_sha256):
            raise ValueError('DCI basis must bind the current stage and pinned native export')
        params = {'track_type':'video', 'track_index':1, 'item_index':cut_index - 1,
                  'timeline_item_id':candidate.get('timeline_item_id'),
                  'media_pool_item_id':candidate.get('media_pool_item_id'),
                  'path':cut['source_binding']['source_path']}
        observed = await self.observe_dci_basis(params)
        self._check_claim(); self._check_anchors()
        basis = derive_dci_basis(self.prepared, cut, candidate, observed)
        path = self.claimed_child / ('dci-basis-' + uuid.uuid4().hex + '.json')
        _event(path, {'format':'montage-official-dci-basis-1', 'plan_sha256':self.digest,
            'prepared_sha256':self.prepared_sha, 'cut_index':cut_index, 'context':self.expected_context,
            'snapshot_sha256':hashlib.sha256(canonical(self.metadata)).hexdigest(),
            'candidate':candidate, 'observation':observed, 'basis':basis,
            'stage':stage, 'native_export':native_export, 'native_export_sha256':native_sha256,
            'visual_verified':False, 'final_film':False})
        digest = self._pin_file(path)
        self.dci_basis_records.append({'path':str(path), 'sha256':digest, 'cut_index':cut_index,
            'timeline_item_id':candidate['timeline_item_id'], 'stage':stage,
            'native_export':native_export, 'native_export_sha256':native_sha256})
        self._check_claim(); self._check_anchors()
        return basis

    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self._initialize_application()

    def _initialize_application(self):
        self.purpose='apply_source_color'
        self.timeline_rows=None;self.execution_files={};self.exports={};self.export_key=None
        self.templates={};self.versions=set();self.applied=set();self.backup_verified=False
        self.duplicate_intent=None;self.grade_intent=None;self.frame_intent=None;self.capture_output=None
        self.publication_expected=None
        self.publication_sha=None
        self.dci_basis_records=[]
        self.captured_frames=[];self.captured_candidates=[];self.capture_receipts=[]
        self.original_checkpoint=None
        self.applied_prefix=None
        self.operation_offset=0

    def adopt_original_checkpoint(self, checkpoint, child):
        """Pin original files to the same claim before permitting duplication."""
        if (self.original_checkpoint is not None or self.backup_verified or self.exports
                or self.role_ids.get('child') is not None or self.metadata != checkpoint['snapshot']
                or self.prepared_sha != checkpoint['prepared_sha256'] or child.name != checkpoint['failed_child_job_id']):
            raise ValueError('checkpoint does not match the current original timeline')
        self.claimed_child = child
        backup = checkpoint['project_backup']
        if self._pin_file(backup['path']) != backup['sha256']:
            raise ValueError('original project backup changed after verification')
        for index, export in enumerate(checkpoint['originals']):
            entry = {'operation': None}
            for artifact in export['artifacts']:
                kind, path = artifact['format'], artifact['path']
                if self._pin_file(path, image=kind == 'png') != artifact['sha256']:
                    raise ValueError('original grade export changed after verification')
                entry[kind] = path
            self.exports['parent', 'original', index] = entry
        self._need_exports('parent', 'original')
        self.backup_verified = True
        self.original_checkpoint = checkpoint

    def claim_original_continuation(self):
        self._check_anchors()
        path = self.job / 'source-color-original-continuation.json'
        adoption = self.directory / 'original-color-continuation.json'
        _event(path, {'journal_directory': str(self.directory), 'adoption_sha256': _sha(adoption)})
        self._bound(path)

    def _check_anchors(self):
        super()._check_anchors()
        if hasattr(self,'prepared') and _read(self.prepared_path,MAX_EVENT)!=self.prepared:
            raise ValueError('cached color preparation changed after binding')
        for path,entry in getattr(self,'execution_files',{}).items():
            file=Path(path);info=file.stat()
            if (file.resolve(strict=True)!=file or info.st_uid!=os.getuid() or info.st_nlink!=1
                    or (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns)!=entry['stamp']
                    or not entry['image'] and _sha(file)!=entry['sha256']):
                raise ValueError('claimed execution artifact changed after verification')

    def _pin_file(self,path,*,readonly=False,image=False):
        path=Path(path);info=path.stat()
        if (self.claimed_child is None or not path.is_relative_to(self.claimed_child)
                or path.resolve(strict=True)!=path or not path.is_file() or path.is_symlink()
                or info.st_uid!=os.getuid() or info.st_nlink!=1 or not 0<info.st_size<=128*1024*1024
                or readonly and stat.S_IMODE(info.st_mode)&0o222):
            raise ValueError('execution file must be one bounded original claimed-child artifact')
        entry={'sha256':_sha(path),'stamp':(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns),'image':image}
        old=self.execution_files.get(str(path))
        if old is not None and old!=entry:raise ValueError('verified execution file cannot be replaced')
        self.execution_files[str(path)]=entry
        return entry['sha256']

    def _check_scope(self,snapshot):
        if 'child' not in getattr(self,'role_ids',{}):return super()._check_scope(snapshot)
        if (snapshot['context']['project_id']!=self.owned_project_id or snapshot['timelines']!=self.timeline_rows
                or self._check_inventory(snapshot)!=self.media):
            raise ValueError('owned color project/timeline/media inventory changed')

    def _check_output_folder(self,folder):
        self._check_claim()
        prefix=re.escape(getattr(self,'export_folder_prefix',''))
        match=re.fullmatch(prefix+r'(original|duplicate|applied|final|parent|captured)-grade-([1-9][0-9]*)',folder.name)
        if (match is None or folder.parent!=self.claimed_child or folder.resolve(strict=True)!=folder
                or not folder.is_dir() or list(folder.iterdir()) or self.selected_item_index is None
                or int(match[2])!=self.selected_item_index+1):
            raise ValueError('grade export must select its exact empty claimed stage/cut folder')
        stage=match[1];role=self._role(self.metadata);index=self.selected_item_index
        if ((role=='parent' and stage not in {'original','parent'})
                or (role=='child' and stage not in {'duplicate','applied','final','captured'})
                or role=='source' or (role,stage,index) in self.exports):
            raise ValueError('grade export stage does not belong to its registered timeline')
        if stage=='original' and 'child' in self.role_ids:raise ValueError('original grades must precede duplication')
        if stage in {'applied','final','parent','captured'} and index not in self.applied:
            raise ValueError('post-application export has no verified native apply')
        if stage in {'final','parent','captured'} and len(self.applied)!=len(self.plan['shots']):
            raise ValueError('final grade exports require every cut to be applied first')
        if stage=='parent':self._need_exports('child','final')
        if stage=='captured' and len(self.captured_frames)!=3*len(self.plan['shots']):
            raise ValueError('captured grade exports require every after-frame triplet')
        if stage=='duplicate' and index in self.versions:raise ValueError('duplicate originals must precede local versions')
        self.export_key=(role,stage,index)

    def _need_exports(self,role,stage):
        if any((role,stage,i) not in self.exports for i in range(len(self.plan['shots']))):
            raise ValueError('all cuts require their independently verified grade exports')

    def _row(self,params):
        if (params.get('track_type')!='video' or type(params.get('track_index')) is not int
                or params.get('track_index')!=1 or type(params.get('item_index')) is not int):
            raise ValueError('color item locator must select the owned video track')
        rows=_video_rows(self.metadata);index=params['item_index']
        if not 0<=index<len(rows):raise ValueError('color item index is outside the current child')
        return rows[index]

    def _grade_params(self,params):
        row=self._row(params);version=self.metadata['grades'][row['timeline_item_id']]['item']['versions']['current']
        return {**{k:params[k] for k in ('track_type','track_index','item_index')},
            'timeline_item_id':row['timeline_item_id'],'media_pool_item_id':row['media_pool_item_id'],
            'expected_version':copy.deepcopy(version)}

    def _version_name(self):
        return ('OpenMontage Natural ' if self.prepared.get('look')=='natural_sdr' else 'OpenMontage Technical ')+self.claimed_child.name[-12:]

    async def _pin_templates(self, *, pristine=True):
        from scripts.openmontage_source_color_execution import verify_native
        from scripts.source_color_registry import TECHNICAL_LOOK
        self._check_claim(require_pristine=pristine);self._need_exports('parent','original')
        natural=self.prepared.get('look')=='natural_sdr'
        for i,cut in enumerate(self.prepared['cuts']):
            recipe=cut['recipe'];original=self.exports['parent','original',i]['drx']
            row=_video_rows(self.role_states['parent'])[i]
            await asyncio.to_thread(verify_native,'neutral',original,str(row['start']+row['duration']//2))
            neutral = self.prepared.get('look') == TECHNICAL_LOOK and recipe.get('preserve_neutral_grade') is True
            path=self.claimed_child/((str(i+1) if natural or neutral else recipe['profile'])+'.approved.drx')
            digest=self._pin_file(path,readonly=True)
            if natural:
                conversion=recipe.get('source_conversion')
                if conversion is None:await asyncio.to_thread(verify_native,'natural-authored',original,str(path))
                else:
                    base=self.claimed_child/(str(i+1)+'.source-cst.drx')
                    if self._pin_file(base,readonly=True)!=conversion['sha256']:
                        raise ValueError('authored source conversion differs from the approved recipe')
                    await asyncio.to_thread(verify_native,'composite-authored',str(base),str(path),recipe['profile'])
            elif digest != (self.execution_files[original]['sha256'] if neutral else recipe['sha256']):
                raise ValueError('pinned technical template differs from its approved recipe or original neutral grade')
            described=await asyncio.to_thread(verify_native,'describe',str(path))
            if type(described.get('nodes')) is not int or not 1<=described['nodes']<=64:
                raise ValueError('pinned template has no bounded parsed node count')
            self.templates[i]={'path':str(path),'sha256':digest,'nodes':described['nodes']}

    def _validate(self,tool,action,params,snapshot,*,parent_export=False):
        key=tool,action
        if key==('timeline','select_owned_timeline'):
            self._check_anchors();self._assert_live(snapshot)
            target=next((r for r in snapshot['timelines'] if r['index']==params['index']),None)
            target_role=next((r for r,i in self.role_ids.items() if i==params['timeline_id']),None)
            if (parent_export or snapshot!=self.metadata or params!=self.selection_intent or target is None
                    or target['id']!=params['timeline_id']
                    or {self._role(snapshot),target_role} not in ({'source','parent'},{'parent','child'})):
                raise ValueError('color timeline selection violates its registered role transition')
            return
        if key==('timeline','export'):
            if self._role(snapshot)=='parent':return super()._validate(tool,action,params,snapshot,parent_export=parent_export)
            self._check_claim();self._check_anchors();self._assert_live(snapshot)
            path=Path(params['path'])
            if (parent_export or snapshot!=self.metadata or self._role(snapshot)!='child'
                    or params.get('format')!='fcpxml' or path.parent!=self.claimed_child/'live-source-clock-evidence'
                    or path.parent.resolve(strict=True)!=path.parent or path.resolve()!=path or os.path.lexists(path)
                    or not re.fullmatch(r'native-source-clock-[0-9a-f]{32}\.fcpxml',path.name)):
                raise ValueError('child source clock export must remain fresh and exactly scoped')
            return
        if key==('timeline','capture_frame'):
            if self._role(snapshot)!='child':raise ValueError('only the owned child can capture after frames')
            self._check_claim();self._need_exports('child','final')
            return OfficialCaptureBackend._validate(self,tool,action,params,snapshot,parent_export=parent_export)
        if key not in {('timeline','duplicate_color_child'),('timeline_item_color','add_bound_local_version'),
                ('timeline_item_color','apply_bound_drx'),('project_manager','save')}:
            return super()._validate(tool,action,params,snapshot,parent_export=parent_export)
        self._check_claim();self._check_anchors();self._assert_live(snapshot)
        if parent_export or snapshot!=self.metadata:raise ValueError('color execution state changed before dispatch')
        if key==('timeline','duplicate_color_child'):
            self._check_claim(require_pristine=True);self._need_exports('parent','original')
            if (params!=self.duplicate_intent or self._role(snapshot)!='parent' or 'child' in self.role_ids
                    or not self.backup_verified or set(self.templates)!=set(range(len(self.plan['shots'])))
                    or str(snapshot['settings'].get('nodeStackLayers'))!='1'):
                raise ValueError('color child requires a full backup, all original grades and pinned templates')
        elif key==('project_manager','save'):
            self._need_exports('child','captured');self._need_exports('parent','parent')
            if self._role(snapshot)!='child' or len(self.applied)!=len(self.plan['shots']):
                raise ValueError('color project save precedes complete native readback')
        else:
            if self._role(snapshot)!='child' or params!=self.grade_intent or snapshot['view']['page']!='color':
                raise ValueError('grade operation requires its exact bound Color-page child target')
            row=self._row(params);index=params['item_index']
            if (params['timeline_item_id']!=row['timeline_item_id'] or params['media_pool_item_id']!=row['media_pool_item_id']
                    or params['expected_version']!=snapshot['grades'][row['timeline_item_id']]['item']['versions']['current']
                    or str(snapshot['settings'].get('nodeStackLayers'))!='1'):
                raise ValueError('grade target, version or node layer differs from its exact readback')
            if key[1]=='add_bound_local_version':
                if (index in self.versions or ('child','duplicate',index) not in self.exports or params['name']!=self._version_name()
                        or params['name'] in snapshot['grades'][row['timeline_item_id']]['item']['versions']['local']):
                    raise ValueError('recoverable local version has no unique verified duplicate grade')
            elif (index not in self.versions or index in self.applied or index not in self.templates or params['path']!=self.templates[index]['path']
                    or params['expected_nodes']!=self.templates[index]['nodes']
                    or params['expected_version']!={'versionName':self._version_name(),'versionType':0}):
                raise ValueError('DRX apply requires its unused verified local version and exact pinned template')

    def _verify(self,tool,action,params,value,before,after,*,parent_export=False):
        key=tool,action
        if key==('timeline','duplicate_color_child'):
            added=[r for r in after['timelines'] if r['id'] not in {x['id'] for x in before['timelines']}]
            target=added[0] if len(added)==1 else None
            expected=copy.deepcopy(before);expected['timelines']=after['timelines']
            child=value.get('child_structure',{})
            acknowledgement=value.get('acknowledgement')
            if acknowledgement is not None and acknowledgement != {
                    'basis':'two_exact_native_readbacks','dispatch_failure':EMPTY_NATIVE_VERSION_REPLY,
                    'snapshot_sha256':hashlib.sha256(canonical(after)).hexdigest()}:
                raise ValueError('color duplicate changed after its independent readback')
            ids=[r['timeline_item_id'] for group in child.get('tracks',{}).values() for t in group['tracks'] for r in t['items']]
            old_ids={r['timeline_item_id'] for state in (before['structure'],self.source_baseline) for group in state['tracks'].values() for t in group['tracks'] for r in t['items']}
            if (value.get('success') is not True or target is None or len(after['timelines'])!=len(before['timelines'])+1
                    or after['timelines'][:-1]!=before['timelines'] or target['index']!=len(after['timelines'])
                    or target['id']!=value.get('id') or target['name']!=params['name'] or child.get('id')!=target['id']
                    or child.get('name')!=params['name'] or value.get('original_id')!=self.parent_id
                    or value.get('source_before')!=before['structure'] or value.get('source_after')!=before['structure']
                    or after!=expected or duplicate_shape(child)!=duplicate_shape(before['structure'])
                    or len(ids)!=len(set(ids)) or any(not isinstance(i,str) or not i or i in old_ids for i in ids)):
                raise ValueError('color duplicate failed exact parent preservation/new child identity/range proof')
            return {'kind':'owned_color_child','timeline':target,'structure':child}
        if key in {('timeline_item_color','add_bound_local_version'),('timeline_item_color','apply_bound_drx')}:
            identity=params['timeline_item_id'];expected=copy.deepcopy(before)
            if (value.get('success') is not True or value.get('timeline_item_id')!=identity):
                raise ValueError('grade operation has no exact native target acknowledgement')
            old=before['grades'][identity]['item'];actual=after['grades'][identity]['item']
            if key[1]=='add_bound_local_version':
                acknowledgement=value.get('acknowledgement')
                if acknowledgement is not None and (
                        not isinstance(acknowledgement,dict) or acknowledgement.get('snapshot_sha256')
                        !=hashlib.sha256(canonical(after)).hexdigest()):
                    raise ValueError('local version changed after independent readback')
                if value.get('version')!=verify_added_local_version(before,after,params):
                    raise ValueError('new local grade version was not uniquely selected')
                return None
            else:
                if (actual['versions']!=old['versions'] or value.get('path')!=params['path']
                        or value.get('source')!='item' or value.get('version')!=params['expected_version']
                        or actual['node_graph']['num_nodes']!=params['expected_nodes']):
                    raise ValueError('DRX apply changed its local version or target path')
                expected['grades'][identity]['item']['node_graph']=copy.deepcopy(actual['node_graph'])
            if after!=expected:raise ValueError('grade operation changed another grade/group/layout/timeline field')
            return None
        if key==('timeline','capture_frame'):
            return OfficialCaptureBackend._verify(self,tool,action,params,value,before,after,parent_export=parent_export)
        if key==('project_manager','save'):
            if value.get('success') is not True or after!=before:raise ValueError('color save changed native state')
            return None
        return super()._verify(tool,action,params,value,before,after,parent_export=parent_export)

    async def _script(self,tool,action,params,**kwargs):
        if (tool,action)==('timeline','capture_frame'):
            return await OfficialCaptureBackend._script(self,tool,action,params,**kwargs)
        try:
            return await super()._script(tool,action,params,**kwargs)
        except OfficialProtocolError as error:
            before=kwargs.get('preflight')
            failure=operation_failure_evidence(error)
            if ((tool,action)==('timeline','duplicate_color_child') and before is not None
                    and before==self.metadata and before['context']==self.context and failure==EMPTY_NATIVE_VERSION_REPLY):
                self._check_claim(require_pristine=True)
                self._check_anchors()
                after=await self._snapshot(expected=self.context)
                added=after['timelines'][len(before['timelines']):]
                if len(added)!=1 or after['timelines'][:-1]!=before['timelines'] or added[0]['name']!=params['name']:
                    raise ValueError('lost duplicate acknowledgement has no unique owned child') from error
                target=added[0]
                locate={'index':target['index'],'timeline_id':target['id'],'name':target['name']}
                observation=('timeline','observe_color_duplicate',locate)
                actual,context,_=await super()._script(*observation)
                repeated,repeated_context,_=await super()._script(*observation)
                if (context!=self.context or repeated_context!=context or repeated!=actual
                        or await self._snapshot(expected=self.context)!=after):
                    raise ValueError('lost duplicate acknowledgement readback is unstable') from error
                value={**actual,'success':True,'source_before':before['structure'],
                       'acknowledgement':{'basis':'two_exact_native_readbacks','dispatch_failure':failure,
                                          'snapshot_sha256':hashlib.sha256(canonical(after)).hexdigest()}}
                self._verify(tool,action,params,value,before,after)
                return value,context,compile_production_action(tool,action,params,context,preflight=before)[2]
            if ((tool,action)!=('timeline_item_color','add_bound_local_version') or before is None
                    or before!=self.metadata or before['context']!=self.context or failure!=EMPTY_NATIVE_VERSION_REPLY):
                raise
            # An empty reply after AddVersion has been observed with a
            # successful mutation. Read the bound timeline twice and never
            # send AddVersion again, even if it appears not to have run.
            self._check_claim()
            self._check_anchors()
            after=await self._snapshot(expected=self.context)
            if after!=await self._snapshot(expected=self.context):
                raise ValueError('local version readback is unstable') from error
            value={'success':True,'timeline_item_id':params['timeline_item_id'],
                   'version':{'versionName':params['name'],'versionType':0},
                   'acknowledgement':{'basis':'two_exact_native_readbacks','dispatch_failure':failure,
                                      'snapshot_sha256':hashlib.sha256(canonical(after)).hexdigest()}}
            self._verify(tool,action,params,value,before,after)
            return value,self.context,compile_production_action(tool,action,params,self.context,preflight=before)[2]

    async def _write(self,tool,action,params,**kwargs):
        value=await super()._write(tool,action,params,**kwargs)
        record=_read(self.directory/f'operation-{self.sequence:04d}.verified.json',MAX_EVENT)
        key=tool,action
        if key==('project_manager','export_recovery_project') and self.claimed_child is not None:
            if self._pin_file(params['path'])!=record['artifact']['sha256']:
                raise ValueError('recovery backup changed after its native verification')
            self.backup_verified=True
        elif key==('timeline','duplicate_color_child'):
            artifact=record['artifact'];child=artifact['timeline'];structure=artifact['structure']
            self.role_ids['child']=child['id'];self.work_id=child['id'];self.timeline_rows=copy.deepcopy(self.metadata['timelines'])
            for state in self.role_states.values():state['timelines']=copy.deepcopy(self.timeline_rows)
            state=copy.deepcopy(self.role_states['parent']);state['context']['timeline_id']=child['id'];state['structure']=structure
            mapping={old['timeline_item_id']:new['timeline_item_id'] for old,new in zip(_video_rows(self.role_states['parent']),_video_rows(state))}
            state['inspection']['geometry']={mapping[i]:copy.deepcopy(g) for i,g in state['inspection']['geometry'].items()}
            state['grades']={mapping[i]:copy.deepcopy(g) for i,g in state['grades'].items()}
            for identity,grade in state['grades'].items():grade['item']['id']=identity
            self.role_states['child']=state
        elif key==('gallery_stills','export_grade'):
            if self.export_key is None:raise ValueError('grade export has no stage ledger target')
            files={a['format']:a for a in record['artifact']['artifacts']}
            for kind,item in files.items():self._pin_file(item['path'],image=kind=='png')
            self.exports[self.export_key]={'drx':files['drx']['path'],'png':files['png']['path'],
                                           'operation':self.operation_offset+self.sequence}
            self.export_key=None
        elif key==('timeline_item_color','add_bound_local_version'):self.versions.add(params['item_index'])
        elif key==('timeline_item_color','apply_bound_drx'):self.applied.add(params['item_index'])
        elif key==('timeline','capture_frame'):
            self._pin_file(record['artifact']['output']['path'],image=True)
            self.captured_frames.append({'path':record['artifact']['output']['path'],
                'cut_index':params['item_index']+1,'record_frame':params['record_frame']})
        elif key==('timeline','export'):
            artifact=record['artifact']
            if self._role(self.metadata)=='child':self._pin_file(artifact['path'])
            else:self._bound_file(artifact['path'],artifact['sha256'])
        return value

    def _capture_job(self):
        self._check_claim();self._need_exports('child','final')
        if self._role(self.metadata)!='child':raise ValueError('after-frame capture requires the registered child')
        return self.claimed_child

    def _candidates(self,params):return OfficialCaptureBackend._candidates(self,params)

    async def before_publish(self,child,variant,plan,operation,capture):
        from scripts.resolve_internal_transport import client_code_sha256
        self._check_claim();self._check_anchors()
        for role,stage in [('parent','original'),('child','duplicate'),('child','applied'),('child','final'),('parent','parent'),('child','captured')]:
            self._need_exports(role,stage)
        if (not self.backup_verified or str(child/'BeforeTechnicalColor.drp') not in self.execution_files
                or 'source' not in self.role_states
                or any(entry[k] not in self.execution_files for entry in self.exports.values() for k in ('drx','png'))):
            raise ValueError('color publication has no complete backup/source/export file evidence')
        proofs=operation.get('parent_grade_readback')
        if not isinstance(proofs,list) or len(proofs)!=len(self.plan['shots']):
            raise ValueError('color publication requires canonical parent grade readbacks for every cut')
        for i,proof in enumerate(proofs):
            original=self.exports['parent','original',i]['drx'];parent=self.exports['parent','parent',i]['drx']
            if (proof.get('cut_index')!=i+1 or proof.get('original_export')!=original or proof.get('parent_export')!=parent
                    or proof.get('original_sha256')!=self.execution_files[original]['sha256']
                    or proof.get('parent_sha256')!=self.execution_files[parent]['sha256']
                    or not isinstance(proof.get('canonical_grade_sha256'),str)
                    or not re.fullmatch(r'[0-9a-f]{64}',proof['canonical_grade_sha256'])):
                raise ValueError('parent grade readback proof does not bind its exact verified exports')
        applied=operation.get('applied')
        if not isinstance(applied,list) or len(applied)!=len(self.plan['shots']):
            raise ValueError('color publication needs every native application receipt')
        from scripts.source_color_registry import TECHNICAL_LOOK
        technical = self.prepared.get('look') == TECHNICAL_LOOK
        if technical or self.prepared.get('look') == 'natural_sdr':
            for stage, entries in (('applied', applied), ('final', operation.get('final_grade_readback')),
                                   ('captured', operation.get('captured_grade_readback'))):
                if not isinstance(entries, list) or len(entries) != len(self.plan['shots']):
                    raise ValueError('natural grade publication requires all three stage readbacks')
                for i, (entry, row) in enumerate(zip(entries, _video_rows(self.metadata))):
                    export = self.exports['child',stage,i]['drx']; digest = self.execution_files[export]['sha256']
                    proof = entry.get('proof', {}); comparison = proof.get('native_comparison')
                    converted = self.prepared['cuts'][i]['recipe'].get('preserve_neutral_grade') is not True
                    if (entry.get('cut_index') != i+1 or entry.get('timeline_item_id') != row['timeline_item_id']
                            or entry.get('native_export') != export or proof.get('native_export_sha256') != digest
                            or proof.get('template_sha256') != self.templates[i]['sha256']
                            or proof.get('native_readback_verified') is not True
                            or (technical and proof.get('source_conversion_applied') is not converted)
                            or (not technical and comparison not in {'strict','registered_dci'})):
                        raise ValueError('grade stage readback does not bind its native export and recipe')
                    recipe = self.prepared['cuts'][i]['recipe']
                    if 'lut_sha256' in recipe and (comparison != 'strict_dji_lut' or proof.get('lut_sha256') != recipe['lut_sha256']):
                        raise ValueError('DJI native grade proof does not bind its technical LUT')
                    if comparison == 'registered_dci':
                        records = [r for r in self.dci_basis_records if r['cut_index'] == i+1
                            and r['timeline_item_id'] == row['timeline_item_id'] and r['stage'] == stage
                            and r['native_export'] == export and r['native_export_sha256'] == digest]
                        if len(records) != 1:
                            raise ValueError('DCI grade stage requires exactly one bound native basis')
                        record = records[0]; path = record['path']
                        if (path not in self.execution_files or _sha(Path(path)) != record['sha256']
                                or self.execution_files[path]['sha256'] != record['sha256']):
                            raise ValueError('DCI grade stage basis evidence changed')
                        evidence = _read(Path(path), MAX_EVENT)
                        if (evidence.get('stage') != stage or evidence.get('native_export') != export
                                or evidence.get('native_export_sha256') != digest or evidence.get('cut_index') != i+1
                                or evidence.get('candidate', {}).get('timeline_item_id') != row['timeline_item_id']
                                or evidence.get('plan_sha256') != self.digest or evidence.get('prepared_sha256') != self.prepared_sha):
                            raise ValueError('DCI grade stage basis evidence does not bind its export')
        for i,(entry,row) in enumerate(zip(applied,_video_rows(self.metadata))):
            current=self.metadata['grades'][row['timeline_item_id']]['item']['versions']['current']
            if (entry.get('cut_index')!=i+1 or entry.get('timeline_item_id')!=row['timeline_item_id']
                    or entry.get('grade_version')!=self._version_name() or entry.get('status')!='native_readback_verified'
                    or entry.get('recipe')!=self.prepared['cuts'][i]['recipe']
                    or entry.get('native_export')!=self.exports['child','applied',i]['drx']
                    or entry.get('proof',{}).get('template_sha256')!=self.templates[i]['sha256']
                    or current!={'versionName':self._version_name(),'versionType':0}):
                raise ValueError('color application receipt differs from its selected local version/template/export')
        if (child!=self.claimed_child or self._role(self.metadata)!='child' or plan!=self.plan
                or len(self.applied)!=len(self.plan['shots']) or client_code_sha256()!=self.binding['client_code_sha256']
                or variant['working_timeline']['id']!=self.role_ids['child']
                or variant['working_timeline']!=next(r for r in self.timeline_rows if r['id']==self.role_ids['child'])
                or variant['source_timeline']!=next(r for r in self.timeline_rows if r['id']==self.parent_id)
                or variant.get('project_export')!=str(child/'BeforeTechnicalColor.drp')
                or operation.get('status')!='source_color_applied_pending_picture_review'
                or operation.get('grade_applied') is not True or operation.get('visual_verified') is not False
                or operation.get('parent_job_id')!=self.job.name or operation.get('plan_sha256')!=self.digest
                or operation.get('receipt_path')!=str(child/'source-color-operation.json')
                or operation.get('working_timeline')!=variant['working_timeline']
                or operation.get('canonical_job_created') is not True or operation.get('child_plan_path')!=str(child/'assembly-plan.json')
                or len(self.captured_frames)!=3*len(self.plan['shots']) or capture.get('frames')!=self.captured_frames
                or operation.get('after_frames')!=self.captured_frames or capture.get('review_candidates')!=self.captured_candidates
                or capture.get('job_id')!=child.name or capture.get('plan_sha256')!=self.digest
                or capture.get('picture_verification')!='pending' or capture.get('final_film') is not False
                or capture.get('operation')!='frames' or capture.get('status')!='frames_ready_for_review'
                or capture.get('picture_preview') is not None
                or capture.get('review_timeline')!={k:self.metadata['structure'][k] for k in ('id','name','start_frame','end_frame','start_timecode')}
                or capture.get('review_geometry')!=[self.metadata['inspection']['geometry'][r['timeline_item_id']] for r in _video_rows(self.metadata)]):
            raise ValueError('color child publication lacks its complete native execution basis')
        preview=Path(capture['frame_capture_receipt'])
        if (preview.name!='operation.json' or preview.parent.parent!=child or preview.resolve(strict=True)!=preview
                or any(Path(f['path']).parent!=preview.parent/'frames' for f in self.captured_frames)
                or _read(preview,MAX_EVENT)!=capture or _read(child/'preview-current.json',MAX_EVENT)!=capture):
            raise ValueError('color capture publication does not match its owned preview files')
        self._pin_file(preview);self._pin_file(child/'preview-current.json')
        if len(self.capture_receipts)!=(len(self.plan['shots'])+14)//15:
            raise ValueError('color preview has incomplete native capture batches')
        from scripts.openmontage_dji_color import require_technical_pixel_proofs
        require_technical_pixel_proofs(operation, self.prepared['cuts'], self.captured_frames,
            [self.exports['parent','original',i]['png'] for i in range(len(self.plan['shots']))],
            {path: entry['sha256'] for path, entry in self.execution_files.items()})
        for batch,receipt in enumerate(self.capture_receipts,1):
            path=preview.parent/f'capture-{batch}.json'
            if _read(path,MAX_EVENT)!=receipt:raise ValueError('raw capture receipt changed before publication')
            self._pin_file(path)
        for path,entry in self.execution_files.items():
            if _sha(Path(path))!=entry['sha256']:raise ValueError('execution output changed before publication')
        await self.restore_original_view()
        fresh=await self._snapshot();self._assert_live(fresh)
        if fresh!=self.metadata or fresh['view']!=self.original_view:raise ValueError('color publication did not restore exact native view')
        for name in ('assembly-plan.json','resolve-receipt.json',PIN):
            if os.path.lexists(child/name):raise ValueError('color child publication cannot replace an existing task')
        pin=_binding(child/'assembly-plan.json',self.digest,OFFICIAL)
        self.publication_expected={'plan':copy.deepcopy(plan),'receipt':copy.deepcopy(variant),'operation':copy.deepcopy(operation),
            'capture':copy.deepcopy(capture),'backend_binding':pin,'file_sha256':{p:v['sha256'] for p,v in self.execution_files.items()}}
        self.publication_expected['registered_timeline_ids']=copy.deepcopy(self.role_ids)
        self.publication_expected['role_states']=copy.deepcopy(self.role_states)
        self.publication_expected['grade_exports']=[{'role':role,'stage':stage,'cut_index':i+1,**entry}
            for (role,stage,i),entry in sorted(self.exports.items())]
        if self.original_checkpoint is not None:
            start = self.directory if self.applied_prefix is None else self.applied_prefix['directory']
            self.publication_expected['original_checkpoint_sha256'] = _sha(start/'original-color-continuation.json')
            if self.applied_prefix is not None:
                self.publication_expected['applied_checkpoint_sha256'] = _sha(self.directory/'applied-color-continuation.json')
        elif self.applied_prefix is not None and self.applied_prefix.get('direct_backup'):
            self.publication_expected['direct_applied_checkpoint_sha256'] = _sha(self.directory/'applied-color-continuation.json')
        _event(self.directory/'publication.prepared.json',self.publication_expected)
        self.publication_sha=_sha(self.directory/'publication.prepared.json')
        _create(child/PIN,pin)

    async def verify_publication(self,result):
        expected=self.publication_expected
        if expected is None or self.unknown:raise ValueError('color child publication has no verified preparation')
        child=self.claimed_child;operation=child/'source-color-operation.json'
        if (_sha(self.directory/'publication.prepared.json')!=self.publication_sha
                or _read(self.directory/'publication.prepared.json',MAX_EVENT)!=expected
                or task_backend(self.workspace,str(child/'assembly-plan.json'),self.digest)['backend']!=OFFICIAL
                or _read(child/'assembly-plan.json',MAX_EVENT)!=expected['plan']
                or _read(child/'resolve-receipt.json',MAX_EVENT)!=expected['receipt']
                or _read(operation,MAX_EVENT)!=expected['operation']
                or _read(child/'preview-current.json',MAX_EVENT)!=expected['capture']
                or _read(self.job/'source-color-execution-current.json')!={'receipt_path':str(operation),'receipt_sha256':_sha(operation)}
                or result.get('source_color_execution_status')!='source_color_applied_pending_picture_review'
                or result.get('source_color_child_plan_path')!=str(child/'assembly-plan.json')
                or result.get('visual_verified') is not False):
            raise ValueError('color child publication is partial or differs from its exact prepared body')
        from scripts.openmontage_preview import load_job
        load_job(self.workspace,str(child/'assembly-plan.json'),self.digest)
        for path,digest in expected['file_sha256'].items():
            if _sha(Path(path))!=digest:raise ValueError('published execution output checksum changed')
        fresh=await self._snapshot();self._assert_live(fresh);self._check_anchors()
        if fresh!=self.metadata or fresh['view']!=self.original_view:raise ValueError('published color child native state changed')
        _event(self.directory/'publication.verified.json',{'status':'verified','child_job_id':child.name,
            'prepared_sha256':_sha(self.directory/'publication.prepared.json'),'operation_sha256':_sha(operation),
            'plan_sha256':self.digest,'backend_binding_sha256':_sha(child/PIN),'visual_verified':False})

    async def __call__(self,tool,action,params=None):
        key=tool,action
        if key==('resolve_control','launch'):
            value=await super().__call__(tool,action,params)
            if self.timeline_rows is None:self.timeline_rows=copy.deepcopy(self.metadata['timelines'])
            if str(self.metadata['settings'].get('nodeStackLayers'))!='1' or ';' in self.metadata['structure']['start_timecode']:
                raise ValueError('source color execution needs its supported single-layer NDF timeline')
            return value
        if self.metadata is None or self.context!=self.expected_context or self.unknown:
            raise ValueError('source color execution context is unavailable or unknown')
        if self.publication_expected is not None:
            if key!=('resolve_control','open_page') or params!={'page':self.original_view['page']}:
                raise ProductionActionError('published color execution admits only its already restored page readback')
            fresh=await self._snapshot();self._assert_live(fresh);self._check_anchors()
            if fresh!=self.metadata or fresh['view']!=self.original_view:raise ValueError('final page readback differs from restored publication state')
            return {'success':True,'page':self.original_view['page']}
        if key==('timeline','duplicate'):
            if not isinstance(params,dict) or set(params)!={'name'}:raise ValueError('color duplicate has one explicit claimed name')
            self._check_claim(require_pristine=True)
            name=('OpenMontage Natural SDR ' if self.prepared.get('look')=='natural_sdr' else 'OpenMontage Technical Color ')+self.claimed_child.name[-12:]
            if params['name']!=name:raise ValueError('color duplicate name differs from its owned execution claim')
            await self._pin_templates();self.duplicate_intent={'name':name,'timeline_id':self.parent_id}
            return await self._write('timeline','duplicate_color_child',self.duplicate_intent)
        if key==('timeline_item_color','add_version'):
            if not isinstance(params,dict) or set(params)!={'track_type','track_index','item_index','name','type'} or type(params['type']) is not int or params['type']!=0:
                raise ValueError('color execution creates only its exact recoverable local version')
            from scripts.openmontage_source_color_execution import verify_native
            index=params['item_index'];self._check_claim()
            if self._role(self.metadata)!='child' or ('child','duplicate',index) not in self.exports:
                raise ValueError('local version has no verified owned duplicate export')
            row=self._row(params)
            await asyncio.to_thread(verify_native,'neutral',self.exports['child','duplicate',index]['drx'],
                str(row['start']+row['duration']//2))
            self.grade_intent={**self._grade_params(params),'name':params['name']}
            return await self._write(tool,'add_bound_local_version',self.grade_intent)
        if key==('timeline_item_color','get_current_version'):
            if not isinstance(params,dict) or set(params)!={'track_type','track_index','item_index'}:raise ValueError('version read requires an exact video item locator')
            row=self._row(params)
            return {'version':copy.deepcopy(self.metadata['grades'][row['timeline_item_id']]['item']['versions']['current'])}
        if key==('timeline_item_color','safe_apply_drx'):
            if (not isinstance(params,dict) or set(params)!={'track_type','track_index','item_index','path','source','grade_mode','require_temp_path'}
                    or params['source']!='item' or type(params['grade_mode']) is not int or params['grade_mode']!=0 or params['require_temp_path'] is not False):
                raise ValueError('color execution applies only its exact pinned item DRX without keyframes')
            index=params['item_index']
            if index not in self.templates:raise ValueError('DRX apply has no approved parsed template')
            self.grade_intent={**self._grade_params(params),'path':params['path'],'expected_nodes':self.templates[index]['nodes']}
            return await self._write(tool,'apply_bound_drx',self.grade_intent)
        if key==('timeline','candidate_review_capture'):
            value=await OfficialCaptureBackend._capture(self,params)
            self.captured_candidates.extend(copy.deepcopy(params['candidates']))
            self.capture_receipts.append(copy.deepcopy(value))
            return value
        if key==('project_manager','save'):
            compile_production_action(tool,action,{} if params is None else params,self.context,preflight={})
            return await self._write(tool,action,{})
        return await super().__call__(tool,action,params)


async def apply_official_source_color(workspace,params):
    from scripts.resolve_internal_transport import execute_business_with_call,validate_business_params
    validate_business_params('apply_source_color',params)
    async with OfficialColorApplyBackend(workspace,params['plan_path'],params['plan_sha256'],params['prepared_receipt_path']) as backend:
        await backend('resolve_control','launch')
        result=await execute_business_with_call(backend,Path(workspace),'apply_source_color',params,
            source_color_publication_guard=backend.before_publish, dci_basis_guard=backend.dci_roundtrip_basis)
        await backend.verify_publication(result)
        _event(backend.directory/'business-result.json',{'status':'source_color_applied_pending_picture_review','result':result,
            'plan_sha256':backend.digest,'native_operations':backend.sequence,'child_job_id':backend.claimed_child.name,
            'registered_timeline_ids':backend.role_ids,'grade_applied':True,'visual_verified':False,'final_film':False,
            'input_anchors':{**backend.anchors,**backend.inputs},'execution_files':backend.publication_expected['file_sha256']})
    return result
