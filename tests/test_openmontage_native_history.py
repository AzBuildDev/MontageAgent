"""Synthetic native archives exercise checkpoint bindings, not live acceptance."""
from copy import deepcopy
from fractions import Fraction
import json
import struct
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from scripts import openmontage_native_history as native


class NativeHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job = Path(temp.name).resolve() / "work/openmontage-app-synthetic"
        self.output = self.job / "final-synthetic"
        self.output.mkdir(parents=True)
        self.items = [{"id": f"clip-{i}", "start": 100 + i * 24, "end": 124 + i * 24,
                       "duration": 24} for i in range(2)]
        self.receipt = {"project": {"name": "Synthetic", "id": "project-id"},
            "openmontage_plan_sha256": "plan", "timeline_items": self.items,
            "shots": [{"source_path": f"/synthetic/{i}.mov"} for i in range(2)],
            "picture_check_receipt": "/synthetic/old-approved.json", "picture_preview": {"old": True}}
        self.state = {"project": self.receipt["project"], "current": {"start_frame": 100, "end_frame": 148},
            "candidates": [{"timeline_item_id": item["id"], "media_pool_item_id": f"media-{i}",
                "source_start_frame": 48, "record_start_frame": item["start"], "record_end_frame": item["end"]}
                for i, item in enumerate(self.items)],
            "geometry": [{"transform": {"RotationAngle": 0}, "crop": {}}] * 2,
            "video_probes": [{"item": item, "media": {"id": f"media-{i}"}} for i, item in enumerate(self.items)],
            "grades": [{"item": {"id": item["id"], "grade": "actual-node-params"}} for item in self.items],
            "project_settings": {"colorScienceMode": "davinciYRGB"}, "timeline_settings": {"timelineFrameRate": "24"},
            "audio": [{"index": 1, "items": [{"id": "audio", "start": 100, "end": 148}]}],
            "audio_sources": [{"source_path": "/synthetic/music.wav", "source_start": 0, "source_end": 48}],
            "original": {"unchanged": True}}
        self.basis = {key: deepcopy(self.state[key]) for key in ("current", "candidates", "geometry", "audio", "original")}
        clips = ''.join(f'<Element><Sm2TiVideoClip DbId="clip-{i}"><Start>{100+i*24}</Start>'
            f'<Duration>24</Duration><In>48</In><MediaFilePath>/synthetic/{i}.mov</MediaFilePath>'
            '</Sm2TiVideoClip></Element>' for i in range(2))
        self.xml = '<Sm2SequenceContainer DbId="native-sequence"><VideoTrackVec><Element><Sm2TiTrack><Items>' + clips + \
            '</Items></Sm2TiTrack></Element></VideoTrackVec><AudioTrackVec>synthetic-music</AudioTrackVec></Sm2SequenceContainer>'
        self.calls = []
        self.export_ok = True
        self.extra_sequence = False
        self.change_readback_grade = False

    def archive(self, path):
        with ZipFile(path, "w") as archive:
            xml = self.xml
            if path.name == "NativeReadback.drp" and self.change_readback_grade:
                xml = xml.replace('</Sm2TiVideoClip>', '<EffectFiltersBA>changed-values</EffectFiltersBA></Sm2TiVideoClip>')
            archive.writestr("SeqContainer/working.xml", xml)
            archive.writestr("Gallery.xml", "synthetic-retained-grade")
            if self.extra_sequence:
                archive.writestr("SeqContainer/ambiguous.xml", self.xml)

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "export_project":
            self.archive(Path(params["path"]))
            return {"success": self.export_ok}
        raise AssertionError("unexpected mutation: " + action)

    async def capture(self, states=None):
        with patch.object(native, "read_native_state", new=AsyncMock(side_effect=states or [self.state, self.state])):
            return await native.capture_native_checkpoint(self.call, self.job, self.receipt, "plan", self.basis, self.output)

    async def test_preserves_native_state_without_approval_or_replacing_assembly_backup(self):
        original = deepcopy(self.receipt)
        result = await self.capture()
        self.assertEqual(result["status"], "native_export_verified_pending_recovery")
        self.assertEqual(result["native_state"], self.state)
        self.assertEqual(result["sequence"]["source_clip_count"], 2)
        self.assertFalse(result["approvals_transferred"])
        self.assertFalse(result["final_film"])
        self.assertNotIn("picture_check_receipt", result["resolve_receipt"])
        self.assertNotIn("picture_preview", result["resolve_receipt"])
        self.assertEqual(self.receipt, original)
        self.assertEqual([action for _, action, _ in self.calls], ["export_project", "export_project"])
        self.assertTrue(result["native_grade_effect_parameters_unchanged"])
        self.assertTrue(self.calls[0][2]["with_stills_and_luts"])
        self.assertEqual(json.loads(Path(result["receipt_path"]).read_text()), result)

    async def test_old_preparation_backup_cannot_substitute_for_final_native_sequence(self):
        self.xml = self.xml.replace("clip-0", "older-clip")
        with self.assertRaisesRegex(ValueError, "uniquely"):
            await self.capture()
        self.assertEqual(json.loads((self.output / "native-checkpoint.json").read_text())["status"], "failed_requires_inspection")

    async def test_export_false_even_with_file_keeps_failure(self):
        self.export_ok = False
        with self.assertRaisesRegex(ValueError, "not confirmed"):
            await self.capture()
        self.assertTrue((self.output / "NativeProject.drp").exists())
        with self.assertRaisesRegex(ValueError, "already attempted"):
            await self.capture()
        self.assertEqual(len(self.calls), 1)

    async def test_native_change_after_export_is_not_published_as_recoverable(self):
        for key in ("geometry", "grades", "project_settings", "timeline_settings", "audio_sources", "original"):
            with self.subTest(key=key):
                self.output = self.job / ("final-" + key)
                self.output.mkdir()
                changed = {**deepcopy(self.state), key: {"changed": True}}
                with self.assertRaisesRegex(ValueError, "changed during checkpoint"):
                    await self.capture([self.state, changed])
                self.assertEqual(json.loads((self.output / "native-checkpoint.json").read_text())["status"], "failed_requires_inspection")

    async def test_changed_render_basis_stops_before_export(self):
        self.basis["audio"] = []
        with self.assertRaisesRegex(ValueError, "render basis"):
            await self.capture()
        self.assertEqual(self.calls, [])

    async def test_ambiguous_sequence_and_changed_trim_rejected(self):
        self.extra_sequence = True
        with self.assertRaisesRegex(ValueError, "uniquely"):
            await self.capture()
        self.output = self.job / "final-changed-trim"
        self.output.mkdir()
        self.extra_sequence = False
        self.xml = self.xml.replace('<In>48</In>', '<In>49</In>')
        with self.assertRaisesRegex(ValueError, "trim changed"):
            await self.capture()

    def local_clock_fixture(self):
        from scripts.openmontage_source_clock import SOURCE_CLOCK_POLICY
        self.receipt["source_clock_validation"] = {"policy": deepcopy(SOURCE_CLOCK_POLICY)}
        self.state["timeline_settings"]["timelineFrameRate"] = "59.94"
        native_ins = ["120|000000000000103d", "479|0050d6aac4a7e03f"]
        for i, (candidate, rate, start) in enumerate(zip(self.state["candidates"],
                [Fraction(30000, 1001), Fraction(60)], [60, 480])):
            candidate["source_start_frame"] = start
            end = Fraction(start) + Fraction(24) * rate / Fraction(60000, 1001)
            candidate["source_end_frame"] = int(end)
            candidate["source_clock"] = {"format": SOURCE_CLOCK_POLICY["format"],
                "source_rate": str(rate), "timeline_rate": "60000/1001",
                "source_start": str(start), "source_end": str(end),
                "native_getter_projection": {"timeline_item_id": candidate["timeline_item_id"],
                    "source_start": start, "source_end": int(end)}}
            self.xml = self.xml.replace("<In>48</In>", "<In>" + native_ins[i] + "</In>", 1)
        self.basis["candidates"] = deepcopy(self.state["candidates"])

    async def test_local_mixed_rates_preserve_fractional_drp_origins(self):
        self.local_clock_fixture()
        result = await self.capture()
        self.assertEqual(result["sequence"]["source_clip_count"], 2)
        self.assertTrue(result["native_grade_effect_parameters_unchanged"])
        self.assertFalse(result["approvals_transferred"])

    async def test_local_clock_policy_identity_rate_and_range_remain_strict(self):
        self.local_clock_fixture()
        original = deepcopy(self.state)
        changes = [("format", "unknown"), ("source_rate", "30"),
            ("timeline_rate", "60"), ("source_end", "999"), ("source_start", "61")]
        for key, value in changes:
            with self.subTest(key=key):
                self.state = deepcopy(original)
                self.state["candidates"][0]["source_clock"][key] = value
                self.output = self.job / ("final-clock-" + key)
                self.output.mkdir()
                self.basis["candidates"] = deepcopy(self.state["candidates"])
                with self.assertRaises(ValueError):
                    await self.capture()
        self.state = deepcopy(original)
        self.state["candidates"][0]["source_clock"]["native_getter_projection"]["timeline_item_id"] = "other"
        self.output = self.job / "final-clock-identity"
        self.output.mkdir()
        self.basis["candidates"] = deepcopy(self.state["candidates"])
        with self.assertRaisesRegex(ValueError, "binding"):
            await self.capture()

    def test_fractional_origin_decoder_rejects_frame_changes_and_invalid_doubles(self):
        from scripts.openmontage_effects import _native_fractional_in_matches as matches
        self.assertTrue(matches("", Fraction(0)))
        self.assertFalse(matches(None, Fraction(0)))
        self.assertTrue(matches("59|40b5e3ffffffef3f", Fraction(60)))
        self.assertTrue(matches("479|0050d6aac4a7e03f", Fraction(480000, 1001)))
        for value in ("", "60", "481", "479|garbage", "-1", "00", "479|0000"):
            self.assertFalse(matches(value, Fraction(480000, 1001)), value)
        for value in (float("nan"), float("inf"), -0.1, 1.0):
            encoded = "479|" + struct.pack("<d", value).hex()
            self.assertFalse(matches(encoded, Fraction(480000, 1001)))
        shifted = "479|" + struct.pack("<d", float(Fraction(480000, 1001)) - 479 + 1e-7).hex()
        self.assertFalse(matches(shifted, Fraction(480000, 1001)))

    async def test_effects_checkpoint_retains_and_verifies_transition(self):
        transition = {"id": "transition", "start": 118, "end": 130, "duration": 12}
        self.state["video_probes"].insert(1, {"item": transition, "media": {"id": None}})
        self.receipt["effects_variant"] = {"raw_timeline_items": [self.items[0], transition, self.items[1]],
            "effects": [{"after_cut": 1, "start_frame": 118, "duration_frames": 12}]}
        xml = '<Element><Sm2TiTransition DbId="transition"><Start>118</Start><Duration>12</Duration>' + \
            '<PrettyType>Cross Dissolve</PrettyType><AlignmentType>2</AlignmentType></Sm2TiTransition></Element>'
        self.xml = self.xml.replace('<Element><Sm2TiVideoClip DbId="clip-1">', xml + '<Element><Sm2TiVideoClip DbId="clip-1">')
        result = await self.capture()
        self.assertEqual(result["sequence"]["transition_count"], 1)
        self.assertEqual(result["resolve_receipt"]["effects_variant"], self.receipt["effects_variant"])

    async def test_path_and_plan_mismatch_never_export(self):
        for output, sha in ((self.job.parent / "final-outside", "plan"), (self.output, "different")):
            with self.assertRaisesRegex(ValueError, "belong"):
                await native.capture_native_checkpoint(self.call, self.job, self.receipt, sha, self.basis, output)
        self.assertEqual(self.calls, [])

    async def test_opaque_grade_change_cannot_hide_behind_unchanged_public_node_labels(self):
        self.change_readback_grade = True
        with self.assertRaisesRegex(ValueError, "grade or effect parameters changed"):
            await self.capture()
        saved = json.loads((self.output / "native-checkpoint.json").read_text())
        self.assertEqual(saved["status"], "failed_requires_inspection")
        self.assertNotIn("native_grade_effect_parameters_unchanged", saved)

    def test_grade_version_records_are_compared_but_export_cache_identity_is_not(self):
        from scripts.openmontage_effects import _parse_sequence
        before = _parse_sequence(b'<Sm2SequenceContainer><pLmVerTable>opaque-grade</pLmVerTable><Thumbnail DbId="first"/></Sm2SequenceContainer>')
        cache = _parse_sequence(b'<Sm2SequenceContainer><pLmVerTable>opaque-grade</pLmVerTable><Thumbnail DbId="second"/></Sm2SequenceContainer>')
        changed = _parse_sequence(b'<Sm2SequenceContainer><pLmVerTable>changed-grade</pLmVerTable><Thumbnail DbId="second"/></Sm2SequenceContainer>')
        self.assertEqual(native.native_parameter_content(before), native.native_parameter_content(cache))
        self.assertNotEqual(native.native_parameter_content(before), native.native_parameter_content(changed))

    def test_retime_checkpoint_uses_actual_curve_and_sdk_ranges_not_normal_duration(self):
        from scripts import openmontage_retime_native as retime
        path = self.output / 'NativeProject.drp'
        self.archive(path)
        variant = {'workspace_root': str(self.job.parent.parent), 'basis_receipt': {'original': True},
            'basis_candidates': ['original candidates'], 'exported_sequence': {'entry': 'old export'},
            'curves': ['current curve']}
        self.receipt['retime_variant'] = variant
        self.state['retime_media'] = ['actual source FPS and frames']
        self.state['video_probes'][0].update(source_start=48, source_end=60)
        result = {'entry': 'SeqContainer/working.xml', 'status': 'native_speed_structure_verified',
            'native_source_range_verified': True, 'visual_speed_verified': False}
        with (patch.object(native, 'verify_imported_sequence', side_effect=AssertionError('normal-speed binder used')),
              patch.object(retime, 'verify_retimed_sequence', return_value=result) as verify):
            bound = native.bind_native_sequence(path, self.receipt, self.state)
        verify.assert_called_once_with(Path(variant['workspace_root']), path, self.state['current'],
            self.state['video_probes'], variant['basis_receipt'], variant['basis_candidates'],
            variant['exported_sequence'], variant['curves'], self.state['retime_media'])
        self.assertEqual(bound['timeline_uuid'], 'native-sequence')
        self.assertFalse(bound['visual_speed_verified'])

    def test_retime_checkpoint_rejects_curve_changes_before_snapshot_can_be_accepted(self):
        from scripts import openmontage_retime_native as retime
        self.receipt['retime_variant'] = {'workspace_root': str(self.job.parent.parent), 'basis_receipt': {},
            'basis_candidates': [], 'exported_sequence': {}, 'curves': []}
        self.state['retime_media'] = []
        with patch.object(retime, 'verify_retimed_sequence', side_effect=ValueError('native curve changed')):
            with self.assertRaisesRegex(ValueError, 'native curve changed'):
                native.bind_native_sequence(self.output / 'NativeProject.drp', self.receipt, self.state)

    def test_archived_speed_codec_can_use_new_workspace_without_rewriting_old_bindings(self):
        from scripts import openmontage_retime_native as retime
        path = self.output / 'NativeProject.drp'
        self.archive(path)
        variant = {'workspace_root': '/missing/old-workspace', 'basis_receipt': {'old': True},
            'basis_candidates': ['old candidates'], 'exported_sequence': {'entry': 'old'}, 'curves': ['old curve']}
        self.receipt['retime_variant'] = variant
        self.state['retime_media'] = ['old SDK media']
        before = deepcopy((self.receipt, self.state))
        new_workspace = self.job.parent.parent / 'new-workspace'
        structure = {'entry': 'SeqContainer/working.xml', 'status': 'native_speed_structure_verified'}
        with patch.object(retime, 'verify_retimed_sequence', return_value=structure) as verify:
            native.bind_native_sequence(path, self.receipt, self.state, codec_workspace=new_workspace)
        verify.assert_called_once_with(new_workspace, path, self.state['current'], self.state['video_probes'],
            variant['basis_receipt'], variant['basis_candidates'], variant['exported_sequence'],
            variant['curves'], self.state['retime_media'])
        self.assertEqual((self.receipt, self.state), before)

    def legacy_speed_snapshot(self):
        saved = {'status': 'native_speed_structure_verified', 'entry': 'sequence.xml',
            'native_source_range_verified': True, 'source_origin_pixel_verified': False,
            'speed_map_count': 1, 'timeline_fps': 24, 'timeline_id': 'working',
            'timeline_uuid': 'sequence', 'visual_speed_verified': False,
            'clips': [{'cut': 1, 'frames': [{'record_frame': 100}], 'item': {'id': 'actual'},
                'media_pool_item_id': 'media', 'native_in_frame': 48, 'retimed': True,
                'source_end_frame': 60, 'source_start_frame': 48}]}
        rebuilt = deepcopy(saved)
        rebuilt['curves'] = [{'cut': 1, 'validated': 'actual native map'}]
        rebuilt['clips'][0].update(item_index=0, source_frames=240, source_fps=24)
        return saved, rebuilt

    def test_only_complete_observed_legacy_speed_projection_is_accepted(self):
        saved, rebuilt = self.legacy_speed_snapshot()
        before = deepcopy((saved, rebuilt))
        self.assertTrue(native.checkpoint_sequence_matches(saved, rebuilt))
        self.assertTrue(native.checkpoint_sequence_matches(rebuilt, rebuilt))
        self.assertEqual((saved, rebuilt), before)
        for key, value in (('source_start_frame', 49), ('source_end_frame', 61),
                           ('native_in_frame', 49), ('media_pool_item_id', 'wrong'),
                           ('frames', [{'record_frame': 101}]), ('item', {'id': 'wrong'})):
            changed = deepcopy(rebuilt)
            changed['clips'][0][key] = value
            with self.subTest(key=key):
                self.assertFalse(native.checkpoint_sequence_matches(saved, changed))
        changed = {**rebuilt, 'native_source_range_verified': False}
        self.assertFalse(native.checkpoint_sequence_matches(saved, changed))

    def test_partial_current_or_unknown_speed_snapshot_fields_are_not_ignored(self):
        saved, rebuilt = self.legacy_speed_snapshot()
        for name in ('item_index', 'source_frames', 'source_fps'):
            partial = deepcopy(rebuilt)
            del partial['clips'][0][name]
            with self.subTest(name=name):
                self.assertFalse(native.checkpoint_sequence_matches(partial, rebuilt))
                self.assertFalse(native.checkpoint_sequence_matches(saved, partial))
        self.assertFalse(native.checkpoint_sequence_matches({**saved, 'unknown': 1}, rebuilt))
        self.assertFalse(native.checkpoint_sequence_matches(saved, {**rebuilt, 'unknown': 1}))
        mixed = deepcopy(saved)
        mixed['clips'][0]['source_frames'] = 240
        self.assertFalse(native.checkpoint_sequence_matches(mixed, rebuilt))
