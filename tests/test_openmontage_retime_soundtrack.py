"""The one new soundtrack track must not hide existing native parameters."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree as ET

from scripts import openmontage_retime_job as speed
from scripts.openmontage_native_history import compare_recovered_parameters


class PreparedMusicParameterTests(unittest.TestCase):
    def setUp(self):
        self.old = ET.fromstring('''<Sm2SequenceContainer><VideoTrackVec>
            <pLmVerTable>all-old-versions</pLmVerTable><EffectFiltersBA>video-fx</EffectFiltersBA>
            <Radiometry>video-radiometry</Radiometry></VideoTrackVec><AudioTrackVec>
            <Element><Sm2TiTrack><EffectFiltersBA>old-audio-fx</EffectFiltersBA></Sm2TiTrack></Element>
            </AudioTrackVec><Radiometry>sequence-radiometry</Radiometry></Sm2SequenceContainer>''')
        self.new = copy.deepcopy(self.old)
        self.new.find('AudioTrackVec').append(ET.fromstring('''<Element><Sm2TiTrack>
            <Items><Element><Sm2TiAudioClip DbId="new-music"><EffectFiltersBA/></Sm2TiAudioClip></Element></Items>
            </Sm2TiTrack></Element>'''))
        self.applied = {'track_index': 2, 'before_audio': [{'index': 1, 'items': []}],
            'timeline_item': {'id': 'new-music'}}

    def matches(self, root):
        return compare_recovered_parameters(Path('/not-a-workspace'), self.old,
            speed.prepared_music_parameter_root(root, self.applied))

    def test_only_bound_new_track_is_removed_and_inputs_are_unchanged(self):
        original = ET.tostring(self.new)
        self.assertTrue(self.matches(self.new))
        self.assertEqual(ET.tostring(self.new), original)
        self.assertFalse(compare_recovered_parameters(Path('/not-a-workspace'), self.old, self.new))

    def test_old_audio_video_inactive_grades_and_sequence_parameters_still_reject(self):
        for path in ('./AudioTrackVec/Element/Sm2TiTrack/EffectFiltersBA',
                     './VideoTrackVec/pLmVerTable', './VideoTrackVec/EffectFiltersBA',
                     './VideoTrackVec/Radiometry', './Radiometry'):
            changed = copy.deepcopy(self.new)
            changed.find(path).text = 'unexpected-change'
            with self.subTest(path=path):
                self.assertFalse(self.matches(changed))

    def test_wrong_identity_extra_track_or_nonappend_index_reject(self):
        changed = copy.deepcopy(self.new)
        changed.find('.//Sm2TiAudioClip').set('DbId', 'unowned')
        with self.assertRaisesRegex(ValueError, 'identity'):
            self.matches(changed)
        changed = copy.deepcopy(self.new)
        changed.find('AudioTrackVec').append(ET.Element('Element'))
        with self.assertRaisesRegex(ValueError, 'count'):
            self.matches(changed)
        with self.assertRaisesRegex(ValueError, 'append'):
            speed.prepared_music_parameter_root(self.new, {**self.applied, 'track_index': 1})

    def test_effects_or_unknown_grade_parameters_on_new_audio_cannot_be_hidden(self):
        for node in ('<EffectFiltersBA>nonempty-fx</EffectFiltersBA>', '<Radiometry/>',
                     '<pLmVerTable/>', '<EffectFiltersBA unknown="1"/>', '<EffectFiltersBA><Unknown/></EffectFiltersBA>'):
            changed = copy.deepcopy(self.new)
            changed.find('.//Sm2TiAudioClip').append(ET.fromstring(node))
            with self.subTest(node=node), self.assertRaisesRegex(ValueError, 'unverified native audio effects'):
                self.matches(changed)


class PreparedMusicLiveGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_soundtrack_binding_is_checked_before_narrow_native_comparison(self):
        from scripts import openmontage_audio as audio
        from scripts import openmontage_preview as preview
        from scripts import openmontage_native_history as history
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            job = root / 'work/openmontage-app-child'
            job.mkdir(parents=True)
            native = job / 'Native.drp'
            native.touch()
            applied_path = job / 'applied.json'
            applied_path.write_text(json.dumps({'fixture': True}))
            operation = root / 'work/openmontage-app-parent/retime-x/retime-job-attempt.json'
            operation.parent.mkdir(parents=True)
            operation.write_text(json.dumps({'retime_job_id': job.name}))
            variant = {'native_readback_path': str(native), 'native_readback_entry': 'entry',
                'operation_receipt_path': str(operation), 'basis_receipt': {}, 'basis_candidates': [],
                'exported_sequence': {}, 'curves': []}
            receipt = {'retime_variant': variant, 'project': {'name': 'synthetic'}, 'openmontage_plan_sha256': 'plan'}
            current = {'id': 'working'}
            async def call(*_args):
                return {'success': True}
            with patch.object(speed, '_archive', return_value={'entry': b'root'}), \
                 patch.object(speed, '_parse_sequence', return_value=ET.Element('Sequence')), \
                 patch.object(speed, 'verify_retimed_sequence', return_value={'entry': 'entry'}), \
                 patch.object(history, 'compare_recovered_parameters', side_effect=[False, True]) as compare, \
                 patch.object(audio, 'applied_music_state', return_value={
                    'music_apply_status': 'soundtrack_applied_pending_listening_render',
                    'music_apply_receipt_path': str(applied_path)}) as state, \
                 patch.object(preview, 'final_audio_binding', new=AsyncMock()) as binding, \
                 patch.object(speed, 'prepared_music_parameter_root', return_value=ET.Element('Sequence')) as narrow:
                result = await speed.verify_variant_live(call, root, receipt, current, [], [], root / 'readback.drp')
                self.assertEqual(result, {'entry': 'entry'})
                state.assert_called_once_with(job, 'plan')
                binding.assert_awaited_once_with(call, job, receipt, 'plan', 'prepared_music', current)
                self.assertEqual(compare.call_count, 2)
                narrow.assert_called_once()
                compare.reset_mock(side_effect=True)
                compare.side_effect = [False]
                binding.side_effect = ValueError('soundtrack relinked')
                narrow.reset_mock()
                with self.assertRaisesRegex(ValueError, 'relinked'):
                    await speed.verify_variant_live(call, root, receipt, current, [], [], root / 'new.drp')
                narrow.assert_not_called()


if __name__ == '__main__':
    unittest.main()
