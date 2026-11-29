"""Official batched source-color metadata; never a grade or visual approval."""
from __future__ import annotations

import copy
import math
from pathlib import Path
import re
import uuid

from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _event, _sha, MAX_EVENT
from scripts.resolve_task_backend import _read
from scripts.resolve_timeline_backend import OfficialTimelineBackend


def derive_dci_basis(prepared, cut, child_candidate, observation):
    """Derive a narrow candidate basis from independently verified inputs.

    Call only with the current official observation and revalidated preparation.
    The returned basis is evidence, not authorization or grade acceptance.
    """
    from scripts.openmontage_style import PIPELINE_KEYS, supported_pipeline
    from scripts.resolve_backend import canonical
    if (not isinstance(prepared, dict) or prepared.get('look') != 'natural_sdr'
            or not isinstance(cut, dict) or cut not in prepared.get('cuts', [])
            or not isinstance(child_candidate, dict) or not isinstance(observation, dict)):
        raise ValueError('DCI basis requires the exact prepared natural cut')
    index = cut.get('cut_index'); recipe = cut.get('recipe'); binding = cut.get('source_binding')
    candidates = prepared.get('review_candidates'); geometries = prepared.get('review_geometry')
    if (type(index) is not int or index < 1 or not isinstance(candidates, list) or index > len(candidates)
            or not isinstance(geometries, list) or index > len(geometries)
            or not isinstance(recipe, dict) or recipe.get('profile') != 'tagged_rec709'
            or recipe.get('source_conversion_applied') is not False or recipe.get('source_conversion') is not None
            or not isinstance(binding, dict) or binding.get('cut_index') != index
            or any(not isinstance(binding.get(k), str) or not binding[k]
                   for k in ('source_path', 'timeline_item_id', 'media_pool_item_id'))
            or not Path(binding['source_path']).is_absolute()):
        raise ValueError('DCI basis is limited to one prepared Rec.709 cut without CST')
    parent = candidates[index - 1]; geometry = geometries[index - 1]
    transform_keys = {'Pan', 'Tilt', 'ZoomX', 'ZoomY', 'ZoomGang', 'RotationAngle',
                      'AnchorPointX', 'AnchorPointY', 'Pitch', 'Yaw', 'FlipX', 'FlipY'}
    crop_keys = {'CropLeft', 'CropRight', 'CropTop', 'CropBottom', 'CropSoftness', 'CropRetain'}
    if (not isinstance(parent, dict) or not isinstance(geometry, dict)
            or set(geometry) != {'transform', 'crop'} or any(not isinstance(geometry[k], dict) for k in geometry)
            or set(geometry['transform']) != transform_keys or set(geometry['crop']) != crop_keys
            or any(type(v) not in (int, float, bool) or type(v) is float and not math.isfinite(v)
                   for values in geometry.values() for v in values.values())
            or binding.get('timeline_item_id') != parent.get('timeline_item_id')
            or binding.get('media_pool_item_id') != parent.get('media_pool_item_id')
            or child_candidate.get('media_pool_item_id') != binding.get('media_pool_item_id')
            or not isinstance(child_candidate.get('timeline_item_id'), str) or not child_candidate['timeline_item_id']
            or observation.get('timeline_item_id') != child_candidate['timeline_item_id']
            or observation.get('media_pool_item_id') != binding['media_pool_item_id']
            or canonical(observation.get('geometry')) != canonical({**geometry['transform'], **geometry['crop']})):
        raise ValueError('DCI basis item identity or reviewed geometry differs')
    props = observation.get('properties'); settings = observation.get('project_settings')
    pipeline = prepared.get('pipeline'); timeline = observation.get('timeline_settings')
    if (not isinstance(props, dict) or props.get('File Path') != binding.get('source_path')
            or props.get('Resolution') != '4096x2160'
            or not any(props.get(k) in ('1.0', 'Square') for k in ('PAR', 'Pixel Aspect Ratio'))
            or any(props.get(k) not in (None, '', '1.0', 'Square') for k in ('PAR', 'Pixel Aspect Ratio'))
            or not isinstance(settings, dict) or not isinstance(pipeline, dict)
            or timeline != {'useCustomSettings': '0'} or pipeline.get('timeline_settings') != timeline
            or settings.get('timelineResolutionWidth') != '1920' or settings.get('timelineResolutionHeight') != '1080'
            or any(settings.get(k) != pipeline.get(k) for k in PIPELINE_KEYS if k in settings)):
        raise ValueError('DCI source dimensions, pixel aspect or native pipeline are unsupported')
    supported_pipeline(pipeline, timeline)
    if pipeline.get('colorSpaceTimeline') != 'Rec.709 Gamma 2.4' or pipeline.get('colorSpaceOutput') != 'Rec.709 Gamma 2.4':
        raise ValueError('DCI basis requires the approved Rec.709 Gamma 2.4 pipeline')
    return {'source_resolution': '4096x2160', 'timeline_dimensions': [1920, 1080]}


