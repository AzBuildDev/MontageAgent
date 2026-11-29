from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from PIL import Image

from scripts.openmontage_color_balance import _controls, _white_balance
from scripts.resolve_balance_save_recovery import _assert_exact_snapshot
from scripts.resolve_color_apply_backend import EMPTY_NATIVE_VERSION_REPLY
from scripts.resolve_color_balance_backend import bind_color_balance_review, fallback_exposure_gain, measure_exposure_response
from scripts.resolve_official_mcp import OfficialProtocolError


class InitialBalanceReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_initial_match_requires_the_measured_ready_response_and_same_record_frame(self):
        with TemporaryDirectory() as temp:
            job=Path(temp)/'job'
            after={'path':'after.png','cut_index':1,'record_frame':101}
            before={**after,'path':'before.png'}
            native={'action':'capture_frame','params':{'path':after['path'],'item_index':0,'record_frame':101},
                    'expected_context':{'timeline_id':'matched'},'artifact':{'output':{'sha256':'b'*64}}}
            state={'context':{'timeline_id':'matched'}}
            measured=[{'cut_index':1,'exposure':{'status':'not_requested'}}]
            response={'status':'balance_response_ready_for_picture_review','plan_sha256':'plan','execution_sha256':'run',
                      'cuts':measured,'visual_verified':False,'final_film':False}
            evidence={'evidence':{'capture':{'frames':[before]}},'image_hashes':{'before.png':'a'*64}}
            files=MagicMock()
            files.obj.side_effect=lambda path,*_: evidence if Path(path).name=='picture.json' else response
            proof={'files':files,'prepared':{'picture_report_path':str(job/'picture.json'),'picture_report_sha256':'picture',
                    'cuts':[{'evidence':{'cut_index':1},'controls':{'midtone_gamma':None}}]},
                   'execution':{'after_frames':[after],'applied':[{'captured_grade':{'path':'grade.drx'}}]},
                   'execution_sha':'run','child':job/'child','roles':{'child':'matched'},
                   'segment':({1:native},{'child':state},state)}
            with patch('scripts.resolve_color_balance_backend.bind_balance_execution',new_callable=AsyncMock,return_value=proof), \
                    patch('scripts.resolve_color_balance_backend.measure_balance_frames',return_value=measured):
                matched=await bind_color_balance_review(Path(temp),str(job/'assembly-plan.json'),'plan')
                self.assertEqual(matched['comparisons'],[(1,101,('before.png','a'*64),('after.png','b'*64))])
                self.assertEqual(matched['match_directions'],{1:'preserve'})
                native['params']['record_frame']=102
                with self.assertRaisesRegex(ValueError,'同一原生镜头'):
                    await bind_color_balance_review(Path(temp),str(job/'assembly-plan.json'),'plan')
                native['params']['record_frame']=101
                response['execution_sha256']='other-run'
                with self.assertRaisesRegex(ValueError,'独立曝光检查'):
                    await bind_color_balance_review(Path(temp),str(job/'assembly-plan.json'),'plan')


class TerminalSaveSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_snapshot_stops_instead_of_retrying(self):
        expected = {'context': {'timeline_id':'owned'}, 'value': {}}
        client = MagicMock()
        client.__aenter__.return_value = client
        client._fixed_script = AsyncMock(return_value={'context': {'timeline_id':'different'}, 'value': {}})
        client.close_evidence.return_value = {'client_close_completed':True,'parent_exit_observed':True}
        with patch('scripts.resolve_balance_save_recovery.OfficialMCP', return_value=client) as opened:
            with self.assertRaisesRegex(ValueError, '与保存前'):
                await _assert_exact_snapshot('fixed readonly snapshot', expected)
        self.assertEqual(opened.call_count, 1)
        client._fixed_script.assert_awaited_once_with('fixed readonly snapshot')

    async def test_closed_independent_client_can_read_after_an_empty_sdk_reply(self):
        expected = {'context': {'timeline_id':'owned'}, 'value': {}}
        first, second = MagicMock(), MagicMock()
        for client in (first, second):
            client.__aenter__.return_value=client
            client.close_evidence.return_value={'client_close_completed':True,'parent_exit_observed':True}
        first._fixed_script=AsyncMock(side_effect=OfficialProtocolError('empty native reply',
            diagnostic=EMPTY_NATIVE_VERSION_REPLY['diagnostic']))
        second._fixed_script=AsyncMock(return_value=expected)
        with (patch('scripts.resolve_balance_save_recovery.OfficialMCP', side_effect=[first, second]),
              patch('scripts.resolve_balance_save_recovery.asyncio.sleep', new_callable=AsyncMock)):
            await _assert_exact_snapshot('fixed readonly snapshot', expected)
        first._fixed_script.assert_awaited_once_with('fixed readonly snapshot')
        second._fixed_script.assert_awaited_once_with('fixed readonly snapshot')


