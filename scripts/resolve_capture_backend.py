"""Fixed Resolve still exports with local file proof and exact view restoration."""
from __future__ import annotations

import copy
import math
import os
from pathlib import Path
import re
import uuid

from scripts.resolve_backend import canonical
from scripts.resolve_official_mcp import OfficialProtocolError, tool_error_diagnostic
from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _event, _sha, _native_context, MAX_EVENT
from scripts.resolve_task_backend import _read
from scripts.resolve_timeline_backend import OfficialTimelineBackend
from scripts.openmontage_source_clock import native_rate


def frame_timecode(frame, fps, *, drop=False):
    """SMPTE label for an absolute native frame index, including 29.97/59.94 DF."""
    if type(frame) is not int or frame < 0 or type(drop) is not bool or type(fps) is bool:
        raise ValueError('capture requires an absolute integer frame and explicit drop choice')
    rate=native_rate(fps);nominal=round(float(rate))
    if not 1 <= nominal <= 240:
        raise ValueError('capture timeline frame rate is outside the supported timecode range')
    label=frame
    if drop:
        from fractions import Fraction
        if rate not in (Fraction(30000,1001),Fraction(60000,1001)):
            raise ValueError('drop-frame capture requires native 29.97 or 59.94 fps')
        omitted=nominal//15;ten_minutes=nominal*600-omitted*9
        tens,remainder=divmod(frame,ten_minutes)
        label+=omitted*9*tens
        if remainder>=omitted:label+=omitted*((remainder-omitted)//(nominal*60-omitted))
    seconds,ff=divmod(label,nominal);hours,seconds=divmod(seconds,3600);minutes,seconds=divmod(seconds,60)
    if hours>=24:raise ValueError('capture currently requires a non-wrapping timecode day')
    return f'{hours:02d}:{minutes:02d}:{seconds:02d}{";" if drop else ":"}{ff:02d}'


def color_page_intent(snapshot):
    """Choose an explicit valid Color playhead when parked at an exclusive end."""
    params = {'page':'color'}
    structure = snapshot['structure']; fps = snapshot['inspection']['timeline_frame_rate']
    end = structure['end_frame']; start = structure['start_frame']
    drop = ';' in structure['start_timecode']
    if end <= start:
        raise ValueError('capture requires a nonempty native timeline')
    if snapshot['view']['timecode'] == frame_timecode(end, fps, drop=drop):
        params['timecode'] = frame_timecode(end - 1, fps, drop=drop)
    return params


def png_artifact(path, dimensions):
    from PIL import Image
    before=path.stat()
    if (path.resolve()!=path or path.is_symlink() or before.st_size<=0 or before.st_size>64*1024*1024
            or before.st_uid!=os.getuid() or before.st_nlink!=1):
        raise ValueError('native frame must be a bounded original local PNG')
    digest=_sha(path)
    with Image.open(path) as image:
        if image.format!='PNG' or image.size!=dimensions:
            raise ValueError('native PNG format/dimensions differ from the current timeline')
        image.verify()
    if _sha(path)!=digest:raise ValueError('native PNG changed during verification')
    return {'path':str(path),'sha256':digest,'size_bytes':before.st_size,
        'width':dimensions[0],'height':dimensions[1],'format':'png'}


def png_picture_health(artifact):
    """Reject a reviewed Resolve warning shape; absence is not visual acceptance.

    The spatial signature comes from the eleven actually read, Chinese Media
    Offline Gallery frames in official-color-apply-20261026. Normalize contrast
    against the dominant background so the three observed grades match without
    trusting filenames, Online metadata, PNG size or successful SDK calls.
    Other languages, warning layouts and decode failures still need frame review.
    """
    from collections import Counter
    import hashlib
    from PIL import Image
    path=Path(artifact['path'])
    dimensions=(artifact['width'],artifact['height'])
    checked=png_artifact(path,dimensions)
    if checked!=artifact:raise ValueError('picture-health input differs from its verified PNG')
    with Image.open(path) as image:
        sampled=image.convert('RGB').resize((192,108),Image.Resampling.NEAREST)
        raw=sampled.tobytes()
        pixels=list(zip(raw[0::3],raw[1::3],raw[2::3]))
    background=Counter(pixels).most_common(1)[0][0]
    distances=[max(abs(a-b) for a,b in zip(pixel,background)) for pixel in pixels]
    contrast=max(distances)
    mask=bytes(int(value*2>=contrast) for value in distances) if contrast else bytes(len(pixels))
    signature=hashlib.sha256(mask).hexdigest()
    rejected=signature=='1b70803ddae67d1f499a872a372f8604303ccb4f42c051b39597707c3d78bd4c'
    if _sha(path)!=artifact['sha256']:raise ValueError('picture-health PNG changed while sampling')
    return {'status':'rejected_known_media_offline' if rejected else 'known_placeholder_not_detected',
        'path':str(path),'sha256':artifact['sha256'],'shape_sha256':signature,
        'detector':'resolve_zh_media_offline_shape_v1','visual_verified':False,
        'frame_review_required':True,'automatic_retry_allowed':False}


class OfficialCaptureBackend(OfficialTimelineBackend):
    def __init__(self,workspace,plan_path,digest):
        super().__init__(workspace,plan_path,digest)
        self.purpose='capture_picture'
        self.directory=self.job/('native-official-capture-'+uuid.uuid4().hex)
        self.original_view=None
        self.frame_intent=None
        self.capture_output=None

    async def _snapshot(self,*,expected=None,full=None):
        value,context,_=await self._script('production','snapshot',{'full':True,'inspection':True,'view':True},expected=expected)
        _native_context(context)
        if (value.get('context')!=context or (value.get('project') or {}).get('id')!=context['project_id']
                or (value.get('structure') or {}).get('id')!=context['timeline_id']
                or type(value.get('rendering')) is not bool or not isinstance(value.get('inspection'),dict)
                or not isinstance(value.get('view'),dict) or set(value['view'])!={'page','timecode'}
                or value['view']['page'] not in {'media','cut','edit','fusion','color','fairlight','deliver'}
                or not isinstance(value['view']['timecode'],str) or not value['view']['timecode']):
            raise ValueError('capture has no consistent native view/identity snapshot')
        return value

    async def _script(self,tool,action,params,*,expected=None,preflight=None):
        if (tool,action)!=('timeline','capture_frame'):
            return await super()._script(tool,action,params,expected=expected,preflight=preflight)
        _,script,sha=compile_production_action(tool,action,params,
            self.context if expected is None else expected,preflight=preflight)
        try:
            envelope=await self.client._fixed_script(script,timeout=60)
        except OfficialProtocolError as error:
            if (error.diagnostic != tool_error_diagnostic('') or preflight is None or preflight != self.metadata
                    or preflight.get('context') != self.context):
                raise
            dimensions = tuple(int(preflight['settings'][key]) for key in ('timelineResolutionWidth', 'timelineResolutionHeight'))
            paths = [Path(params[key]) for key in ('path', 'settle_path')]
            artifacts = [png_artifact(path, dimensions) for path in paths]
            if artifacts[0]['sha256'] != artifacts[1]['sha256']:
                raise ValueError('unacknowledged capture files disagree') from error
            if await self._snapshot() != preflight or await self._snapshot() != preflight:
                raise ValueError('unacknowledged capture did not restore the exact native view/state twice') from error
            self._check_anchors()
            if [png_artifact(path, dimensions) for path in paths] != artifacts:
                raise ValueError('unacknowledged capture changed during independent readback') from error
            value = {'success': True, **{key: params[key] for key in ('timeline_item_id', 'timecode', 'path', 'settle_path')},
                     'acknowledgement': {'basis': 'matching_pngs_and_two_native_readbacks', 'sha256': artifacts[0]['sha256']}}
            return value, self.context, sha
        if (set(envelope)!={'value','context'} or not isinstance(envelope['value'],dict)
                or envelope['value'].get('success') is False or 'error' in envelope['value']):
            raise ValueError('native frame export has no clean structured acknowledgement')
        return envelope['value'],_native_context(envelope['context']),sha

    def _validate(self,tool,action,params,snapshot,*,parent_export=False):
        if (tool,action)==('timeline','export'):
            return super()._validate(tool,action,params,snapshot,parent_export=parent_export)
        self._check_anchors();self._assert_live(snapshot)
        if self.original_view is None or snapshot!=self.metadata or parent_export:
            raise ValueError('capture native view changed after its bound metadata read')
        for name,stamp in self.source_stamps.items():
            value=Path(name).stat()
            if (value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns)!=stamp:
                raise ValueError('source changed during native capture')
        key=tool,action
        if key==('resolve_control','open_page'):
            wanted=(color_page_intent(snapshot) if params['page']=='color' else
                {'page':self.original_view['page'],'timecode':self.original_view['timecode']})
            if params!=wanted:
                raise ValueError('capture changes only to Color and the original native page')
        elif key==('timeline','capture_frame'):
            if params!=self.frame_intent or snapshot['view']['page']!='color':
                raise ValueError('frame export differs from the one bound current candidate frame')
            for key in ('path','settle_path'):
                path=Path(params[key])
                if (self.capture_output is None or path.parent!=self.capture_output
                        or path.resolve()!=path or path.parent.resolve(strict=True)!=path.parent
                        or path.suffix!='.png' or os.path.lexists(path)):
                    raise ValueError('native frame target exists or leaves the scoped capture directory')
        else:raise ProductionActionError('capture cannot edit, append, grade or change geometry')

    def _verify(self,tool,action,params,value,before,after,*,parent_export=False):
        key=tool,action
        if key==('timeline','export'):
            return super()._verify(tool,action,params,value,before,after,parent_export=parent_export)
        if value.get('success') is not True:raise ValueError('capture mutation has no native success acknowledgement')
        if key==('resolve_control','open_page'):
            expected=copy.deepcopy(before);expected['view']['page']=params['page']
            if 'timecode' in params:expected['view']['timecode']=params['timecode']
            elif params['page']=='color':
                fps=before['inspection']['timeline_frame_rate'];drop=';' in before['structure']['start_timecode']
                end=before['structure']['end_frame']
                if (before['view']['timecode']==frame_timecode(end,fps,drop=drop)
                        and after['view']['timecode']==frame_timecode(end-1,fps,drop=drop)):
                    # Resolve Color cannot park on the exclusive timeline end.
                    # Only this rendered/observed one-frame boundary clamp is allowed.
                    expected['view']['timecode']=after['view']['timecode']
            if after!=expected or value.get('page')!=params['page']:
                raise ValueError('native page switch changed timecode or timeline state')
        elif key==('timeline','capture_frame'):
            if (after!=before or value.get('timeline_item_id')!=params['timeline_item_id']
                    or any(value.get(k)!=params[k] for k in ('timecode','path','settle_path'))):
                raise ValueError('native frame export did not restore exact view/state')
            dimensions=tuple(int(after['settings'][k]) for k in ('timelineResolutionWidth','timelineResolutionHeight'))
            output = png_artifact(Path(params['path']), dimensions)
            settle = png_artifact(Path(params['settle_path']), dimensions)
            if 'acknowledgement' in value and (output['sha256'] != settle['sha256'] or value['acknowledgement'] != {
                    'basis': 'matching_pngs_and_two_native_readbacks', 'sha256': output['sha256']}):
                raise ValueError('reconciled capture artifacts changed before publication')
            return {'kind':'native_frame_export','output':output,'settle':settle}
        else:raise ProductionActionError('capture has no postcondition for this action')

    async def _write(self,*args,**kwargs):
        value=await super()._write(*args,**kwargs)
        record=_read(self.directory/f'operation-{self.sequence:04d}.verified.json',MAX_EVENT)
        self.metadata=record['readback']
        return value

    def _capture_job(self):
        return self.job

    def _candidates(self,params):
        if (not isinstance(params,dict) or set(params)!={'timeline_id','candidates','output_directory'}
                or params['timeline_id']!=self.work_id or not isinstance(params['candidates'],list)
                or not 1<=len(params['candidates'])<=15):
            raise ValueError('capture requires one explicit bounded working-duplicate candidate batch')
        folder=Path(params['output_directory'])
        if (folder.parent.parent!=self._capture_job() or not re.fullmatch(r'preview-[0-9a-f]{32}',folder.parent.name)
                or folder.name!='frames' or folder.resolve(strict=True)!=folder or not folder.is_dir()):
            raise ValueError('frame capture output must be the exact new preview frames directory')
        self.capture_output=folder
        structure=self.metadata['structure'];fps=self.metadata['inspection']['timeline_frame_rate']
        drop=';' in structure['start_timecode']
        if frame_timecode(structure['start_frame'],fps,drop=drop)!=structure['start_timecode']:
            raise ValueError('native frame index and start timecode mapping are not supported')
        rows=structure['tracks']['video']['tracks'][0]['items'];seen=set()
        for candidate in params['candidates']:
            required={'candidate_id','timeline_item_id','track_index','item_index','media_pool_item_id',
                'record_start_frame','record_end_frame','source_start_frame','source_end_frame','frames'}
            if not isinstance(candidate,dict) or not required<=set(candidate)<=required|{'source_clock'}:
                raise ValueError('capture candidate shape changed')
            index=candidate['item_index']
            if (type(index) is not int or not 0<=index<len(rows) or index in seen
                    or type(candidate['track_index']) is not int or candidate['track_index']!=1
                    or candidate['candidate_id']!=f'preview-cut-{index+1}'):
                raise ValueError('capture candidate index/identity is outside the approved cut')
            seen.add(index);row=rows[index]
            media=next(v for v in self.media.values() if v['id']==row['media_pool_item_id'])
            start,end=row['source_start'],row['native_source_end']
            if (end==start+row['duration']-1 and int(media['frames'])==end+1
                    and row['right_offset']==0 and native_rate(media['fps'])==native_rate(fps)):end+=1
            wanted={'timeline_item_id':row['timeline_item_id'],'media_pool_item_id':row['media_pool_item_id'],
                'record_start_frame':row['start'],'record_end_frame':row['end'],
                'source_start_frame':start,'source_end_frame':end}
            if (any(candidate[k]!=v for k,v in wanted.items())
                    or any(type(candidate[k]) is not int for k in ('record_start_frame','record_end_frame','source_start_frame','source_end_frame'))):
                raise ValueError('capture source/record/native identity changed')
            frames=candidate['frames']
            if not isinstance(frames,list) or len(frames)!=3:raise ValueError('capture requires first/middle/last frame')
            duration=row['duration']
            for i,(frame,offset) in enumerate(zip(frames,(0,duration//2,duration-1)),1):
                source=start+(2*offset*(end-start)+duration)//(2*duration)
                expected={'index':i,'record_frame':row['start']+offset,'expected_source_frame':source,
                    'source_time_seconds':source/float(media['fps'])}
                if (not isinstance(frame,dict) or set(frame)!=set(expected) or frame!=expected
                        or any(type(frame[k]) is not int for k in ('index','record_frame','expected_source_frame'))
                        or type(frame['source_time_seconds']) is bool or not math.isfinite(frame['source_time_seconds'])):
                    raise ValueError('capture frame triplet/source projection differs from the current cut')
        return params['candidates'],fps,drop

    async def _capture(self,params):
        # Restoring the exclusive end from Color has not been established as
        # reliable. Refuse before dispatch until the view is on a valid frame.
        if (self.metadata['view']['page'] == 'color'
                and 'timecode' in color_page_intent(self.metadata)):
            raise ValueError('capture requires a valid Color-page playhead, not the exclusive end')
        candidates,fps,drop=self._candidates(params);results=[]
        for candidate in candidates:
            frames=[]
            for frame in candidate['frames']:
                name=f'{candidate["candidate_id"]}-raw-frame-{frame["index"]:02d}'
                path=self.capture_output/(name+'.png');settle=self.capture_output/('.'+name+'-settle.png')
                self.frame_intent={'track_type':'video','track_index':1,'item_index':candidate['item_index'],
                    'timeline_item_id':candidate['timeline_item_id'],'media_pool_item_id':candidate['media_pool_item_id'],
                    'record_frame':frame['record_frame'],'timecode':frame_timecode(frame['record_frame'],fps,drop=drop),
                    'path':str(path),'settle_path':str(settle)}
                await self._write('timeline','capture_frame',self.frame_intent)
                record=_read(self.directory/f'operation-{self.sequence:04d}.verified.json',MAX_EVENT)
                artifact=record['artifact']['output']
                frames.append({'index':frame['index'],'record_frame':frame['record_frame'],
                    'expected_source_frame':frame['expected_source_frame'],'time_seconds':frame['source_time_seconds'],
                    'timecode':self.frame_intent['timecode'],'absolute_path':str(path),'bytes_sha256':artifact['sha256']})
            geometry=self.metadata['inspection']['geometry'][candidate['timeline_item_id']]
            results.append({**{k:v for k,v in candidate.items() if k not in {'frames','source_clock'}},
                'transform_before':geometry['transform'],'crop_before':geometry['crop'],'frames':frames})
        self.frame_intent=None
        return {'success':True,'kind':'candidate_review_capture_receipt','timeline_id':self.work_id,
            'timeline_name':self.metadata['structure']['name'],'candidate_count':len(results),'candidates':results}

    async def __call__(self,tool,action,params=None):
        key=tool,action
        if key==('resolve_control','launch'):
            value=await super().__call__(tool,action,params)
            if self.original_view is None:self.original_view=copy.deepcopy(self.metadata['view'])
            return value
        if self.context!=self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('capture has no verified current duplicate or has an unknown outcome')
        if key==('resolve_control','get_page'):
            if params:raise ValueError('get_page accepts no parameters')
            return {'page':self.metadata['view']['page']}
        if key==('resolve_control','open_page'):
            if not isinstance(params,dict) or set(params)!={'page'}:
                raise ValueError('capture page selection accepts only its fixed page choice')
            params=dict(params)
            if params['page']=='color':
                params=color_page_intent(self.metadata)
            elif params['page']==self.original_view['page']:
                params['timecode']=self.original_view['timecode']
            compile_production_action(tool,action,params,self.context,preflight={})
            return await self._write(tool,action,params)
        if key==('timeline','candidate_review_capture'):return await self._capture(params)
        return await super().__call__(tool,action,params)


async def capture_official_timeline(workspace,plan_path,digest):
    from scripts.resolve_internal_transport import execute_business_with_call
    async with OfficialCaptureBackend(workspace,plan_path,digest) as backend:
        result=await execute_business_with_call(backend,Path(workspace),'capture_picture',{
            'plan_path':plan_path,'plan_sha256':digest})
        if backend.metadata['view']!=backend.original_view:
            raise ValueError('capture did not restore the initial native page/playhead')
        _event(backend.directory/'business-result.json',{'status':'frames_ready_for_review','result':result,
            'native_operations':backend.sequence,'plan_sha256':digest,'picture_verified':False,'final_film':False,
            'original_view':backend.original_view,'restored_view':backend.metadata['view']})
        return result