class OfficialSourceColorBackend(OfficialTimelineBackend):
    def __init__(self,workspace,plan_path,digest):
        super().__init__(workspace,plan_path,digest)
        self.purpose='inspect_source_color'
        self.directory=self.job/('native-official-source-color-inspection-'+uuid.uuid4().hex)

    def _snapshot_params(self):
        return {**super()._snapshot_params(),'source_color':True}

    def _check_anchors(self):
        super()._check_anchors()
        for path,stamp in getattr(self,'source_stamps',{}).items():
            value=Path(path).stat()
            if (value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns)!=stamp:
                raise ValueError('source bytes or file identity changed during color metadata inspection')

    async def _snapshot(self,**kwargs):
        value=await super()._snapshot(**kwargs)
        color=value.get('source_color')
        if (not isinstance(color,dict) or set(color)!={'timeline_settings','media_properties'}
                or not isinstance(color['timeline_settings'],dict)
                or set(color['timeline_settings'])!={'useCustomSettings'}
                or color['timeline_settings']['useCustomSettings'] not in (None,'0','1')
                or not isinstance(color['media_properties'],dict)
                or set(color['media_properties'])!={m['id'] for m in self.media.values()}):
            raise ValueError('source-color snapshot has no exact current timeline/media bindings')
        for source,media in self.media.items():
            props=color['media_properties'][media['id']]
            if (not isinstance(props,dict) or not set(props)<={'File Path','Input Color Space','Input Gamma'}
                    or props.get('File Path')!=source
                    or any(v is not None and (not isinstance(v,str) or len(v)>4096) for v in props.values())):
                raise ValueError('source-color properties differ from the pinned source path or bounded fields')
        return value

    async def observe_dci_basis(self, params):
        """Read the exact item and source under the active inspection session.

        This is evidence collection only; it does not authorize a DCI grade.
        """
        compile_production_action('timeline_item', 'dci_basis_observation', params, self.context)
        if (self.lease is None or self.client is None or self.unknown or self.metadata is None
                or self.context != self.expected_context or params['track_index'] != 1):
            raise ValueError('DCI observation requires the active verified source-color session')
        rows = self.metadata['structure']['tracks']['video']['tracks'][0]['items']
        if params['item_index'] >= len(rows):
            raise ValueError('DCI observation item is outside the verified timeline')
        row = rows[params['item_index']]
        if (row.get('timeline_item_id') != params['timeline_item_id']
                or row.get('media_pool_item_id') != params['media_pool_item_id']
                or row.get('file_path') != params['path'] or params['path'] not in self.sources):
            raise ValueError('DCI observation is not the exact verified timeline source')
        self._check_anchors()
        before = await self._snapshot(); self._assert_live(before)
        if before != self.metadata:
            raise ValueError('DCI observation snapshot changed before the native read')
        value, context, _ = await self._script('timeline_item', 'dci_basis_observation', params)
        after = await self._snapshot(); self._assert_live(after)
        geometry = before['inspection']['geometry'].get(params['timeline_item_id'], {})
        expected_geometry = {**geometry.get('transform', {}), **geometry.get('crop', {})}
        setting_keys = {'timelineResolutionWidth', 'timelineResolutionHeight', 'colorScienceMode',
                        'colorSpaceTimeline', 'colorSpaceOutput', 'separateColorSpaceAndGamma',
                        'isAutoColorManage', 'hdrMasteringOn', 'hdrDolbyControlsOn', 'hdr10PlusControlsOn'}
        properties = value.get('properties') if isinstance(value, dict) else None
        settings = value.get('project_settings') if isinstance(value, dict) else None
        if (before != after or context != self.expected_context or not isinstance(value, dict)
                or set(value) != {'timeline_item_id', 'media_pool_item_id', 'properties', 'timeline_settings', 'project_settings', 'geometry'}
                or value.get('timeline_item_id') != params['timeline_item_id']
                or value.get('media_pool_item_id') != params['media_pool_item_id']
                or not isinstance(properties, dict) or set(properties) != {'File Path', 'Resolution', 'PAR', 'Pixel Aspect Ratio'}
                or properties.get('File Path') != params['path']
                or any(v is not None and (not isinstance(v, str) or len(v) > 4096) for v in properties.values())
                or value.get('geometry') != expected_geometry
                or value.get('timeline_settings') != before['source_color']['timeline_settings']
                or not isinstance(settings, dict) or set(settings) != setting_keys
                or any(settings[k] != before['settings'].get(k) for k in setting_keys)):
            raise ValueError('DCI observation differs from the bound snapshot')
        self._check_anchors()
        return copy.deepcopy(value)

    async def __call__(self,tool,action,params=None):
        key=tool,action
        if key == ('capability', 'dolby_delivery'):
            from scripts.resolve_official_actions import OfficialActions
            if params or self.context != self.expected_context or self.metadata is None or self.unknown:
                raise ValueError('Dolby capabilities require the verified current source-color session')
            self._check_anchors()
            return await OfficialActions(self.client)(tool, action, self.expected_context)
        custom=(key==('timeline','get_setting') and isinstance(params,dict) and params.get('name')=='useCustomSettings')
        if key not in {('project_manager','project_settings_snapshot'),('timeline_item','get_media_pool_item'),
                ('media_pool_item','get_clip_property')} and not custom:
            return await super().__call__(tool,action,params)
        params={} if params is None else params
        compile_production_action(tool,action,params,self.context)
        if self.context!=self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('source-color reads require the verified current duplicate')
        if key==('project_manager','project_settings_snapshot'):
            value={'settings':self.metadata['settings'],'project':self.metadata['project']}
        elif custom:
            value={'settings':self.metadata['source_color']['timeline_settings']['useCustomSettings']}
        elif key==('media_pool_item','get_clip_property'):
            props=self.metadata['source_color']['media_properties']
            if params['clip_id'] not in props:raise ValueError('source-color clip is outside the bound media inventory')
            value={'properties':props[params['clip_id']]}
        else:
            if params['track_type']!='video' or params['track_index']!=1:
                raise ProductionActionError('source-color reads only explicit current video items')
            rows=self.metadata['structure']['tracks']['video']['tracks'][0]['items']
            if params['item_index']>=len(rows):raise ValueError('source-color item locator is outside the current cut')
            row=rows[params['item_index']];media=next(m for m in self.media.values() if m['id']==row['media_pool_item_id'])
            value={'id':media['id'],'name':media['name']}
        return copy.deepcopy(value)