class ColorBalanceTests(unittest.TestCase):
    def setUp(self):
        self.rgb = Image.new('RGB',(320,180),(155,150,145))
        self.proposal = {'cut_index':1,'exposure':'lift_moderate','neutral_patch':[25,25,15,15],
                         'observation':'样本暗部仍可见，局部雪地受中性光照。'}

    def test_dark_subject_and_neutral_patch_get_separate_bounded_nodes(self):
        result = _controls(self.proposal,self.rgb,[{'p50':.14,'p99':.78}]*3)
        self.assertEqual(result['midtone_gamma'],.12)
        self.assertEqual(result['white_balance_status'],'measured_mild_rgb_trim')
        self.assertLess(result['rgb_gain']['r'],1)
        self.assertGreater(result['rgb_gain']['b'],1)
        self.assertEqual([set(row['params']) for row in result['nodes']], [{'space','gamma'},{'space','gain'}])

    def test_clipped_snow_protects_highlights_and_rejects_lift_for_bright_scene(self):
        result = _controls(self.proposal,self.rgb,[{'p50':.71,'p99':1.}]*3)
        self.assertEqual(result['nodes'],[])
        self.assertEqual(result['white_balance_status'],'preserve_highlights')

    def test_bright_night_scene_rejects_lift_even_without_clipped_highlights(self):
        result = _controls(self.proposal,self.rgb,[{'p50':.53,'p99':.73}]*3)
        self.assertEqual(result['midtone_gamma'],0)
        self.assertEqual(result['exposure_status'],'lift_rejected_on_already_bright_midtone')

    def test_colored_practical_is_not_a_white_reference(self):
        amber = Image.new('RGB',(320,180),(204,132,79))
        self.assertEqual(_white_balance(amber,[15,15,15,15]),(None,'patch_not_consistently_neutral_or_midrange'))
        with self.assertRaisesRegex(ValueError,'超出'):
            _white_balance(amber,[95,15,15,15])

    def test_arbitrary_flash_controls_not_accepted(self):
        with self.assertRaisesRegex(ValueError,'受支持'):
            _controls({**self.proposal,'lift':100},self.rgb,[{'p50':.14,'p99':.78}])

    def test_missing_optional_patch_keeps_exposure_and_leaves_white_balance_unchanged(self):
        proposal = {key: value for key, value in self.proposal.items() if key != 'neutral_patch'}
        metrics = [{'p50':.14,'p99':.78}] * 3
        result = _controls(proposal, self.rgb, metrics)
        self.assertEqual(result, _controls({**proposal, 'neutral_patch': None}, self.rgb, metrics))
        self.assertEqual(result['midtone_gamma'], .12)
        self.assertIsNone(result['rgb_gain'])
        del proposal['observation']
        with self.assertRaisesRegex(ValueError, '受支持'):
            _controls(proposal, self.rgb, metrics)

    def test_exposure_response_requires_visible_change_in_requested_direction(self):
        before = [{'p50':.14}]*3
        self.assertEqual(measure_exposure_response(.065,before,[{'p50':.1401}]*3)['status'],'response_below_threshold')
        self.assertEqual(measure_exposure_response(.065,before,[{'p50':.12}]*3)['status'],'response_below_threshold')
        self.assertEqual(measure_exposure_response(-.055,before,[{'p50':.12}]*3)['status'],'direction_confirmed')
        self.assertEqual(measure_exposure_response(0,before,before)['status'],'not_requested')

    def test_gain_revision_uses_headroom_and_keeps_requested_direction(self):
        self.assertAlmostEqual(fallback_exposure_gain(.065,[{'p99':.76}]*3),1.0975)
        self.assertLess(fallback_exposure_gain(-.055,[{'p99':1.0}]*3),1)
        with self.assertRaisesRegex(ValueError,'高光余量不足'):
            fallback_exposure_gain(.065,[{'p99':.95}]*3)
