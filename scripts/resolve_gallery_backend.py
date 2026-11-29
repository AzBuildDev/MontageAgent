"""Owned DRX/PNG grade exports with native view/gallery restoration proof."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import os
from pathlib import Path
import re
import uuid
import xml.etree.ElementTree as ET

from scripts.resolve_backend import canonical
from scripts.resolve_capture_backend import OfficialCaptureBackend, frame_timecode, png_artifact, png_picture_health
from scripts.resolve_color_preparation_backend import OfficialColorPreparationBackend
from scripts.resolve_official_mcp import OfficialProtocolError, operation_failure_evidence, tool_error_diagnostic
from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _event, _sha, missing_official_write_response


def native_drx_artifact(path):
    """Validate Resolve's non-namespace C++ type tags in memory; preserve bytes."""
    content=path.read_bytes();digest=_sha(path)
    content.decode('utf-8')
    if b'<!DOCTYPE' in content.upper() or b'<!ENTITY' in content.upper():
        raise ValueError('grade XML must have no external entities')
    allowed={b'Gallery::GyStill':b'Gallery__GyStill',b'ListMgt::LmVersion':b'ListMgt__LmVersion'}
    def tag(match):
        prefix,name=match.groups()
        if b':' in name:
            if name not in allowed:raise ValueError('unverified native DRX type tag')
            name=allowed[name]
        elif name in allowed.values():raise ValueError('native DRX normalized type tag collision')
        return prefix+name
    normalized=re.sub(rb'(</?)([A-Za-z_][A-Za-z0-9_.:-]*)(?=[\s/>])',tag,content)
    root=ET.fromstring(normalized)
    if root.tag!='Gallery__GyStill' or not list(root):raise ValueError('native grade export has no Gallery still root/content')
    if _sha(path)!=digest:raise ValueError('native DRX changed while validating')
    return {'path':str(path),'sha256':digest,'size_bytes':len(content),'format':'drx',
        'xml_root':'Gallery::GyStill','validation':'native_qnames_normalized_in_memory_only'}