async def inspect_official_source_color(workspace,params):
    from scripts.resolve_internal_transport import execute_business_with_call
    async with OfficialSourceColorBackend(workspace,params['plan_path'],params['plan_sha256']) as backend:
        result=await execute_business_with_call(backend,Path(workspace),'inspect_source_color',params)
        fresh=await backend._snapshot();backend._assert_live(fresh)
        if fresh!=backend.metadata:raise ValueError('source-color state changed before metadata publication verification')
        backend._check_anchors()
        path=Path(result['source_color_receipt_path'])
        if (path.parent!=backend.job or path.resolve(strict=True)!=path
                or not re.fullmatch(r'source-color-inspection-[0-9a-f]{32}\.json',path.name)):
            raise ValueError('source-color receipt left its exact task')
        value=_read(path,MAX_EVENT);pointer=backend.job/'source-color-current.json';sha=_sha(path)
        if (value.get('format')!='openmontage-source-color-inspection-1' or value.get('job_id')!=backend.job.name
                or value.get('plan_sha256')!=backend.digest or value.get('grade_applied') is not False
                or value.get('visual_verified') is not False or value.get('snapshot_only') is not True
                or _read(pointer)!={'receipt_path':str(path),'receipt_sha256':sha}):
            raise ValueError('source-color publication differs from its metadata-only contract')
        artifacts=[]
        for record in sorted(backend.directory.glob('operation-*.verified.json')):
            operation=_read(record,MAX_EVENT)
            if (operation.get('tool'),operation.get('action'))!=('timeline','export'):
                raise ValueError('source-color inspection performed an action outside metadata inspection')
            artifacts.append(operation['artifact'])
        _event(backend.directory/'business-result.json',{'status':'source_color_metadata_inspected','result':result,
            'plan_sha256':backend.digest,'native_operations':backend.sequence,'artifacts':artifacts,
            'inspection_receipt':{'path':str(path),'sha256':sha},'pointer_sha256':_sha(pointer),
            'grade_applied':False,'visual_verified':False,'final_film':False})
    return result
