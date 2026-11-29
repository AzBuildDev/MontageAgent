"""Joint coordinator/ownership regressions; fixtures are not SDK or pixel evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_effects as effects
from scripts import openmontage_retime as retime
from scripts import openmontage_retime_effects as joint
from scripts import openmontage_retime_job as speed
from scripts import openmontage_native_history as history
from scripts import openmontage_preview as preview
from tests import test_openmontage_retime_effects as fixtures
from tests import test_openmontage_effect_jobs as jobs


class JointSamplingTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.CombinedNativeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.verified = self.f.verify()
        f = self.f.fixture
        self.curves = f.curves
        self.media = f.fixture.media
        self.candidates = joint.joint_review_candidates(self.verified, f.fixture.candidates,
            self.curves, self.f.effects, self.media)

    def test_raw_indexes_single_source_windows_and_rational_curve_positions(self):
        self.assertEqual([row['item_index'] for row in self.candidates], [0, 2, 3])
        self.assertEqual([row['record_frame'] for row in self.candidates[0]['frames']], [100, 109, 117])
        self.assertEqual([row['record_frame'] for row in self.candidates[1]['frames']], [130, 139, 147])
        for row in self.candidates[0]['frames']:
            position = retime.mapped_source_position(self.curves[0], row['record_frame'])
            self.assertEqual(row['expected_source_frame'], position.numerator // position.denominator)
            self.assertLess(row['record_frame'], 118)

    def test_inside_blend_curve_samples_are_composites_not_single_clip_speed_samples(self):
        original = copy.deepcopy(self.curves)
        singles = joint.joint_speed_samples(self.curves, self.candidates, self.f.effects)[1]
        composites = effects.dissolve_review_positions(self.f.effects[0], self.curves)
        self.assertNotIn(118, [row['record_frame'] for row in singles])
        self.assertIn(118, composites)
        self.assertIn(123, composites)
        self.assertEqual(composites, [117, 118, 123, 124, 129, 130])
        self.assertEqual(joint.review_frame_counts({'retime_variant': {'curves': self.curves,
            'review_candidates': self.candidates}, 'effects_variant': {'effects': self.f.effects}}), (6, len(singles)))
        self.assertEqual(self.curves, original)

    def test_curve_boundary_inside_blend_keeps_both_sides_and_mid_segment(self):
        f = self.f.fixture
        curves = retime.compile_retimes(f.receipt, f.fixture.current, f.fixture.candidates,
            f.fixture.media, f.fixture.limits, [{'cut': 1, 'points': [
                {'record_frame': 0, 'source_offset_frame': 0},
                {'record_frame': 20, 'source_offset_frame': 10},
                {'record_frame': 24, 'source_offset_frame': 30}]}])
        positions = effects.dissolve_review_positions(self.f.effects[0], curves)
        for frame in (119, 120, 121, 122, 123):
            self.assertIn(frame, positions)
        self.assertEqual(len(positions), 10)
        outside = joint.joint_speed_samples(curves, self.candidates, self.f.effects)[1]
        self.assertTrue(all(row['record_frame'] < 118 for row in outside))
        self.assertGreaterEqual(len(outside), 3)

    def test_starved_or_out_of_clip_speed_windows_reject(self):
        for window in ((100, 102), (99, 118), (100, 125)):
            with self.subTest(window=window), self.assertRaisesRegex(ValueError, 'three independent'):
                retime.speed_review_frames(self.curves[0], single_clip_window=window)

    def test_joint_picture_gate_requires_every_extra_composite_and_own_curve_frame(self):
        with tempfile.TemporaryDirectory() as folder:
            job = Path(folder).resolve()
            receipt = {'timeline_items': [row['item'] for row in self.verified['clips']],
                'retime_variant': {'curves': self.curves, 'review_candidates': self.candidates},
                'effects_variant': {'effects': self.f.effects}}
            composites = []
            for frame in effects.dissolve_review_positions(self.f.effects[0], self.curves):
                image = job / f'composite-{frame}.png'
                image.write_bytes(b'synthetic image')
                composites.append({'path': str(image), 'after_cut': 1, 'record_frame': frame,
                    'left_item_id': receipt['timeline_items'][0]['id'],
                    'right_item_id': receipt['timeline_items'][1]['id']})
            checked = {'effects_review': {'status': 'explicit_frame_observations', 'frames': composites,
                'observations': [{'path': row['path'], 'observation': 'synthetic composite'} for row in composites]}}
            effects.checked_effect_frames(job, receipt, checked)
            wrong = copy.deepcopy(checked)
            wrong['effects_review']['frames'].pop(2)
            wrong['effects_review']['observations'].pop(2)
            with self.assertRaisesRegex(ValueError, 'every effect composite'):
                effects.checked_effect_frames(job, receipt, wrong)
            frames = []
            for row in joint.joint_speed_samples(self.curves, self.candidates, self.f.effects)[1]:
                image = job / f'speed-{row["record_frame"]}.png'
                image.write_bytes(b'synthetic image')
                frames.append({**row, 'cut_index': 1, 'path': str(image)})
            checked['retime_review'] = {'frames': frames, 'observations': [
                {'path': row['path'], 'observation': 'synthetic speed'} for row in frames]}
            speed.checked_retime_frames(job, receipt, checked)
            checked['retime_review']['frames'].pop()
            with self.assertRaisesRegex(ValueError, 'every current curve sample'):
                speed.checked_retime_frames(job, receipt, checked)

    def test_normal_and_speed_only_counts_preserve_existing_behavior(self):
        self.assertEqual(joint.review_frame_counts({}), (0, 0))
        self.assertEqual(joint.review_frame_counts({'effects_variant': {'effects': self.f.effects}}), (5, 0))
        self.assertEqual(joint.review_frame_counts({'retime_variant': {'curves': self.curves}}),
            (0, len(retime.speed_review_frames(self.curves[0]))))


class JointNativeGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixtures.CombinedNativeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.verified = self.f.verify()

    async def test_excluding_only_bound_transition_preserves_every_existing_native_parameter(self):
        f = self.f.fixture
        before = f.fixture.original
        # Original and joint fixture share the same existing grade/audio content.
        await joint.verify_speed_effect_parameters(f.fixture.root, before,
            f.sequence['entry'], f.fixture.target, self.verified)
        for replacement in ('existing-grade-and-effects-CHANGED',):
            f.write(self.f.xml.replace('existing-grade-and-effects', replacement, 1))
            with self.assertRaisesRegex(ValueError, 'existing native grade or audio'):
                await joint.verify_speed_effect_parameters(f.fixture.root, before,
                    f.sequence['entry'], f.fixture.target, self.verified)

    async def test_wrong_transition_identity_type_or_count_cannot_be_excluded(self):
        f = self.f.fixture
        for xml in (self.f.xml.replace('native-transition', 'other-transition'),
                    self.f.xml.replace('Sm2TiTransition', 'Sm2TiGenerator')):
            f.write(xml)
            with self.assertRaisesRegex(ValueError, 'unbound native effect'):
                await joint.verify_speed_effect_parameters(f.fixture.root, f.fixture.original,
                    f.sequence['entry'], f.fixture.target, self.verified)
        f.write(self.f.xml)
        self.verified['transition_count'] = 2
        with self.assertRaisesRegex(ValueError, 'existing native grade or audio'):
            await joint.verify_speed_effect_parameters(f.fixture.root, f.fixture.original,
                f.sequence['entry'], f.fixture.target, self.verified)

    async def test_existing_inactive_grade_radiometry_and_old_audio_effects_remain_exact(self):
        f = self.f.fixture
        additions = ('<pLmVerTable><Inactive>retained-grade</Inactive></pLmVerTable>'
            '<Radiometry>retained-light</Radiometry>')
        audio = '<AudioTrackVec><EffectFiltersBA>retained-audio-effect</EffectFiltersBA></AudioTrackVec>'
        original = f.fixture.xml.replace('</Sm2TiVideoClip>', additions + '</Sm2TiVideoClip>', 1).replace(
            '<AudioTrackVec>original-audio</AudioTrackVec>', audio)
        joint_xml = self.f.xml.replace('</Sm2TiVideoClip>', additions + '</Sm2TiVideoClip>', 1).replace(
            '<AudioTrackVec>original-audio</AudioTrackVec>', audio)
        f.fixture.write_archive(f.fixture.original, original)
        f.write(joint_xml)
        await joint.verify_speed_effect_parameters(f.fixture.root, f.fixture.original,
            f.sequence['entry'], f.fixture.target, self.verified)
        for token in ('retained-grade', 'retained-light', 'retained-audio-effect'):
            f.write(joint_xml.replace(token, 'changed-' + token))
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, 'existing native grade or audio'):
                await joint.verify_speed_effect_parameters(f.fixture.root, f.fixture.original,
                    f.sequence['entry'], f.fixture.target, self.verified)

    def test_exported_cloned_id_maps_are_checked_before_native_import_not_claimed_as_live_sdk(self):
        f = self.f.fixture
        # A DRT has regenerated IDs; this is an offline binding, not a SDK observation.
        xml = f.xml.replace('DbId="new-item-', 'DbId="item-')
        f.write(xml)
        receipt = {'working_timeline': f.current, 'retime_variant': {'basis_receipt': f.receipt,
            'basis_candidates': f.fixture.candidates, 'exported_sequence': f.sequence, 'curves': f.curves}}
        with patch.object(fixtures.native, 'codec_maps', return_value=f.maps):
            value = joint.verify_exported_speed_maps(f.fixture.root, f.fixture.target, f.sequence,
                self.verified, receipt, f.fixture.media)
            self.assertEqual(value['status'], 'offline_exported_speed_maps_verified')
            self.assertFalse(value['native_import_verified'])
            f.maps[1]['form'] = 'retimed'
            with self.assertRaisesRegex(ValueError, 'unrequested native speed map'):
                joint.verify_exported_speed_maps(f.fixture.root, f.fixture.target, f.sequence,
                    self.verified, receipt, f.fixture.media)

    async def test_fresh_speed_basis_never_uses_stored_proof_in_place_of_live_readback(self):
        current, candidates, media = self.f.compiler_args(self.verified)[1:4]
        receipt = {'timeline_items': [row['item'] for row in self.verified['clips']],
            'retime_variant': {'workspace_root': str(self.f.fixture.fixture.root), 'geometry': ['current']}}
        with (patch.object(speed, 'read_video_probes', new=AsyncMock(return_value=(['fresh probes'], ['current']))),
              patch.object(speed, 'verify_variant_live', new=AsyncMock(return_value=self.verified)) as verify):
            proof = await joint.fresh_speed_basis(AsyncMock(), receipt, current, candidates, media)
            self.assertEqual(proof, self.verified)
            self.assertEqual(verify.await_args.args[4], ['fresh probes'])
            receipt['retime_variant']['geometry'] = ['stale']
            with self.assertRaisesRegex(ValueError, 'current repaired picture'):
                await joint.fresh_speed_basis(AsyncMock(), receipt, current, candidates, media)
        call = AsyncMock()
        self.assertIsNone(await joint.fresh_speed_basis(call, {}, current, candidates, media))
        call.assert_not_awaited()

    async def test_raw_transition_reader_never_calls_source_frame_or_transform_on_non_media(self):
        calls = []
        async def call(tool, action, params=None):
            calls.append((action, params))
            if action == 'get_items':
                return {'items': [row['item'] for row in self.f.raw_probes]}
            index = params['item_index']
            probe = self.f.raw_probes[index]
            if action == 'get_unique_id':
                return {'id': probe['item']['id']}
            if action == 'get_media_pool_item':
                return probe['media']
            self.assertNotEqual(index, 1)
            if action == 'get_source_start_frame':
                return {'frame': probe['source_start']}
            if action == 'get_source_end_frame':
                return {'frame': probe['source_end']}
            if action in {'get_transform', 'get_crop'}:
                return {}
            raise AssertionError(action)
        probes, geometry = await speed.read_video_probes(call, allow_transitions=True)
        self.assertEqual(probes, self.f.raw_probes)
        self.assertEqual(len(geometry), 3)
        self.assertEqual(len([row for row in calls if row[0] == 'get_source_end_frame']), 3)

    def test_joint_checkpoint_binds_all_speed_maps_after_classifying_raw_transitions(self):
        f = self.f.fixture
        receipt = {'retime_variant': {'workspace_root': str(f.fixture.root), 'basis_receipt': f.receipt,
            'basis_candidates': f.fixture.candidates, 'exported_sequence': f.sequence, 'curves': f.curves},
            'effects_variant': {'effects': self.f.effects}}
        state = {'current': f.current, 'video_probes': self.f.raw_probes, 'retime_media': f.fixture.media}
        with patch.object(fixtures.native, 'codec_maps', return_value=f.maps):
            value = history.bind_native_sequence(f.fixture.target, receipt, state)
            self.assertEqual(value['raw_timeline_items'], [row['item'] for row in self.f.raw_probes])
            self.assertEqual(value['speed_map_count'], 1)
            state['video_probes'][2]['source_end'] += 1
            with self.assertRaisesRegex(ValueError, 'SDK source ending'):
                history.bind_native_sequence(f.fixture.target, receipt, state)


class JointPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = jobs.EffectJobPublicationTests()
        await self.f.asyncSetUp()
        self.addCleanup(self.f.doCleanups)
        self.receipt = self.f.receipt
        curves = retime.compile_retimes(self.f.native.fixture.receipt, self.f.native.fixture.current,
            self.f.native.fixture.candidates, self.f.native.fixture.media, self.f.native.fixture.limits,
            [{'cut': 1, 'speed': .5}])
        self.receipt['retime_variant'] = {'workspace_root': str(self.f.workspace), 'curves': curves,
            'basis_receipt': copy.deepcopy(self.f.native.receipt),
            'basis_candidates': copy.deepcopy(self.f.native.fixture.candidates),
            'exported_sequence': {'original': 'unchanged'}, 'native_readback_path': '/old.drp',
            'native_readback_entry': 'old-entry', 'binding_method': 'native_timeline_duplicate_preserved_retime',
            'pipeline': self.f.executed['pipeline']}
        native = self.f.executed
        native['speed_structure'] = {'entry': 'new-entry', 'raw_timeline_items': native['raw_timeline_items'],
            'clips': [{**row, 'media_pool_item_id': candidate['media_pool_item_id'],
                'source_start_frame': candidate['source_start_frame'],
                'source_end_frame': curves[0]['source_end_frame'] if index == 0 else candidate['source_end_frame']}
                for index, (row, candidate) in enumerate(zip(native['structure']['clips'], native['review_candidates']))]}
        Path(native['receipt_path']).write_text(json.dumps(native))

    async def test_two_child_owned_publications_rebind_native_baseline_without_transferring_approval(self):
        before = copy.deepcopy(self.receipt)
        result = await self.f.publish()
        child = self.f.workspace / 'work' / result['effects_job_id']
        variant = json.loads((child / 'resolve-receipt.json').read_text())
        speed_record = json.loads((child / 'retime-job-operation.json').read_text())
        rebound = variant['retime_variant']
        self.assertEqual(speed_record['retime_variant'], rebound)
        self.assertTrue(speed_record['canonical_job_created'])
        self.assertEqual(speed_record['retime_job_id'], child.name)
        self.assertEqual(rebound['native_readback_path'], self.f.executed['imported_readback_path'])
        self.assertEqual(rebound['native_readback_entry'], 'new-entry')
        self.assertEqual(rebound['review_candidates'], variant['effects_variant']['candidates'])
        self.assertEqual([row['item_index'] for row in rebound['review_candidates']], [0, 2, 3])
        self.assertEqual(rebound['basis_receipt'], before['retime_variant']['basis_receipt'])
        self.assertEqual(rebound['curves'], before['retime_variant']['curves'])
        self.assertFalse(speed_record['visual_speed_verified'])
        self.assertEqual(self.receipt, before)
        plan = json.loads((child / 'assembly-plan.json').read_text())
        with patch.object(preview, 'plan_sha256', return_value='sha'):
            plan.update(format='openmontage-resolve-assembly-1', plan_sha256='sha')
            (child / 'assembly-plan.json').write_text(json.dumps(plan))
            variant.update(status='assembled_pending_audio_render')
            (child / 'resolve-receipt.json').write_text(json.dumps(variant))
            preview.load_job(self.f.workspace, str(child / 'assembly-plan.json'), 'sha')
            speed_record['retime_variant']['operation_receipt_path'] = '/old-parent/operation.json'
            (child / 'retime-job-operation.json').write_text(json.dumps(speed_record))
            with self.assertRaisesRegex(ValueError, 'speed task publication'):
                preview.load_job(self.f.workspace, str(child / 'assembly-plan.json'), 'sha')

    async def test_failed_joint_capture_retains_both_attempts_without_publishing_canonical_job(self):
        self.f.fail_capture = True
        with self.assertRaisesRegex(ValueError, 'capture failed'):
            await self.f.publish()
        attempted = json.loads(Path(self.f.executed['receipt_path']).with_name('effect-job-attempt.json').read_text())
        child = self.f.workspace / 'work' / attempted['effects_job_id']
        speed_record = json.loads((child / 'retime-job-operation.json').read_text())
        self.assertFalse(speed_record['canonical_job_created'])
        self.assertEqual(speed_record['status'], 'failed_requires_inspection')
        self.assertIn('capture failed', speed_record['error'])
        self.assertFalse((child / 'assembly-plan.json').exists())
        self.assertFalse((child / 'resolve-receipt.json').exists())
        self.assertEqual(self.f.native.phase, 'parent')
        with self.assertRaises(FileExistsError):
            await self.f.publish()

    async def test_late_parent_restore_failure_invalidates_both_publications_and_is_visible(self):
        from scripts import macos_app_bridge as bridge
        original = self.f.open_copy
        parent_opens = 0
        async def restore(call, receipt):
            nonlocal parent_opens
            if receipt['working_timeline']['id'] == 'parent':
                parent_opens += 1
                if parent_opens == 2:
                    raise ValueError('synthetic final restore failed')
            await original(call, receipt)
        self.f.open_copy = restore
        with self.assertRaisesRegex(ValueError, 'final restore failed'):
            await self.f.publish()
        attempted = json.loads(Path(self.f.executed['receipt_path']).with_name('effect-job-attempt.json').read_text())
        child = self.f.workspace / 'work' / attempted['effects_job_id']
        record = json.loads((child / 'retime-job-operation.json').read_text())
        self.assertEqual(record['status'], 'failed_requires_inspection')
        self.assertFalse(record['canonical_job_created'])
        plan_path = child / 'assembly-plan.json'
        plan = json.loads(plan_path.read_text())
        plan.update(format='openmontage-resolve-assembly-1', plan_sha256='sha', deferred_components=[], duration_seconds=3)
        plan_path.write_text(json.dumps(plan))
        with patch('scripts.openmontage_resolve.plan_sha256', return_value='sha'):
            result = bridge._list_openmontage_jobs({'workspace_root': str(self.f.workspace)}, self.f.workspace)
        row = next(row for row in result['jobs'] if row['job_id'] == child.name)
        self.assertEqual(row['status'], 'execution_failed_requires_inspection')
        self.assertIn('final restore failed', row['execution_failure_message'])


if __name__ == '__main__':
    unittest.main()