class OfficialGalleryBackend(OfficialColorPreparationBackend):
    def __init__(self,workspace,plan_path,digest,inspection_path):
        super().__init__(workspace,plan_path,digest,inspection_path)
        self.purpose='export_grade'
        self.directory=self.job/('native-official-gallery-'+uuid.uuid4().hex)
        self.original_view=None;self.intent=None;self.output=None;self.seek_intent=None;self.selected_item_index=None

    def _snapshot_params(self):
        return {**super()._snapshot_params(),'view':True,'gallery':True}

    async def _snapshot(self,**kwargs):
        value=await super()._snapshot(**kwargs);gallery=value.get('gallery');view=value.get('view')
        if (not isinstance(view,dict) or set(view)!={'page','timecode'}
                or view['page'] not in {'media','cut','edit','fusion','color','fairlight','deliver'}
                or not isinstance(view['timecode'],str) or not view['timecode']
                or not isinstance(gallery,dict) or gallery.get('available') is not True
                or not isinstance(gallery.get('albums'),list) or not 1<=len(gallery['albums'])<=64):
            raise ValueError('grade export requires a known native view and existing gallery')
        names=[]
        for index,album in enumerate(gallery['albums']):
            if (not isinstance(album,dict) or set(album)!={'index','name','still_count','labels'} or album['index']!=index
                    or not isinstance(album['name'],str) or not album['name'] or len(album['name'])>4096
                    or type(album['still_count']) is not int or not 0<=album['still_count']<=256
                    or not isinstance(album['labels'],list) or len(album['labels'])!=album['still_count']
                    or any(v is not None and (not isinstance(v,str) or len(v)>4096) for v in album['labels'])):
                raise ValueError('grade export gallery inventory is ambiguous or incomplete')
            names.append(album['name'])
        if len(names)!=len(set(names)) or gallery.get('current_album_name') not in names:
            raise ValueError('grade export needs one unambiguous existing current album')
        return value

    async def _script(self,tool,action,params,**kwargs):
        recovered = False
        try:
            result=await super()._script(tool,action,params,**kwargs)
        except OfficialProtocolError as error:
            before = kwargs.get('preflight')
            if ((tool, action) == ('resolve_control', 'open_page') and before is not None and before == self.metadata
                    and before['context'] == self.context and params == self.original_view and params != before['view']):
                failure = operation_failure_evidence(error)
                if missing_official_write_response(failure):
                    after = await self._snapshot(expected=self.context)
                    if after != await self._snapshot(expected=self.context):
                        raise ValueError('恢复原视图时 Resolve 的两次读回不一致。') from error
                    self._check_anchors()
                    value = {'success': True, 'page': params['page']}
                    self._verify(tool, action, params, value, before, after)
                    value['acknowledgement'] = {'basis': 'two_exact_native_readbacks', 'dispatch_failure': failure,
                                               'snapshot_sha256': hashlib.sha256(canonical(after)).hexdigest()}
                    return value, self.context, compile_production_action(tool, action, params, self.context, preflight=before)[2]
            if ((tool, action) != ('gallery_stills', 'export_grade') or before is None or before != self.metadata
                    or before.get('context') != self.context or error.diagnostic != tool_error_diagnostic('')):
                raise
            value = {'success': True, 'export_succeeded': True, 'temporary_still_deleted': True,
                     **{key: params[key] for key in ('timeline_item_id', 'timecode', 'folder_path', 'prefix', 'album_name')}}
            template = compile_production_action(tool, action, params, self.context, preflight=before)[2]
            result = (value, self.context, template)
            recovered = True
        if (tool,action)==('gallery_stills','export_grade') and result[0].get('export_succeeded') is True:
            previous=None;stable=0
            for _ in range(50):
                rows=[(p.name,p.stat().st_size,p.stat().st_mtime_ns) for p in sorted(Path(params['folder_path']).iterdir())]
                if rows and rows==previous:stable+=1
                else:stable=0
                if len(rows)==2 and stable>=2:break
                previous=rows;await asyncio.sleep(.1)
            else:raise ValueError('grade export files did not settle within the bounded local wait')
        if recovered:
            value = result[0]
            after = await self._snapshot(expected=self.context)
            if await self._snapshot(expected=self.context) != after:
                raise ValueError('unacknowledged grade export has an unstable native readback')
            self._check_anchors()
            artifacts = self._verify(tool, action, params, value, before, after)
            value['acknowledgement'] = {'basis': 'gallery_artifacts_and_two_native_readbacks',
                                        'artifacts': artifacts['artifacts']}
        return result

    def _validate(self,tool,action,params,snapshot,*,parent_export=False):
        if (tool,action)==('timeline','export'):
            return super()._validate(tool,action,params,snapshot,parent_export=parent_export)
        self._check_anchors();self._assert_live(snapshot)
        if parent_export or self.original_view is None or snapshot!=self.metadata:
            raise ValueError('grade export state changed after its bound native read')
        if (tool,action)==('resolve_control','open_page'):
            if params!={'page':'color'} and params!=self.original_view:
                raise ValueError('grade export changes only to Color and its original page/playhead')
        elif (tool,action)==('gallery_stills','export_grade'):
            if params!=self.intent or snapshot['view']['page']!='color':raise ValueError('grade export differs from its explicit bound frame')
            path=Path(params['folder_path'])
            if self.output is None or path!=self.output or path.resolve(strict=True)!=path or list(path.iterdir()):
                raise ValueError('grade export folder must be canonical, owned and empty')
            if params['album_name']!=snapshot['gallery']['current_album_name']:
                raise ValueError('grade export album differs from its native snapshot')
        elif (tool,action)==('timeline_markers','seek_bound_frame'):
            if params!=self.seek_intent or snapshot['view']['page']!='color':
                raise ValueError('grade seek differs from its explicit current candidate middle frame')
        else:raise ProductionActionError('gallery export cannot edit grades, versions or timelines')

    def _verify(self,tool,action,params,value,before,after,*,parent_export=False):
        if (tool,action)==('timeline','export'):
            return super()._verify(tool,action,params,value,before,after,parent_export=parent_export)
        if (tool,action)==('resolve_control','open_page'):
            if 'acknowledgement' in value:
                acknowledgement=value['acknowledgement']
                if (not isinstance(acknowledgement,dict) or acknowledgement.get('basis')!='two_exact_native_readbacks'
                        or not missing_official_write_response(acknowledgement.get('dispatch_failure',{}))
                        or acknowledgement.get('snapshot_sha256')!=hashlib.sha256(canonical(after)).hexdigest()
                        or params!=self.original_view):
                    raise ValueError('恢复原视图的原生读回证据已变化。')
            return OfficialCaptureBackend._verify(self,tool,action,params,value,before,after)
        if (tool,action)==('timeline_markers','seek_bound_frame'):
            wanted=copy.deepcopy(before);wanted['view']['timecode']=params['timecode']
            if (after!=wanted or value.get('success') is not True or value.get('timecode')!=params['timecode']
                    or value.get('timeline_item_id')!=params['timeline_item_id']):
                raise ValueError('grade seek changed gallery/grade/timeline state or selected a different item')
            return None
        if (tool,action)!=('gallery_stills','export_grade'):raise ProductionActionError('unknown grade export postcondition')
        return self.verify_grade_export(params,value,before,after)

    @staticmethod
    def verify_grade_export(params,value,before,after):
        if (after!=before or value.get('export_succeeded') is not True or value.get('temporary_still_deleted') is not True
                or value.get('timeline_item_id')!=params['timeline_item_id']
                or any(value.get(k)!=params[k] for k in ('timecode','folder_path','prefix','album_name'))):
            raise ValueError('grade export has no successful file/temporary-still/view/gallery postcondition')
        files=sorted(Path(params['folder_path']).iterdir())
        if len(files)!=2 or {p.suffix.lower() for p in files}!={'.drx','.png'}:
            raise ValueError('grade export must produce exactly one DRX and one PNG')
        artifacts=[]
        for path in files:
            info=path.stat()
            if (path.resolve()!=path or path.is_symlink() or not path.is_file() or info.st_uid!=os.getuid()
                    or info.st_nlink!=1 or not 0<info.st_size<=64*1024*1024 or not path.name.startswith(params['prefix'])):
                raise ValueError('grade export artifact is outside the bounded original local files')
            if path.suffix.lower()=='.png':
                dims=tuple(int(after['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
                artifacts.append(png_artifact(path,dims))
            else:
                artifacts.append(native_drx_artifact(path))
        if 'acknowledgement' in value and value['acknowledgement'] != {
                'basis': 'gallery_artifacts_and_two_native_readbacks', 'artifacts': artifacts}:
            raise ValueError('reconciled gallery artifacts changed before publication')
        return {'kind':'native_gallery_grade_export','artifacts':artifacts}

    async def _write(self,tool,action,params,**kwargs):
        value=await super()._write(tool,action,params,**kwargs)
        from scripts.resolve_task_backend import _read
        from scripts.resolve_production_backend import MAX_EVENT
        record=_read(self.directory/f'operation-{self.sequence:04d}.verified.json',MAX_EVENT)
        self.metadata=record['readback']
        if (tool,action)==('gallery_stills','export_grade'):
            # This is a business image-health rejection AFTER SDK verification
            # and authority retirement. Do not relabel a known export as unknown
            # or retry it. Original grades are exported before child/grade writes.
            artifact=next(a for a in record['artifact']['artifacts'] if a['format']=='png')
            health=png_picture_health(artifact)
            _event(self.directory/f'operation-{self.sequence:04d}.image-health.json',health)
            if health['status']=='rejected_known_media_offline':
                raise ValueError('native export contains a reviewed Media Offline placeholder; inspect without replay')
        return value

    async def __call__(self,tool,action,params=None):
        if (tool,action)==('resolve_control','launch'):
            value=await super().__call__(tool,action,params)
            if self.original_view is None:self.original_view=copy.deepcopy(self.metadata['view'])
            return value
        if self.context!=self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('grade export has no verified current context or has an unknown outcome')
        if (tool,action)==('resolve_control','get_page'):
            if params:raise ValueError('get_page accepts no parameters')
            return {'page':self.metadata['view']['page']}
        if (tool,action)==('resolve_control','open_page'):
            if not isinstance(params,dict) or set(params)!={'page'}:raise ValueError('grade export page choice is closed')
            params=dict(params)
            if params['page']==self.original_view['page'] and params['page']!='color':params['timecode']=self.original_view['timecode']
            compile_production_action(tool,action,params,self.context,preflight={})
            return await self._write(tool,action,params)
        if (tool,action)==('timeline','get_track_count'):
            compile_production_action(tool,action,params,self.context)
            return {'count':len(self.metadata['structure']['tracks'][params['track_type']]['tracks'])}
        if (tool,action)==('timeline_markers','set_current_timecode'):
            if not isinstance(params,dict) or set(params)!={'timecode'}:raise ValueError('grade seek accepts only one explicit timecode')
            rows=self.metadata['structure']['tracks']['video']['tracks'][0]['items']
            fps=self.metadata['inspection']['timeline_frame_rate'];drop=';' in self.metadata['structure']['start_timecode']
            matches=[(index,row) for index,row in enumerate(rows)
                if frame_timecode(row['start']+row['duration']//2,fps,drop=drop)==params['timecode']]
            if len(matches)!=1:raise ValueError('grade seek must select exactly one current candidate middle frame')
            index,row=matches[0];frame=row['start']+row['duration']//2
            self.seek_intent={'track_type':'video','track_index':1,'item_index':index,'timeline_item_id':row['timeline_item_id'],
                'media_pool_item_id':row['media_pool_item_id'],'record_frame':frame,'timecode':params['timecode']}
            value=await self._write('timeline_markers','seek_bound_frame',self.seek_intent)
            self.selected_item_index=index
            return {'success':value['success']}
        if (tool,action)==('timeline_markers','get_current_video_item'):
            if params:raise ValueError('current video item accepts no parameters')
            value,context,_=await self._script(tool,action,{})
            if context!=self.expected_context:raise ValueError('native context changed during current item read')
            if self.selected_item_index is not None:
                row=self.metadata['structure']['tracks']['video']['tracks'][0]['items'][self.selected_item_index]
                if value.get('id')!=row['timeline_item_id']:raise ValueError('native playhead no longer selects the bound grade item')
            return {'id':value.get('id')}
        if (tool,action)==('gallery_stills','grab_and_export'):
            if (not isinstance(params,dict) or set(params)!={'folder_path','prefix','format','cleanup','delete_after'}
                    or params['prefix']!='OriginalGrade' or params['format']!='png'
                    or params['cleanup'] is not False or params['delete_after'] is not True
                    or self.selected_item_index is None):
                raise ValueError('grade export callback requires its exact owned PNG/DRX contract and native seek')
            folder=Path(params['folder_path']);self._check_output_folder(folder)
            if self.metadata['view']['timecode']!=self.seek_intent['timecode']:
                raise ValueError('native grade export playhead differs from the verified seek')
            self._set_export_intent(self.selected_item_index,folder)
            await self._write('gallery_stills','export_grade',self.intent)
            from scripts.resolve_task_backend import _read
            from scripts.resolve_production_backend import MAX_EVENT
            artifact=_read(self.directory/f'operation-{self.sequence:04d}.verified.json',MAX_EVENT)['artifact']
            return {'files':[{'path':a['path'],'size':a['size_bytes']} for a in artifact['artifacts']]}
        return await super().__call__(tool,action,params)

    def _check_output_folder(self,folder):
        if (folder.parent.parent!=self.job or not re.fullmatch(r'native-grade-exports-[0-9a-f]{32}',folder.parent.name)
                or folder.resolve(strict=True)!=folder or not folder.is_dir() or list(folder.iterdir())):
            raise ValueError('grade export output must be an empty owned task directory')

    async def restore_original_view(self):
        if self.original_view is None or self.unknown:
            raise ValueError('grade export cannot restore an unbound or unknown native view')
        if self.metadata['view']!=self.original_view:
            await self._write('resolve_control','open_page',dict(self.original_view))
        if self.metadata['view']!=self.original_view:
            raise ValueError('grade export did not restore its exact original view')

    def _set_export_intent(self,item_index,folder):
        row=self.metadata['structure']['tracks']['video']['tracks'][0]['items'][item_index]
        frame=row['start']+row['duration']//2;fps=self.metadata['inspection']['timeline_frame_rate'];drop=';' in self.metadata['structure']['start_timecode']
        self.output=folder
        self.intent={'track_type':'video','track_index':1,'item_index':item_index,'timeline_item_id':row['timeline_item_id'],
            'media_pool_item_id':row['media_pool_item_id'],'record_frame':frame,'timecode':frame_timecode(frame,fps,drop=drop),
            'folder_path':str(folder),'prefix':'OriginalGrade','album_name':self.metadata['gallery']['current_album_name']}

    async def export_bound_frame(self,item_index,folder):
        if type(item_index) is not int or not 0<=item_index<len(self.plan['shots']):raise ValueError('explicit grade export item index is invalid')
        folder=Path(folder)
        if folder.parent.parent!=self.job or not re.fullmatch(r'native-grade-exports-[0-9a-f]{32}',folder.parent.name):
            raise ValueError('grade export output must remain in one new owned task directory')
        folder.mkdir(mode=0o700)
        self._check_output_folder(folder);self._set_export_intent(item_index,folder)
        return await self._write('gallery_stills','export_grade',self.intent)
