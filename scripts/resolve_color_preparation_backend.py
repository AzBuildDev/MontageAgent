"""Official read-only color preparation, anchored to closed inspection evidence."""
from __future__ import annotations

import copy
from pathlib import Path
import re
import uuid

from scripts.resolve_production_actions import compile_production_action, ProductionActionError
from scripts.resolve_production_backend import _event, _sha, MAX_EVENT
from scripts.resolve_source_color_backend import OfficialSourceColorBackend
from scripts.resolve_task_backend import _read, OFFICIAL


def validate_graph_metadata(value):
    if (not isinstance(value,dict) or value.get('available') is not True
            or value.get('grade_parameters_complete') is not False
            or type(value.get('num_nodes')) is not int or not 0<=value['num_nodes']<=64
            or not isinstance(value.get('nodes'),list) or len(value['nodes'])!=value['num_nodes']):
        raise ValueError('grade graph metadata is unavailable or incomplete; no inferred empty graph')
    for index,node in enumerate(value['nodes'],1):
        if (not isinstance(node,dict) or set(node)!={'node_index','lut','cache_mode','label','tools'}
                or type(node['node_index']) is not int or node['node_index']!=index):
            raise ValueError('grade graph node coverage changed')


class OfficialColorPreparationBackend(OfficialSourceColorBackend):
    def __init__(self,workspace,plan_path,digest,inspection_path):
        super().__init__(workspace,plan_path,digest)
        self.purpose='prepare_source_color'
        self.directory=self.job/('native-official-color-preparation-'+uuid.uuid4().hex)
        self.inputs={}
        self.inspection_path=Path(inspection_path)
        self._bind_inspection()
        self._bind_picture()

    def _bound_file(self,path,sha=None):
        path=Path(path)
        if path.resolve(strict=True)!=path or not path.is_relative_to(self.job):
            raise ValueError('color preparation input left its exact task')
        actual=_sha(path)
        if sha is not None and sha!=actual:raise ValueError('color preparation input checksum changed')
        self.inputs[str(path)]=actual
        return actual

    def _bound(self,path):
        path=Path(path);self._bound_file(path);value=_read(path,MAX_EVENT)
        if self.inputs[str(path)]!=_sha(path):raise ValueError('color preparation input changed while binding')
        return value

    def _check_anchors(self):
        super()._check_anchors()
        for path,sha in getattr(self,'inputs',{}).items():
            self_path=Path(path)
            if self_path.resolve(strict=True)!=self_path or _sha(self_path)!=sha:
                raise ValueError('bound color preparation input changed')

    def _bind_inspection(self):
        pointer=self._bound(self.job/'source-color-current.json')
        if pointer.get('receipt_path')!=str(self.inspection_path):
            raise ValueError('preparation requires the current exact inspection receipt')
        if not isinstance(pointer.get('receipt_sha256'),str) or not re.fullmatch(r'[0-9a-f]{64}',pointer['receipt_sha256']):
            raise ValueError('source inspection pointer has no exact receipt checksum')
        self._bound_file(self.inspection_path,pointer.get('receipt_sha256'))
        value=self._bound(self.inspection_path)
        if value.get('job_id')!=self.job.name or value.get('plan_sha256')!=self.digest:
            raise ValueError('source inspection belongs to another task')
        paths=list(self.job.glob('native-official-source-color-inspection-*/business-result.json'))
        if len(paths)>64:raise ValueError('source inspection journal inventory exceeds bound')
        matches=[]
        for path in paths:
            outcome=_read(path,MAX_EVENT)
            if outcome.get('inspection_receipt',{}).get('path')==str(self.inspection_path):matches.append((path.parent,outcome))
        if len(matches)!=1:raise ValueError('preparation requires one closed official source inspection')
        journal,outcome=matches[0];self._bound(journal/'business-result.json')
        binding=self._bound(journal/'binding.json');retired=self._bound(journal/'retired-authority.json')
        count=outcome.get('native_operations')
        if (binding.get('backend')!=OFFICIAL or binding.get('purpose')!='inspect_source_color'
                or binding.get('job_id')!=self.job.name or binding.get('plan_sha256')!=self.digest
                or retired.get('job_id')!=self.job.name or retired.get('plan_sha256')!=self.digest
                or retired.get('journal_directory')!=str(journal) or list(journal.glob('*.unknown.json'))
                or outcome.get('status')!='source_color_metadata_inspected' or outcome.get('plan_sha256')!=self.digest
                or outcome.get('inspection_receipt')!={'path':str(self.inspection_path),'sha256':self.inputs[str(self.inspection_path)]}
                or outcome.get('pointer_sha256')!=self.inputs[str(self.job/'source-color-current.json')]
                or outcome.get('grade_applied') is not False or outcome.get('visual_verified') is not False
                or type(count) is not int or count!=(2 if self.plan.get('source_index_kind')=='local_verified' else 0)):
            raise ValueError('source inspection has no successful closed metadata-only authority')
        artifacts=[]
        for index in range(1,count+1):
            prefix=f'operation-{index:04d}'
            records={suffix:self._bound(journal/f'{prefix}.{suffix}.json')
                for suffix in ('prepared','dispatched','observed','verified','authority')}
            prepared,observed,verified=records['prepared'],records['observed'],records['verified']
            if ((prepared.get('tool'),prepared.get('action'))!=('timeline','export')
                    or prepared.get('operation_id')!=prefix or prepared.get('expected_context')!=self.expected_context
                    or any(prepared.get(k)!=v for k,v in binding.items())
                    or any(records['dispatched'].get(k)!=v or verified.get(k)!=v for k,v in prepared.items())
                    or verified.get('status')!='verified' or verified.get('value')!=observed.get('value')
                    or verified.get('readback')!=observed.get('snapshot')
                    or any(records['authority'].get(k)!=v for k,v in {'job_id':self.job.name,'plan_sha256':self.digest,
                        'operation_id':prefix,'journal_directory':str(journal)}.items())):
                raise ValueError('source inspection clock journal contradicts its native observation')
            artifact=verified.get('artifact') or {};path=Path(artifact.get('path',''))
            if (artifact.get('format')!='fcpxml' or not path.is_relative_to(self.job/'live-source-clock-evidence')
                    or not isinstance(artifact.get('sha256'),str) or not re.fullmatch(r'[0-9a-f]{64}',artifact['sha256'])):
                raise ValueError('source inspection has no scoped native clock artifact')
            self._bound_file(path,artifact.get('sha256'));artifacts.append(artifact)
        if artifacts!=outcome.get('artifacts'):raise ValueError('source inspection clock artifact inventory changed')

    def _bind_picture(self):
        from scripts.openmontage_preview import checked_picture
        checked=checked_picture(self.job,self.receipt)
        if checked is None:return
        pointer=self._bound(self.job/'picture-check-current.json');self._bound(pointer['receipt_path'])
        journal=Path(checked['official_review']['journal_directory'])
        for name in ('binding.json','publication.prepared.json','publication.verified.json','business-result.json','retired-authority.json'):
            self._bound(journal/name)
        prepared=_read(journal/'publication.prepared.json',MAX_EVENT)
        for path,sha in prepared['input_anchors'].items():self._bound_file(path,sha)

    def _snapshot_params(self):
        return {**super()._snapshot_params(),'grades':True}

    async def _snapshot(self,**kwargs):
        value=await super()._snapshot(**kwargs);reports=value.get('grades')
        rows=[row for track in value['structure']['tracks']['video']['tracks'] for row in track['items']]
        if not isinstance(reports,dict) or set(reports)!={row['timeline_item_id'] for row in rows}:
            raise ValueError('grade snapshot does not cover every current video item')
        for row in rows:
            report=reports[row['timeline_item_id']];item=report.get('item',{});versions=item.get('versions',{})
            current=versions.get('current')
            if (item.get('id')!=row['timeline_item_id'] or item.get('name')!=row['name']
                    or not isinstance(current,dict) or set(current)!={'versionName','versionType'}
                    or not isinstance(current['versionName'],str) or not current['versionName']
                    or type(current['versionType']) is not int or current['versionType'] not in (0,1)
                    or not isinstance(versions.get('local' if current['versionType']==0 else 'remote'),list)
                    or current['versionName'] not in versions['local' if current['versionType']==0 else 'remote']
                    or report.get('capabilities')!={'snapshot_only':True,'grade_parameters_complete':False,'mutation_capabilities':[]}):
                raise ValueError('grade version/identity metadata is incomplete')
            validate_graph_metadata(item.get('node_graph'));validate_graph_metadata(report.get('timeline_graph'))
            groups=report.get('color_groups',{})
            if (not isinstance(groups.get('groups'),list) or type(groups.get('count')) is not int
                    or groups.get('count')!=len(groups['groups']) or len(groups['groups'])>64):
                raise ValueError('grade color-group inventory is incomplete')
            for group in groups['groups']:
                validate_graph_metadata(group.get('pre_clip_graph'));validate_graph_metadata(group.get('post_clip_graph'))
            if item.get('color_group') is not None and item['color_group'] not in [g.get('name') for g in groups['groups']]:
                raise ValueError('active clip color group is not represented in the grade snapshot')
        return value

    async def __call__(self,tool,action,params=None):
        if (tool,action)!=('timeline_item_color','grade_boundary_report'):
            return await super().__call__(tool,action,params)
        compile_production_action(tool,action,params,self.context)
        if self.context!=self.expected_context or self.metadata is None or self.unknown:
            raise ValueError('grade metadata requires the verified current duplicate')
        if params['track_type']!='video' or params['track_index']!=1:
            raise ProductionActionError('grade metadata reads only the bound video cut')
        rows=self.metadata['structure']['tracks']['video']['tracks'][0]['items']
        if params['item_index']>=len(rows):raise ValueError('grade item locator is outside the current cut')
        return copy.deepcopy(self.metadata['grades'][rows[params['item_index']]['timeline_item_id']])


