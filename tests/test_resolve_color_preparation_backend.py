import copy
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from scripts import resolve_color_preparation_backend as preparation
from scripts.resolve_grade_actions import NATIVE_GRADE_HELPERS
from scripts.resolve_production_actions import compile_production_action
from tests import test_resolve_timeline_backend as attachment_fixture


def graph(count=1):
    return {'available':True,'num_nodes':count,'grade_parameters_complete':False,'nodes':[
        {'node_index':i,'lut':None,'cache_mode':0,'label':'','tools':[]} for i in range(1,count+1)]}


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    fixture_name='official-color-preparation-native-proof.json.gz'
    attach=attachment_fixture.TimelineAttachmentTests.attach
    def setUp(self):
        attachment_fixture.TimelineAttachmentTests.setUp(self)
        data=json.loads(gzip.decompress((Path(__file__).parent/'fixtures'/self.fixture_name).read_bytes()))
        self.journal=self.job/data['source_color_journal']
        for artifact in data['extra_clock_artifacts']:
            path=Path(artifact['path'].replace('@WORKSPACE@',str(self.root)));path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'<fixture-clock/>')
        pointer=self.job/'source-color-current.json';p=json.loads(pointer.read_text());self.inspection=Path(p['receipt_path'])
        sha=hashlib.sha256(self.inspection.read_bytes()).hexdigest();p['receipt_sha256']=sha;pointer.write_text(json.dumps(p))
        outcome=json.loads((self.journal/'business-result.json').read_text());outcome['inspection_receipt']['sha256']=sha;outcome['pointer_sha256']=hashlib.sha256(pointer.read_bytes()).hexdigest();(self.journal/'business-result.json').write_text(json.dumps(outcome))
        self.backend=preparation.OfficialColorPreparationBackend(self.root,self.plan_path,self.digest,str(self.inspection))
        native=json.loads((self.journal/'operation-0001.prepared.json').read_text())['preflight']
        self.snapshot['source_color']=copy.deepcopy(native['source_color'])
        self.snapshot['grades']={}
        for row in self.snapshot['structure']['tracks']['video']['tracks'][0]['items']:
            self.snapshot['grades'][row['timeline_item_id']]={'capabilities':{'snapshot_only':True,'grade_parameters_complete':False,'mutation_capabilities':[]},
                'item':{'id':row['timeline_item_id'],'name':row['name'],'versions':{'current':{'versionName':'Version 1','versionType':0},'local':['Version 1'],'remote':None},
                    'node_graph':graph(),'color_group':None,'cache':{'color_output':None,'fusion_output':None}},
                'timeline_graph':graph(0),'color_groups':{'count':0,'groups':[]},'gallery':{'available':True}}
        self.backend.context=self.backend.expected_context;self.backend.metadata=copy.deepcopy(self.snapshot)
        self.backend._script=AsyncMock(return_value=(copy.deepcopy(self.snapshot),self.backend.expected_context,'template-sha'))

    async def test_complete_snapshot_requests_real_grades_and_preserves_partial_parameter_boundary(self):
        value=await self.backend._snapshot()
        self.assertEqual(len(value['grades']),9)
        self.assertTrue(all(r['capabilities']['grade_parameters_complete'] is False for r in value['grades'].values()))
        self.assertEqual(self.backend._script.await_args.args[2],{'full':True,'inspection':True,'source_color':True,'grades':True})

    async def test_grade_getter_is_current_item_bound_and_detached(self):
        value=await self.backend('timeline_item_color','grade_boundary_report',{'track_type':'video','track_index':1,'item_index':0,'max_nodes':64})
        original=next(iter(self.backend.metadata['grades'].values()));self.assertEqual(value,original)
        value['item']['versions']['current']['versionName']='changed returned copy';self.assertNotEqual(value,original)
        self.backend._script.assert_not_called()

    async def test_wrong_locator_context_and_truncated_node_requests_are_rejected(self):
        for params in [{'track_type':'audio','track_index':1,'item_index':0,'max_nodes':64},
            {'track_type':'video','track_index':1,'item_index':99,'max_nodes':64},
            {'track_type':'video','track_index':1,'item_index':0,'max_nodes':3}]:
            with self.assertRaises(ValueError):await self.backend('timeline_item_color','grade_boundary_report',params)
        self.backend.context={'project_id':'other','timeline_id':'other'}
        with self.assertRaises(ValueError):await self.backend('timeline_item_color','grade_boundary_report',{'track_type':'video','track_index':1,'item_index':0,'max_nodes':64})

    async def test_unknown_graph_or_missing_grade_item_cannot_become_an_empty_grade(self):
        reports=self.backend._script.return_value[0]['grades'];identifier=next(iter(reports));reports[identifier]['item']['node_graph']={'available':False}
        with self.assertRaisesRegex(ValueError,'unavailable'):await self.backend._snapshot()
        del reports[identifier]
        with self.assertRaisesRegex(ValueError,'every current video item'):await self.backend._snapshot()

    async def test_unrepresented_version_or_active_group_rejects_preparation(self):
        report=next(iter(self.backend._script.return_value[0]['grades'].values()));report['item']['versions']['current']['versionName']='not listed'
        with self.assertRaisesRegex(ValueError,'version/identity'):await self.backend._snapshot()
        report['item']['versions']['current']['versionName']='Version 1';report['item']['color_group']='missing group'
        with self.assertRaisesRegex(ValueError,'active clip color group'):await self.backend._snapshot()

    def test_inspection_receipt_drift_is_detected_before_any_native_connection(self):
        self.inspection.write_text('{}')
        with self.assertRaisesRegex(ValueError,'bound color preparation input changed'):self.backend._check_anchors()
        with self.assertRaisesRegex(ValueError,'checksum changed'):
            preparation.OfficialColorPreparationBackend(self.root,self.plan_path,self.digest,str(self.inspection))

    def test_unclosed_or_unknown_inspection_cannot_authorize_preparation(self):
        (self.journal/'operation-0001.unknown.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'closed metadata-only'):
            preparation.OfficialColorPreparationBackend(self.root,self.plan_path,self.digest,str(self.inspection))

    def test_clock_artifact_corruption_is_rejected(self):
        value=json.loads((self.journal/'operation-0001.verified.json').read_text());Path(value['artifact']['path']).write_bytes(b'tampered clock')
        with self.assertRaisesRegex(ValueError,'checksum changed'):
            preparation.OfficialColorPreparationBackend(self.root,self.plan_path,self.digest,str(self.inspection))

    def test_foreign_inspection_and_current_pointer_changes_are_rejected(self):
        with self.assertRaisesRegex(ValueError,'current exact inspection'):
            preparation.OfficialColorPreparationBackend(self.root,self.plan_path,self.digest,str(self.job/'other.json'))
        path=self.job/'source-color-current.json';value=json.loads(path.read_text());value['receipt_sha256']='0'*64;path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):self.backend._check_anchors()

    def test_node_coverage_and_boolean_indices_are_not_silently_truncated(self):
        for value in [graph(65),{'available':False},graph()]:
            if value.get('num_nodes')==1:value['nodes'][0]['node_index']=True
            with self.assertRaises(ValueError):preparation.validate_graph_metadata(value)

    def test_grade_snapshot_flags_and_preflight_helpers_are_closed(self):
        for params in [{'full':True,'grades':True},{'full':True,'inspection':True,'grades':1}]:
            with self.assertRaises(ValueError):compile_production_action('production','snapshot',params,self.backend.context)
        _,script,_=compile_production_action('timeline','export',{'format':'fcpxml','path':'/out.fcpxml'},self.backend.context,preflight=self.snapshot)
        self.assertLess(script.index('def grade_boundary('),script.index('preflight = json.loads('))

    def test_grade_drift_rejects_clock_export_before_dispatch(self):
        value=copy.deepcopy(self.snapshot);next(iter(value['grades'].values()))['item']['node_graph']['nodes'][0]['label']='changed native label'
        with self.assertRaisesRegex(ValueError,'changed after the inspection read'):
            self.backend._validate('timeline','export',{'format':'fcpxml','path':str(self.job/'unused.fcpxml')},value)

    async def test_grade_metadata_does_not_authorize_version_or_grade_mutations(self):
        for tool,action,params in [('timeline_item_color','add_version',{'name':'forbidden','type':0}),
                ('timeline_item_color','safe_apply_drx',{'path':'/tmp/forbidden.drx'})]:
            with self.assertRaises(ValueError):await self.backend(tool,action,params)
        self.backend._script.assert_not_called()


