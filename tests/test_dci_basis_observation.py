"""Offline checks for the fixed read-only native DCI observation."""
import unittest
import copy
import asyncio
import json
import hashlib
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from scripts.resolve_production_actions import ACTION, compile_production_action, ProductionActionError
from scripts.resolve_source_color_backend import derive_dci_basis
from scripts.resolve_color_apply_backend import OfficialColorApplyBackend


class DciBasisObservationTests(unittest.TestCase):
    def test_official_guard_persists_bound_native_observation(self):
        with tempfile.TemporaryDirectory() as temp:
            backend = object.__new__(OfficialColorApplyBackend)
            backend.claimed_child = Path(temp).resolve(); backend.digest = 'a' * 64; backend.prepared_sha = 'b' * 64
            backend.context = backend.expected_context = {'project_id':'project','timeline_id':'child'}
            backend.metadata = {'context':backend.context}; backend.unknown = False
            backend.prepared = {'cuts':[{'cut_index':1,'source_binding':{'source_path':'/tmp/source.mov'}}]}
            backend._role = MagicMock(return_value='child'); backend._check_claim = MagicMock()
            backend._check_anchors = MagicMock(); backend._pin_file = MagicMock()
            backend.dci_basis_records = []
            native = backend.claimed_child/'applied.drx'; native.write_bytes(b'native grade')
            native_sha = hashlib.sha256(native.read_bytes()).hexdigest()
            backend.exports = {('child','applied',0):{'drx':str(native)}}
            backend.execution_files = {str(native):{'sha256':native_sha}}
            backend.observe_dci_basis = AsyncMock(return_value={'native':'observed'})
            expected = {'source_resolution':'4096x2160', 'timeline_dimensions':[1920,1080]}
            candidate = {'timeline_item_id':'item','media_pool_item_id':'media','item_index':0}
            with patch('scripts.resolve_source_color_backend.derive_dci_basis', return_value=expected):
                self.assertEqual(asyncio.run(backend.dci_roundtrip_basis(1, candidate, 'applied', str(native), native_sha)), expected)
            files = list(backend.claimed_child.glob('dci-basis-*.json'))
            self.assertEqual(len(files), 1)
            evidence = json.loads(files[0].read_text())
            self.assertEqual(evidence['observation'], {'native':'observed'})
            self.assertEqual(evidence['context'], backend.context)
            self.assertEqual((evidence['stage'], evidence['native_export'], evidence['native_export_sha256']),
                             ('applied', str(native), native_sha))
            with self.assertRaises(ValueError):
                asyncio.run(backend.dci_roundtrip_basis(1, candidate, 'final', str(native), native_sha))
            self.assertFalse(evidence['visual_verified'])
            backend._pin_file.assert_called_once_with(files[0])
    def test_basis_requires_exact_prepared_source_geometry_and_native_settings(self):
        pipeline = {'colorScienceMode':'davinciYRGB', 'colorSpaceTimeline':'Rec.709 Gamma 2.4',
                    'colorSpaceOutput':'Rec.709 Gamma 2.4', 'separateColorSpaceAndGamma':'0',
                    'isAutoColorManage':'0', 'hdrMasteringOn':'0', 'hdrDolbyControlsOn':'0',
                    'hdr10PlusControlsOn':'0', 'timeline_settings':{'useCustomSettings':'0'}}
        binding = {'cut_index':1, 'timeline_item_id':'parent', 'media_pool_item_id':'media', 'source_path':'/tmp/source.mov'}
        cut = {'cut_index':1, 'source_binding':binding,
               'recipe':{'profile':'tagged_rec709', 'source_conversion_applied':False}}
        transform = {k:0 for k in ('Pan','Tilt','ZoomX','ZoomY','ZoomGang','RotationAngle','AnchorPointX','AnchorPointY','Pitch','Yaw','FlipX','FlipY')}
        crop = {k:0 for k in ('CropLeft','CropRight','CropTop','CropBottom','CropSoftness','CropRetain')}
        prep = {'look':'natural_sdr', 'cuts':[cut], 'pipeline':pipeline,
                'review_candidates':[{'timeline_item_id':'parent','media_pool_item_id':'media'}],
                'review_geometry':[{'transform':transform,'crop':crop}]}
        child = {'timeline_item_id':'child','media_pool_item_id':'media'}
        observation = {'timeline_item_id':'child', 'media_pool_item_id':'media',
                       'properties':{'File Path':'/tmp/source.mov','Resolution':'4096x2160', 'PAR':'1.0', 'Pixel Aspect Ratio':None},
                       'project_settings':{**{k:v for k,v in pipeline.items() if k != 'timeline_settings'},
                                           'timelineResolutionWidth':'1920','timelineResolutionHeight':'1080'},
                       'timeline_settings':{'useCustomSettings':'0'}, 'geometry':{**transform, **crop}}
        self.assertEqual(derive_dci_basis(prep, cut, child, observation),
                         {'source_resolution':'4096x2160','timeline_dimensions':[1920,1080]})
        for raw in ('1.0','Square'):
            for other in (None,'','1.0','Square'):
                native=copy.deepcopy(observation);native['properties'].update(PAR=raw,**{'Pixel Aspect Ratio':other})
                with self.subTest(par=raw,other=other):
                    self.assertEqual(derive_dci_basis(prep,cut,child,native),{'source_resolution':'4096x2160','timeline_dimensions':[1920,1080]})
        for raw in ('square','SQUARE','Square ','1:1',1.0,True,'1.1'):
            native=copy.deepcopy(observation);native['properties']['PAR']='Square';native['properties']['Pixel Aspect Ratio']=raw
            with self.subTest(conflicting_par=raw),self.assertRaises(ValueError):derive_dci_basis(prep,cut,child,native)
        for section, key, changed in [('properties','Resolution','3840x2160'), ('properties','PAR','1.1'),
                                       ('geometry','RotationAngle',90), ('project_settings','hdrMasteringOn','1')]:
            bad = copy.deepcopy(observation); bad[section][key] = changed
            with self.subTest(section=section,key=key), self.assertRaises(ValueError):
                derive_dci_basis(prep, cut, child, bad)
        with self.assertRaises(ValueError): derive_dci_basis(prep, cut, {**child,'media_pool_item_id':'other'}, observation)
        bad_prep = copy.deepcopy(prep); bad_prep['review_geometry'][0]['transform']['ZoomX'] = None
        bad_observation = copy.deepcopy(observation); bad_observation['geometry']['ZoomX'] = None
        with self.assertRaises(ValueError): derive_dci_basis(bad_prep, cut, child, bad_observation)
    def test_observation_binds_item_media_and_source(self):
        data = {'track_type':'video', 'track_index':1, 'item_index':0, 'timeline_item_id':'item',
                'media_pool_item_id':'media', 'path':'/tmp/source.mov'}
        spec, _, _ = compile_production_action('timeline_item', 'dci_basis_observation', data,
                                                {'project_id':'project', 'timeline_id':'timeline'})
        self.assertFalse(spec.writes)
        clip = SimpleNamespace(GetUniqueId=lambda:'media', GetClipProperty=lambda:{
            'File Path':'/tmp/source.mov', 'Resolution':'4096x2160', 'PAR':'1.0'})
        item = SimpleNamespace(GetUniqueId=lambda:'item', GetMediaPoolItem=lambda:clip, GetProperty=lambda key:0)
        scope = {'data':data, 'locator':lambda:item, 't':SimpleNamespace(GetSetting=lambda key:'0'),
                 'p':SimpleNamespace(GetSetting=lambda key:'1920' if key.endswith('Width') else '1080')}
        exec(ACTION['timeline_item', 'dci_basis_observation'].body, scope)
        self.assertEqual(scope['value']['properties']['Resolution'], '4096x2160')
        self.assertEqual(scope['value']['media_pool_item_id'], 'media')
        for changes in ({'media_pool_item_id':'other'}, {'timeline_item_id':'other'}, {'path':'/tmp/other.mov'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                exec(ACTION['timeline_item', 'dci_basis_observation'].body, {**scope, 'data':{**data, **changes}})
        for changes in ({'track_type':'audio'}, {'path':'relative.mov'}, {'path':'/tmp/../other.mov'}):
            with self.subTest(changes=changes), self.assertRaises(ProductionActionError):
                compile_production_action('timeline_item', 'dci_basis_observation', {**data, **changes},
                                          {'project_id':'project', 'timeline_id':'timeline'})


if __name__ == '__main__': unittest.main()