async def prepare_official_source_color(workspace,params):
    from scripts.resolve_internal_transport import execute_business_with_call
    async with OfficialColorPreparationBackend(workspace,params['plan_path'],params['plan_sha256'],params['inspection_receipt_path']) as backend:
        result=await execute_business_with_call(backend,Path(workspace),'prepare_source_color',params)
        fresh=await backend._snapshot();backend._assert_live(fresh);backend._check_anchors()
        if fresh!=backend.metadata:raise ValueError('native grade metadata changed before preparation verification')
        pointer=backend.job/'source-color-preparation-current.json';target=_read(pointer);path=Path(target['receipt_path'])
        if path.parent!=backend.job or path.resolve(strict=True)!=path or not re.fullmatch(r'source-color-preparation-[0-9a-f]{32}\.json',path.name):
            raise ValueError('color preparation receipt left its exact task')
        value=_read(path,MAX_EVENT);sha=_sha(path)
        if (target!={'receipt_path':str(path),'receipt_sha256':sha} or value.get('job_id')!=backend.job.name
                or value.get('plan_sha256')!=backend.digest or value.get('inspection_receipt_path')!=str(backend.inspection_path)
                or value.get('inspection_sha256')!=backend.inputs[str(backend.inspection_path)]
                or value.get('grade_applied') is not False or value.get('visual_verified') is not False):
            raise ValueError('color preparation publication is inconsistent')
        artifacts=[_read(p,MAX_EVENT)['artifact'] for p in sorted(backend.directory.glob('operation-*.verified.json'))]
        _event(backend.directory/'business-result.json',{'status':'source_color_preparation_verified','result':result,
            'plan_sha256':backend.digest,'native_operations':backend.sequence,'artifacts':artifacts,
            'preparation_receipt':{'path':str(path),'sha256':sha},'pointer_sha256':_sha(pointer),
            'input_anchors':{**backend.anchors,**backend.inputs},'grade_parameters_complete':False,
            'grade_applied':False,'visual_verified':False,'final_film':False})
    return result
