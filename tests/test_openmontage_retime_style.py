"""Intentional native grade transitions, not live/pixel acceptance."""
from copy import deepcopy
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET

from PIL import Image
from scripts import openmontage_retime_style as native_style
from scripts import openmontage_style as style
from scripts.openmontage_effects import _parse_sequence
from tests import test_openmontage_style as preparation_fixtures
from tests import test_openmontage_style_execution as execution_fixtures
from tests import test_openmontage_retime_readback as speed_fixtures


def selection(name, value):
    encoded = name.encode('utf-16-be')
    return (struct.pack('>III', 1, 1, len(encoded)) + encoded + struct.pack('>I', 2)
        + b'\0' + struct.pack('>i', value)).hex()


def version(identity, name, body, correction='false'):
    return f'''<Element><ListMgt::LmVersion DbId="{identity}"><FieldsBlob/>
        <Name>{name}</Name><HasCorrection>{correction}</HasCorrection><VerType>0</VerType>
        <ImplVersion>1</ImplVersion><IncludedInRecording>true</IncludedInRecording>
        <FlatPassEnabled>false</FlatPassEnabled><RGBAOutputEnabled>false</RGBAOutputEnabled>
        <Body>{body}</Body><UseVersionClipProcParams>true</UseVersionClipProcParams>
        </ListMgt::LmVersion></Element>'''


def gallery(body):
    return f'''<Gallery::GyStill><pClipFullVer><ListMgt::LmVersion><VerType>0</VerType>
        <Body>{body}</Body></ListMgt::LmVersion></pClipFullVer><pTrackVer><ListMgt::LmVersion>
        <VerType>1</VerType><Body>track-grade-not-clip-grade</Body></ListMgt::LmVersion></pTrackVer></Gallery::GyStill>'''


def timed_selection(control=0):
    entries = [('LastChangedTime', 4, 123456), ('ActiveVersionType', 2, 0), ('ExistingControl', 2, control)]
    result = struct.pack('>II', 1, len(entries))
    for name, kind, value in entries:
        label = name.encode('utf-16-be')
        result += struct.pack('>I', len(label)) + label + struct.pack('>I', kind) + b'\0'
        result += struct.pack('>q' if kind == 4 else '>i', value)
    return result.hex()


class NativeReferenceGradeTransitionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name)
        clips = []
        for cut in range(1, 4):
            locals_ = version(f'old-{cut}-1', 'Balanced', f'old-body-{cut}-1') + version(f'old-{cut}-2', 'Look', f'old-body-{cut}-2')
            clips.append(f'''<Element><Sm2TiVideoClip DbId="clip-{cut}"><pLmVerTable>
                <ListMgt::LmVersionTable DbId="table-{cut}"><FieldsBlob>{selection('ActiveVersionNum', 1)}</FieldsBlob>
                <VerType>0</VerType><pRemoteTable>remote-{cut}</pRemoteTable><pActive>old-{cut}-1</pActive>
                <Locals>{locals_}</Locals><DbSavedTime>saved-before</DbSavedTime></ListMgt::LmVersionTable>
                </pLmVerTable><EffectFiltersBA>clip-fx-{cut}</EffectFiltersBA><Radiometry>clip-radiometry-{cut}</Radiometry>
                </Sm2TiVideoClip></Element>''')
        self.before = _parse_sequence(('''<Sm2SequenceContainer><VideoTrackVec><Element><Sm2TiTrack><Items>'''
            + ''.join(clips) + '''</Items></Sm2TiTrack></Element></VideoTrackVec>
            <AudioTrackVec><EffectFiltersBA>audio-must-stay</EffectFiltersBA></AudioTrackVec>
            <Radiometry>sequence-radiometry</Radiometry></Sm2SequenceContainer>''').encode())
        self.after = deepcopy(self.before)
        self.version_name = 'OpenMontage Reference new-copy'
        table, locals_, _ = native_style._table(self.after.findall(native_style.CLIP_PATH)[0])
        locals_.append(_parse_sequence(version('new-grade', self.version_name, 'exact-final-grade-body', 'true').encode()))
        table.find('pActive').text = 'new-grade'
        table.find('FieldsBlob').text = selection('ActiveVersionType', 0)
        table.find('DbSavedTime').text = 'saved-after'
        self.drx = self.workspace / 'readback.drx'
        self.drx.write_text(gallery('exact-final-grade-body'))
        self.applied = [{'cut_index': 1, 'timeline_item_id': 'clip-1', 'grade_version': self.version_name,
            'status': 'readback_verified', 'readback_drx': str(self.drx)}]

    def verify(self, before=None, after=None, applied=None, workspace=None):
        return native_style.verify_style_grade_transition(workspace or self.workspace,
            before if before is not None else self.before, after if after is not None else self.after,
            applied if applied is not None else self.applied)

    def test_one_planned_version_keeps_all_old_bodies_non_targets_audio_and_fx(self):
        original = ET.tostring(self.after)
        result = self.verify()
        self.assertEqual(result['cuts'], [1])
        self.assertTrue(result['older_grade_versions_preserved'])
        self.assertTrue(result['other_native_parameters_preserved'])
        self.assertFalse(result['visual_style_verified'])
        self.assertEqual(ET.tostring(self.after), original)

    def test_older_active_and_inactive_bodies_and_names_cannot_change(self):
        for index, key in ((0, 'Body'), (1, 'Body'), (0, 'Name'), (1, 'Name')):
            changed = deepcopy(self.after)
            _, _, versions = native_style._table(changed.findall(native_style.CLIP_PATH)[0])
            versions[index].find(key).text = 'unexpected-change'
            with self.subTest(index=index, key=key), self.assertRaises(ValueError):
                self.verify(after=changed)

    def test_non_target_grade_fx_and_sequence_audio_radiometry_cannot_change(self):
        for path in ('.//EffectFiltersBA', './AudioTrackVec/EffectFiltersBA', './Radiometry', './/Radiometry'):
            changed = deepcopy(self.after)
            changed.find(path).text = 'unexpected-change'
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.verify(after=changed)
        changed = deepcopy(self.after)
        _, _, versions = native_style._table(changed.findall(native_style.CLIP_PATH)[1])
        versions[0].find('Body').text = 'changed-non-target'
        with self.assertRaises(ValueError):
            self.verify(after=changed)

    def test_no_missing_duplicate_reordered_or_unplanned_grade_versions(self):
        for mutation in ('remove-old', 'reorder', 'extra-new', 'duplicate-id'):
            changed = deepcopy(self.after)
            _, locals_, versions = native_style._table(changed.findall(native_style.CLIP_PATH)[0])
            if mutation == 'remove-old':
                locals_.remove(locals_[0])
            elif mutation == 'reorder':
                first = locals_[0]
                locals_.remove(first)
                locals_.insert(1, first)
            elif mutation == 'extra-new':
                locals_.append(_parse_sequence(version('another', 'Other', 'other').encode()))
            else:
                versions[-1].set('DbId', versions[0].attrib['DbId'])
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.verify(after=changed)

    def test_changed_active_selection_unknown_header_and_new_metadata_reject(self):
        for mutation in ('active', 'header', 'new-type', 'new-flags', 'unknown-field'):
            changed = deepcopy(self.after)
            table, _, versions = native_style._table(changed.findall(native_style.CLIP_PATH)[0])
            if mutation == 'active':
                table.find('pActive').text = 'old-1-1'
            elif mutation == 'header':
                table.find('FieldsBlob').text += 'ff'
            elif mutation == 'new-type':
                versions[-1].find('VerType').text = '1'
            elif mutation == 'new-flags':
                versions[-1].find('FlatPassEnabled').text = 'true'
            else:
                ET.SubElement(table, 'UnknownNativeControl').text = 'new-value'
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.verify(after=changed)

    def test_native_body_must_match_final_actual_drx_and_old_scope_stays_strict(self):
        changed = deepcopy(self.after)
        _, _, versions = native_style._table(changed.findall(native_style.CLIP_PATH)[0])
        versions[-1].find('Body').text = 'wrong-native-body'
        with self.assertRaisesRegex(ValueError, 'Body differs'):
            self.verify(after=changed)
        self.drx.write_text(gallery('wrong-gallery-body'))
        with self.assertRaisesRegex(ValueError, 'Body differs'):
            self.verify()

    def test_missing_or_extra_drx_bodies_and_symlinks_reject(self):
        for text in ('<Gallery/>', '<Gallery><Body/><Body>extra</Body></Gallery>'):
            self.drx.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.verify()
        link = self.workspace / 'linked.drx'
        link.symlink_to(self.drx)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.verify(applied=[{**self.applied[0], 'readback_drx': str(link)}])

    def test_track_body_or_duplicate_clip_container_never_substitutes_for_clip_body(self):
        original = gallery('exact-final-grade-body')
        for text in (original.replace('<VerType>0</VerType>', '<VerType>1</VerType>', 1),
                     original.replace('exact-final-grade-body', 'wrong-clip').replace('track-grade-not-clip-grade', 'exact-final-grade-body'),
                     original.replace('</pClipFullVer>', '<ListMgt::LmVersion><Body>extra</Body></ListMgt::LmVersion></pClipFullVer>')):
            self.drx.write_text(text)
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.verify()

    def test_actual_style_selection_time_format_keeps_all_other_version_fields(self):
        old, _, _ = native_style._table(self.before.findall(native_style.CLIP_PATH)[0])
        new, _, _ = native_style._table(self.after.findall(native_style.CLIP_PATH)[0])
        old.find('FieldsBlob').text = timed_selection()
        new.find('FieldsBlob').text = timed_selection()
        root = Path(__file__).resolve().parents[1]
        self.assertTrue(self.verify(workspace=root)['older_grade_versions_preserved'])
        new.find('FieldsBlob').text = timed_selection(1)
        with self.assertRaisesRegex(ValueError, 'non-selection fields changed'):
            self.verify(workspace=root)

    def test_wrong_cut_identity_incomplete_or_duplicate_applies_reject(self):
        for rows in ([], self.applied * 2, [{**self.applied[0], 'cut_index': 2}],
                     [{**self.applied[0], 'timeline_item_id': 'wrong'}],
                     [{**self.applied[0], 'status': 'started'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.verify(applied=rows)

    def test_rebound_copy_keeps_original_curve_basis_and_does_not_use_music_scope(self):
        speed = {'curves': [{'cut': 1, 'timeline_item_id': 'old-item', 'points': [0, 10]}],
            'basis_receipt': {'original': True}, 'basis_candidates': [{'original': True}],
            'exported_sequence': {'old': True}, 'native_readback_path': 'original.drp',
            'review_candidates': [{'timeline_item_id': 'old-item'}], 'grade_readback': [{'id': 'old-item'}]}
        original = deepcopy(speed)
        rebound = native_style.rebound_style_retime(speed, [{'id': 'old-item'}], [{'id': 'new-item'}], 'parent', 'child.json')
        self.assertEqual(speed, original)
        for key in ('curves', 'basis_receipt', 'basis_candidates', 'exported_sequence', 'native_readback_path'):
            self.assertEqual(rebound[key], original[key])
        self.assertEqual(rebound['review_candidates'][0]['timeline_item_id'], 'new-item')
        self.assertEqual(rebound['grade_readback'][0]['id'], 'new-item')
        self.assertEqual(rebound['binding_method'], native_style.STYLE_BINDING)
        with self.assertRaises(ValueError):
            native_style.rebound_style_retime(speed, [{'id': 'old-item'}], [{'id': 'old-item'}], 'parent', 'child.json')


class SpeedReferencePreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = preparation_fixtures.OpenMontageStyleTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.speed = speed_fixtures.SpeedReadbackTests()
        self.speed.setUp()
        self.addCleanup(self.speed.doCleanups)
        f = self.fixture
        f.live[1][0]['frames'] = [{'record_frame': frame} for frame in (100, 112, 123)]
        f.receipt['retime_variant'] = {'curves': self.speed.curves}
        self.missing = False

    async def capture(self, call, receipt, current, candidates, output):
        result = []
        for index, (cut, frame) in enumerate(native_style.style_sample_times(candidates, self.speed.curves)):
            path = output / f'speed-{index}.png'
            Image.new('RGB', (128, 72), (80, 150, 210)).save(path)
            result.append({'path': str(path), 'cut_index': cut, 'record_frame': frame, 'retime_sample': True})
        return result[:-1] if self.missing else result

    async def prepare(self, policy=style.UNIFORM_FRAMING):
        f = self.fixture
        with (patch.object(style, 'checked_picture', return_value=f.checked),
              patch.object(style, 'reference_inputs', return_value=(f.mechanical, f.review)),
              patch.object(style, 'reference_color', return_value={'color_transfer': 'bt709'}),
              patch.object(style, 'inspect_live', new=AsyncMock(return_value=f.live)),
              patch.object(style, 'capture_job_frames', side_effect=self.capture)):
            return await style.prepare_style(f.call, f.advanced, f.workspace, f.job,
                f.plan, f.receipt, f.sha, framing_policy=policy)

    async def test_all_seven_curve_samples_retained_and_color_uses_bound_middle_not_second(self):
        result = await self.prepare()
        self.assertEqual(len(result['frames']), 7)
        self.assertEqual(result['pairs'][0]['record_frame'], 112)
        self.assertEqual(result['pairs'][0]['png'], result['frames'][3]['path'])
        self.assertFalse(result['grade_applied'])
        self.assertEqual(result['status'], 'style_prepared_pending_execution')

    async def test_missing_boundary_frame_rejects_preparation_without_mutation(self):
        self.missing = True
        with self.assertRaisesRegex(ValueError, 'every current speed-boundary'):
            await self.prepare()
        self.assertEqual(style.style_state(self.fixture.job, self.fixture.sha)['style_status'], 'failed_requires_inspection')

    async def test_speed_inset_layout_is_explicitly_pending_not_silently_downgraded(self):
        with self.assertRaisesRegex(ValueError, 'inset-layer binding remains pending'):
            await self.prepare(style.REFERENCE_FRAMING)
        self.assertEqual(self.fixture.matcher_calls, [])

    async def test_duplicate_reordered_or_extra_sampling_times_reject(self):
        f = self.fixture
        output = f.job / 'samples'
        output.mkdir()
        rows = await self.capture(None, None, f.current, f.live[1], output)
        for changed in (rows + rows[:1], list(reversed(rows)), [rows[0], *rows]):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'every current speed-boundary'):
                style.style_pairs(f.workspace, f.mechanical, f.review, changed,
                    candidates=f.live[1], curves=self.speed.curves)


class SpeedStyleComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def test_inherited_style_has_no_fresh_comparison_but_new_application_keeps_own_full_scope(self):
        f = execution_fixtures.OpenMontageStyleExecutionTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        result = await f.execute(await f.prepare())
        job = Path(result['styled_plan_path']).parent
        receipt = json.loads((job / 'resolve-receipt.json').read_text())
        receipt['retime_variant'] = {'curves': []}
        self.assertEqual(style.comparison_state(job, receipt, f.sha)['style_comparison_frames'], [])
        receipt['retime_variant']['reference_style_baseline'] = {'status': 'native_reference_grade_transition_verified'}
        frames = style.comparison_state(job, receipt, f.sha)['style_comparison_frames']
        self.assertEqual(len(frames), len(result['after_frames']))
        self.assertTrue(all(row['applied'] for row in frames))
        current = json.loads((job / 'preview-current.json').read_text())
        current['frames'][0]['record_frame'] += 1
        style.write_json(job / 'preview-current.json', current)
        with self.assertRaisesRegex(ValueError, 'same picture time'):
            style.comparison_state(job, receipt, f.sha)


class SpeedStyleExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = execution_fixtures.OpenMontageStyleExecutionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.speed = speed_fixtures.SpeedReadbackTests()
        self.speed.setUp()
        self.addCleanup(self.speed.doCleanups)
        f = self.fixture
        f.receipt['retime_variant'] = {'workspace_root': str(f.workspace), 'curves': self.speed.curves,
            'basis_receipt': {'original': True}, 'basis_candidates': deepcopy(f.live[1]),
            'review_candidates': deepcopy(f.live[1]), 'grade_readback': [f.graph['item']],
            'pipeline': {'original': True}, 'native_readback_path': '/immutable-original.drp'}
        self.binder_failure = self.late_grade_change = False
        self.parent_baseline_failure = False
        self.bindings = []
        self.original_export = f.export

    async def capture(self, call, receipt, current, candidates, output):
        rows = []
        for index, (cut, frame) in enumerate(native_style.style_sample_times(candidates, self.speed.curves)):
            path = output / f'frame-{index}.png'
            Image.new('RGB', (128, 72), (80, 150, 210)).save(path)
            rows.append({'path': str(path), 'cut_index': cut, 'record_frame': frame, 'retime_sample': True,
                **({'frame_kind': 'native_retime'} if frame not in (100, 112, 123) else {})})
        return rows

    async def bind(self, call, workspace, receipt, current, candidates, geometry, before, entry, output, applied):
        self.bindings.append(deepcopy(receipt))
        if self.binder_failure:
            raise ValueError('unexpected native parameter change')
        result = deepcopy(receipt['retime_variant'])
        result.update(native_readback_path=str(output), native_readback_entry='own-copy.xml',
            reference_style_baseline={'status': 'native_reference_grade_transition_verified'})
        self.assertTrue(all(row['readback_drx'] for row in applied))
        return result

    async def export(self, call, advanced, candidate, folder, fps):
        f = self.fixture
        if not folder.name.startswith('final-grade'):
            return await self.original_export(call, advanced, candidate, folder, fps)
        folder.mkdir()
        path = folder / 'FinalGrade.drx'
        path.write_text('<Gallery><Body>synthetic</Body></Gallery>')
        return path, deepcopy(f.base if self.late_grade_change else f.merged)

    async def execute(self):
        f = self.fixture
        async def verify(call, workspace, receipt, current, probes, media, output):
            if output.name == 'ParentSpeedReferenceStyle.drp' and self.parent_baseline_failure:
                raise ValueError('speed parent native parameters changed')
            output.write_bytes(b'synthetic copy, not native evidence')
            return {'entry': 'before-copy.xml'}
        async def read_probes(call):
            return [], deepcopy(f.live[2])
        original_call = f.execute_call
        async def call(tool, action, params=None):
            if action == 'phase18a_inventory_snapshot':
                return {'clips': []}
            return await original_call(tool, action, params)
        with (patch.object(style, 'checked_picture', return_value=f.checked),
              patch.object(style, 'capture_job_frames', side_effect=self.capture),
              patch('scripts.openmontage_retime_job.read_video_probes', side_effect=read_probes),
              patch('scripts.openmontage_retime_job.verify_variant_live', side_effect=verify),
              patch.object(native_style, 'bind_styled_retime', side_effect=self.bind),
              patch.object(f, 'execute_call', side_effect=call)):
            prepared = await f.prepare()
            with patch.object(f, 'export', side_effect=self.export):
                return await f.execute(prepared)

    async def test_own_native_baseline_current_ids_all_samples_and_publication_without_old_approval(self):
        f = self.fixture
        old = deepcopy(f.receipt)
        result = await self.execute()
        child = Path(result['styled_plan_path']).parent
        receipt = json.loads((child / 'resolve-receipt.json').read_text())
        variant = receipt['retime_variant']
        publication = json.loads((child / 'retime-job-operation.json').read_text())
        self.assertEqual(f.receipt, old)
        self.assertEqual(variant['binding_method'], native_style.STYLE_BINDING)
        self.assertEqual(variant['review_candidates'][0]['timeline_item_id'], 'styled-item')
        self.assertEqual(variant['curves'], old['retime_variant']['curves'])
        self.assertEqual(variant['native_readback_path'], str(child / 'SpeedReferenceStyleReadback.drp'))
        self.assertEqual(publication['retime_variant'], variant)
        self.assertTrue(publication['canonical_job_created'])
        self.assertEqual(publication['retime_job_id'], child.name)
        self.assertEqual(len(result['before_frames']), 7)
        self.assertEqual(len(result['after_frames']), 7)
        self.assertEqual(len(style.comparison_state(child, receipt, f.sha)['style_comparison_frames']), 7)
        for name in ('picture-check-current.json', 'music-current.json', 'final-current.json', 'final-review-current.json'):
            self.assertFalse((child / name).exists())

    async def test_unexpected_native_parameter_failure_retains_attempt_without_canonical_child(self):
        self.binder_failure = True
        with self.assertRaisesRegex(ValueError, 'unexpected native parameter change'):
            await self.execute()
        pointer = json.loads((self.fixture.job / 'style-execution-current.json').read_text())
        child = Path(pointer['styled_plan_path']).parent
        self.assertEqual(pointer['status'], 'failed_requires_inspection')
        self.assertFalse((child / 'resolve-receipt.json').exists())
        self.assertFalse((child / 'retime-job-operation.json').exists())
        self.assertEqual(sum(action == 'duplicate' for _, action, _ in self.fixture.execution_calls), 1)

    async def test_late_active_grade_change_blocks_new_baseline_and_canonical_publication(self):
        self.late_grade_change = True
        with self.assertRaisesRegex(ValueError, 'final reference-grade scope changed'):
            await self.execute()
        self.assertEqual(self.bindings, [])
        pointer = json.loads((self.fixture.job / 'style-execution-current.json').read_text())
        child = Path(pointer['styled_plan_path']).parent
        self.assertFalse((child / 'resolve-receipt.json').exists())

    async def test_music_revision_parent_gets_full_actual_baseline_before_style_copy_not_audio_exclusion(self):
        self.fixture.receipt['retime_variant']['binding_method'] = 'native_timeline_duplicate_preserved_retime'
        result = await self.execute()
        captured = self.bindings[0]['retime_variant']
        self.assertEqual(captured['binding_method'], native_style.STYLE_BINDING)
        self.assertEqual(captured['native_readback_path'], result['parent_retime_native_readback_path'])
        self.assertTrue(Path(captured['native_readback_path']).is_relative_to(Path(result['styled_plan_path']).parent))

    async def test_parent_native_change_fails_before_duplicate_and_retains_started_attempt(self):
        self.parent_baseline_failure = True
        with self.assertRaisesRegex(ValueError, 'parent native parameters changed'):
            await self.execute()
        self.assertFalse(any(action == 'duplicate' for _, action, _ in self.fixture.execution_calls))
        pointer = json.loads((self.fixture.job / 'style-execution-current.json').read_text())
        self.assertEqual(pointer['status'], 'failed_requires_inspection')
