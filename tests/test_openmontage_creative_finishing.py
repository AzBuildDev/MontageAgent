import unittest
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.openmontage_creative_finishing import _creative_roundtrip, _finishing_nodes, _verify_values, style_nodes
from scripts.openmontage_creative_publication import _stage
from scripts.openmontage_creative_review import _checked_review
from scripts.resolve_color_child_binding import _Files
from scripts.resolve_creative_apply_recovery import _is_creative_export_script_failure, _readback_transition
from scripts.resolve_hdr_managed_creative import _hdr_style_card


class CreativeFinishingTests(unittest.TestCase):
    def test_initial_match_can_display_the_checked_creative_stage(self):
        from scripts.openmontage_creative_finishing import creative_finishing_state
        from scripts.resolve_production_backend import _sha
        with TemporaryDirectory() as directory:
            root=Path(directory).resolve()
            parent=root/'openmontage-app-parent'; parent.mkdir()
            child=root/'openmontage-app-child'; child.mkdir()
            review=child/'balance-flash-review.json'; review.write_text('{}')
            folder=child/'creative-finishing';folder.mkdir()
            (folder/'preparation.json').write_text(json.dumps({'status':'creative_prepared','job_id':parent.name,
                'plan_sha256':'plan','balance_review_sha256':_sha(review)}))
            state=creative_finishing_state(parent,'plan',{'color_balance_execution_status':'balance_picture_checked_pending_style',
                'color_balance_review_receipt_path':str(review)})
            self.assertEqual(state['creative_finishing_status'],'creative_prepared')

    def setUp(self):
        self.decision = {'palette':'cool_subtle','density':'neutral','saturation':'slightly_muted',
                         'black_point':'slightly_lift','reason':'保留街灯暖色，略收束雪景的饱和度。'}

    def test_creative_apply_readback_can_change_only_the_target_node_graph(self):
        active_version={'versionName':'Montage SDR Creative abc','versionType':0}
        old={'rendering':False,'grades':{item:{'item':{'node_graph':{'num_nodes':1},
              'versions':{'current':active_version}}} for item in ('target','neighbor')}}
        new=copy.deepcopy(old)
        new['grades']['target']['item']['node_graph']['num_nodes']=4
        params={'timeline_item_id':'target','expected_version':active_version,'expected_nodes':4}
        _readback_transition(old,new,params)
        with self.assertRaisesRegex(ValueError,'指定镜头'):
            _readback_transition(old,old,params)
        new['grades']['neighbor']['item']['node_graph']['num_nodes']=2
        with self.assertRaisesRegex(ValueError,'指定镜头'):
            _readback_transition(old,new,params)

    def test_empty_creative_export_requires_a_closed_script_failure(self):
        failure={'status':'unknown','automatic_retry_allowed':False,'failure':{'kind':'official_protocol_error',
                 'diagnostic':{'reason':'official_script_error','exception_type':'ValueError','error_sha256':'a'*64}}}
        self.assertTrue(_is_creative_export_script_failure(failure))
        self.assertFalse(_is_creative_export_script_failure({**failure,'automatic_retry_allowed':True}))
        for key,value in (('reason','timeout'),('exception_type','RuntimeError'),('error_sha256','invalid')):
            with self.subTest(key=key):
                altered=copy.deepcopy(failure)
                altered['failure']['diagnostic'][key]=value
                self.assertFalse(_is_creative_export_script_failure(altered))

    def test_saturation_is_authored_in_native_drx_units(self):
        palette, density = style_nodes(self.decision)
        self.assertEqual(palette['params']['saturation'], .96)
        self.assertEqual(density['params']['lift'], {'master':.006})
        _verify_values(palette,{'enabled':True,'keyframed':False,
            'params':{'saturation':.9599999785,'offset':{'r':-.004,'g':0.,'b':.004}}})
        with self.assertRaisesRegex(ValueError,'控制参数'):
            _verify_values(palette,{'enabled':True,'keyframed':False,
                'params':{'saturation':4.,'offset':{'r':-.004,'g':0.,'b':.004}}})

    def test_saturation_preserve_accepts_only_an_omitted_unity_control(self):
        palette, _ = style_nodes({**self.decision,'saturation':'preserve'})
        parsed = {'enabled':True,'keyframed':False,
                  'params':{'saturation':50,'offset':{'r':-.004,'g':0.,'b':.004}},
                  'correctors':[{'parameters':[{'id':100663421,'value':-.004}]}]}
        _verify_values(palette, parsed)
        changed_palette, _ = style_nodes(self.decision)
        with self.assertRaisesRegex(ValueError,'控制参数'):
            _verify_values(changed_palette, parsed)
        parsed['correctors'][0]['parameters'].append({'id':100663301,'value':50})
        with self.assertRaisesRegex(ValueError,'控制参数'):
            _verify_values(palette, parsed)

    def test_hdr_finishing_without_explicit_card_uses_checked_model_decision(self):
        intent = {'delivery': 'dolby_vision', 'creative_direction': '克制的冬日观察'}
        card = _hdr_style_card(intent, self.decision)
        self.assertEqual(card['reference_source'], intent['creative_direction'])
        self.assertEqual(card['palette'], '轻微冷调')
        self.assertEqual(card['saturation'], '轻微降低饱和度')
        self.assertIn('禁用 SDR LUT', card['hdr_constraints'])
        self.assertNotIn('style_card', intent)
        explicit = {**card, 'palette': '保留街灯暖色'}
        self.assertEqual(_hdr_style_card({**intent, 'style_card': explicit}, self.decision), explicit)
        with self.assertRaises(ValueError):
            _hdr_style_card(intent, {**self.decision, 'palette': 'unsupported'})

    def test_arbitrary_parameters_and_identity_are_not_creative_approval(self):
        with self.assertRaisesRegex(ValueError,'受限控制'):
            style_nodes({**self.decision,'lut_path':'unknown.cube'})
        with self.assertRaisesRegex(ValueError,'可见调整'):
            style_nodes({**self.decision,'palette':'preserve','saturation':'preserve','black_point':'hold'})

    def test_only_independent_palette_scalar_order_can_change(self):
        nodes = style_nodes(self.decision)
        values = [{'id':100663421,'value':-.004},{'id':100663423,'value':.004},{'id':100663301,'value':.96}]
        expected = ([{'params':{'gain':1}}, {'correctors':[{'type':1,'enabled':True,'parameters':values}]},
                     {'params':{'lift':.006}}],[(0,1,64,64),(1,2,64,64)])
        actual = copy.deepcopy(expected)
        scalars = actual[0][1]['correctors'][0]['parameters']
        scalars.insert(0,scalars.pop())
        self.assertTrue(_creative_roundtrip(actual,expected,nodes))
        scalars[0]['value']=1
        self.assertFalse(_creative_roundtrip(actual,expected,nodes))

    def test_sdr_grain_is_appended_only_when_explicitly_selected(self):
        original = style_nodes(self.decision)
        self.assertEqual(_finishing_nodes(self.decision, "none"), original)
        palette, density, grain = _finishing_nodes(self.decision, "subtle_grain")
        self.assertEqual([palette, density], original)
        parsed = {"enabled": True, "keyframed": False, "ofxTools": [{
            "pluginId": "com.blackmagicdesign.resolvefx.filmgrain",
            "enabled": True, "instanceId": "OfxImageEffectContextFilter",
            "params": {"resolvefxVersion": "3.3", "filmGrainPresets": "GRAIN_PRE_CUSTOM",
                       "GrainStrength": 0.12},
        }]}
        _verify_values(grain, parsed)
        for key, value in (("GrainStrength", 0), ("filmGrainPresets", "default")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Film Grain"):
                altered = copy.deepcopy(parsed)
                altered["ofxTools"][0]["params"][key] = value
                _verify_values(grain, altered)
        with self.assertRaisesRegex(ValueError, "enabled native Film Grain"):
            _verify_values(grain, {**parsed, "ofxTools": []})

    def test_delivery_rechecks_observations_against_raw_flash_response(self):
        with TemporaryDirectory() as path:
            folder = Path(path).resolve()
            pairs = [{'record_frame': 216000}]
            row = {'record_frame': 216000, 'acceptable': True, 'geometry_preserved': True,
                   'shadow_and_highlight_detail_preserved': True, 'observation': '雪面高光保留细节。'}
            proof = {'folder': folder, 'files': _Files(), 'pairs': pairs, 'operation_sha256': 'b'*64}
            receipt = folder/'picture-review.json'
            receipt.write_text(json.dumps({'status':'creative_picture_checked','model_id':'deepseek-flash',
                'plan_sha256':'a'*64,'execution_sha256':'b'*64,'input_pairs':pairs,'final_film':False,
                'observations':[row]}))
            raw = folder/'picture-batch-001.json'
            response = {'model':'deepseek-flash','object':'chat.completion','choices':[{
                'finish_reason':'stop','message':{'role':'assistant','content':json.dumps({'pairs':[row]})}}]}
            raw.write_text(json.dumps(response))
            self.assertEqual(_checked_review(proof,'a'*64)['path'],str(receipt))
            proof['files'] = _Files()
            response['choices'][0]['message']['content'] = json.dumps({'pairs':[{**row,'acceptable':False}]})
            raw.write_text(json.dumps(response))
            with self.assertRaisesRegex(ValueError,'逐批原始结果'):
                _checked_review(proof,'a'*64)

    def test_creative_publication_reuses_identical_staging_without_replacing_evidence(self):
        with TemporaryDirectory() as path:
            artifact = Path(path).resolve()/'publication.json'
            _stage(artifact,b'{"plan":"approved"}')
            original = artifact.stat()
            _stage(artifact,b'{"plan":"approved"}')
            self.assertEqual(artifact.stat().st_ino,original.st_ino)
            with self.assertRaisesRegex(ValueError,'checksum changed'):
                _stage(artifact,b'{"plan":"different"}')
            self.assertEqual(artifact.read_bytes(),b'{"plan":"approved"}')