class NativeGradeHelperTests(unittest.TestCase):
    def scope(self,*,groups=None):
        node=SimpleNamespace(GetNumNodes=lambda:1,GetLUT=lambda i:None,GetNodeCacheMode=lambda i:0,
            GetNodeLabel=lambda i:'',GetToolsInNode=lambda i:[])
        item=SimpleNamespace(GetUniqueId=lambda:'item',GetName=lambda:'clip',GetColorGroup=lambda:None,
            GetCurrentVersion=lambda:{'versionName':'Version 1','versionType':0},GetVersionNameList=lambda t:['Version 1'] if t==0 else None,
            GetNodeGraph=lambda:node,GetIsColorOutputCacheEnabled=lambda:None,GetIsFusionOutputCacheEnabled=lambda:None)
        scope={'integer':int,'p':SimpleNamespace(GetColorGroupsList=lambda:groups,GetGallery=lambda:None),
            't':SimpleNamespace(GetNodeGraph=lambda:node)};exec(NATIVE_GRADE_HELPERS,scope)
        return scope,item,node

    def test_sdk_values_unknowns_and_read_only_capabilities_are_preserved(self):
        scope,item,_=self.scope(groups=[]);value=scope['grade_boundary'](item)
        self.assertIsNone(value['item']['versions']['remote']);self.assertEqual(value['capabilities']['mutation_capabilities'],[])
        self.assertFalse(value['item']['node_graph']['grade_parameters_complete'])
        scope,_,_=self.scope(groups=None);self.assertEqual(scope['grade_boundary'](item)['color_groups'],{'count':None,'groups':None})

    def test_native_node_limits_and_unserializable_values_fail_without_guessing(self):
        scope,item,node=self.scope(groups=[]);node.GetNumNodes=lambda:65
        with self.assertRaisesRegex(ValueError,'complete node bound'):scope['grade_boundary'](item)
        for value in [object(),float('nan'),'x'*4097]:
            with self.assertRaises(ValueError):scope['grade_json'](value)


if __name__=='__main__':unittest.main()
