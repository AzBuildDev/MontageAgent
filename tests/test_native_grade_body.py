"""Lossless grade recovery regression; no Resolve calls or pixel approval."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from scripts.openmontage_native_history import (compare_recovered_parameters, recovered_parameter_report,
    verify_recovery_parameter_readback, _parse_sequence, compare_imported_history_parameters)

ROOT = Path(__file__).resolve().parents[1]


class NativeGradeBodyTests(unittest.TestCase):
    def setUp(self):
        self.node = shutil.which("node")
        self.assertIsNotNone(self.node, "configured Node is required for native recovery acceptance")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.workspace = Path(self.directory.name)
        (self.workspace / ".claude").mkdir()
        (self.workspace / ".claude/montage-mcp.json").write_text(json.dumps({"mcpServers": {
            "davinci-resolve-advanced": {"command": self.node}}}))
        self.fixture = json.loads((ROOT / "tests/fixtures/native-recovery-default-grade.json").read_text())

    def sequence(self, body, identity="old", active=1):
        return _parse_sequence(f'''<Sequence><pLmVerTable><ListMgt::LmVersionTable DbId="{identity}-table">
            <pActive>{identity}-{active}</pActive><DbSavedTime>changed-save-time</DbSavedTime><Locals>
            <Element><ListMgt::LmVersion DbId="{identity}-1"><Name>Balanced</Name><Body>{body}</Body></ListMgt::LmVersion></Element>
            <Element><ListMgt::LmVersion DbId="{identity}-2"><Name>Look</Name><Body>{body}</Body></ListMgt::LmVersion></Element>
            </Locals></ListMgt::LmVersionTable></pLmVerTable><EffectFiltersBA>effect-exact</EffectFiltersBA></Sequence>'''.encode())

    def test_native_wire_cases(self):
        result = subprocess.run([self.node, "--test", str(ROOT / "tests/native_grade_body.test.mjs"),
            str(ROOT / "tests/native_grade_bound_identity.test.mjs"),
            str(ROOT / "tests/native_grade_dci.test.mjs")],
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_dci_wire_helper_tamper_changes_the_execution_code_pin(self):
        from unittest.mock import patch
        from scripts import resolve_internal_transport as transport
        fake = self.workspace / 'candidate'
        for relative in transport.CLIENT_CODE_FILES:
            path = fake / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('frozen fixture')
        with patch.object(transport, '__file__', str(fake / 'scripts/resolve_internal_transport.py')):
            before = transport.client_code_sha256()
            for relative in ('scripts/native_grade_dci.mjs', 'scripts/resolve_dci_xml.py', 'scripts/resolve_dci_file_verify.py'):
                helper = fake / relative
                self.assertTrue(helper.is_file(), 'DCI verifier must be in the execution closure')
                helper.write_text('changed DCI verifier')
                self.assertNotEqual(transport.client_code_sha256(), before)
                helper.write_text('frozen fixture')
                self.assertEqual(transport.client_code_sha256(), before)

    def test_actual_reference_gallery_body_has_separate_directional_codec_not_native_recovery_waiver(self):
        from scripts.openmontage_retime_style import native_gallery_body_matches
        fixture = json.loads((ROOT / 'tests/fixtures/native-gallery-reference-grade.json').read_text())
        self.assertTrue(native_gallery_body_matches(self.workspace, fixture['native'], fixture['gallery']))
        self.assertFalse(native_gallery_body_matches(self.workspace, fixture['gallery'], fixture['native']))
        self.assertFalse(compare_recovered_parameters(self.workspace,
            self.sequence(fixture['native']), self.sequence(fixture['gallery'])))

    def test_actual_bodies_rebind_without_mutating_original_and_keep_active_version(self):
        old = self.sequence(self.fixture["empty"])
        before = deepcopy(old)
        restored = self.sequence(self.fixture["expanded_active"], "new")
        self.assertTrue(compare_recovered_parameters(self.workspace, old, restored))
        self.assertEqual(old.find('.//Body').text, before.find('.//Body').text)
        changed = self.sequence(self.fixture["expanded_active"], "new", active=2)
        self.assertFalse(compare_recovered_parameters(self.workspace, old, changed))
        restored.find('.//EffectFiltersBA').text = 'effect-changed'
        self.assertFalse(compare_recovered_parameters(self.workspace, old, restored))

    def test_invalid_compressed_body_cannot_be_recovered(self):
        with self.assertRaisesRegex(ValueError, "完整解析失败"):
            compare_recovered_parameters(self.workspace, self.sequence(self.fixture["empty"]), self.sequence('81ffff', 'new'))

    def test_actual_imported_neutral_scaffold_keeps_version_selection_and_effects(self):
        imported = json.loads((ROOT / 'tests/fixtures/native-recovery-imported-neutral-grade.json').read_text())
        before = self.sequence(self.fixture['expanded_active'])
        after = self.sequence(imported['expanded_imported_active'], 'new')
        original = deepcopy(after)
        self.assertTrue(compare_recovered_parameters(self.workspace, before, after))
        self.assertEqual([row.text for row in after.iter('Body')], [row.text for row in original.iter('Body')])
        self.assertFalse(compare_recovered_parameters(self.workspace, before,
            self.sequence(imported['expanded_imported_active'], 'new', active=2)))
        after.find('.//EffectFiltersBA').text = 'changed-effect'
        self.assertFalse(compare_recovered_parameters(self.workspace, before, after))

    def test_exact_opaque_bytes_need_no_node_or_config(self):
        self.assertTrue(compare_recovered_parameters(Path('/not-a-workspace'), self.sequence('opaque'), self.sequence('opaque', 'new')))
        self.assertFalse(compare_recovered_parameters(Path('/not-a-workspace'), self.sequence('opaque'), self.sequence('changed', 'new')))

    def test_speed_music_copy_excludes_only_direct_audio_tracks_and_preserves_every_picture_parameter(self):
        from scripts.openmontage_retime_job import retime_picture_parameter_root
        old = _parse_sequence(b'<Sm2SequenceContainer><VideoTrackVec><EffectFiltersBA>video-fx</EffectFiltersBA>'
            b'<pLmVerTable>video-grade</pLmVerTable><Radiometry>video-radiometry</Radiometry></VideoTrackVec>'
            b'<AudioTrackVec><EffectFiltersBA>owned-audio-fx</EffectFiltersBA></AudioTrackVec>'
            b'<Radiometry>sequence-radiometry</Radiometry></Sm2SequenceContainer>')
        new = deepcopy(old)
        new.find('AudioTrackVec').clear()
        ordinary = {}
        music = {'binding_method': 'native_timeline_duplicate_preserved_retime'}
        preserved = deepcopy(old)
        self.assertFalse(compare_recovered_parameters(Path('/not-a-workspace'),
            retime_picture_parameter_root(old, ordinary), retime_picture_parameter_root(new, ordinary)))
        self.assertTrue(compare_recovered_parameters(Path('/not-a-workspace'),
            retime_picture_parameter_root(old, music), retime_picture_parameter_root(new, music)))
        self.assertEqual(old.find('./AudioTrackVec/EffectFiltersBA').text,
            preserved.find('./AudioTrackVec/EffectFiltersBA').text)
        for path in ('./VideoTrackVec/EffectFiltersBA', './VideoTrackVec/pLmVerTable',
                     './VideoTrackVec/Radiometry', './Radiometry'):
            changed = deepcopy(new)
            changed.find(path).text = 'changed'
            with self.subTest(path=path):
                self.assertFalse(compare_recovered_parameters(Path('/not-a-workspace'),
                    retime_picture_parameter_root(old, music), retime_picture_parameter_root(changed, music)))
        nested = deepcopy(new)
        from xml.etree import ElementTree as ET
        nested.find('VideoTrackVec').append(ET.fromstring('<AudioTrackVec><EffectFiltersBA>unexpected-nested</EffectFiltersBA></AudioTrackVec>'))
        self.assertFalse(compare_recovered_parameters(Path('/not-a-workspace'),
            retime_picture_parameter_root(old, music), retime_picture_parameter_root(nested, music)))

    def test_actual_styled_unknown_flag_is_not_ignored_even_if_other_bodies_match(self):
        fixture = json.loads((ROOT / 'tests/fixtures/native-recovery-styled-unknown-flag.json').read_text())
        old = self.sequence(fixture['before'])
        new = self.sequence(fixture['before'], 'new')
        list(new.iter('Body'))[1].text = fixture['after']
        original = deepcopy(old)
        restored = deepcopy(new)
        self.assertFalse(compare_recovered_parameters(self.workspace, old, new))
        report = recovered_parameter_report(self.workspace, old, new)
        self.assertFalse(report['matches'])
        self.assertFalse(report['unknown_fields_ignored'])
        self.assertFalse(report['picture_approval'])
        self.assertTrue(report['non_body_parameters_match'])
        self.assertEqual(report['changed_versions'], [{'version_number': 2, 'before_name': 'Look',
            'after_name': 'Look', 'kind': 'name_or_body_changed'}])
        self.assertEqual([v.text for v in old.iter('Body')], [v.text for v in original.iter('Body')])
        self.assertEqual([v.text for v in new.iter('Body')], [v.text for v in restored.iter('Body')])

    def test_verified_import_only_accepts_directional_gallery_metadata_not_changed_grade_or_selection(self):
        (self.workspace / 'vendor').symlink_to(ROOT / 'vendor', target_is_directory=True)
        fixture = json.loads((ROOT / 'tests/fixtures/native-recovery-styled-unknown-flag.json').read_text())
        old = self.sequence(fixture['before'])
        new = self.sequence(fixture['after'], 'new')
        original = deepcopy(old)
        self.assertTrue(compare_imported_history_parameters(self.workspace, old, new))
        self.assertFalse(compare_imported_history_parameters(self.workspace, new, old))
        self.assertFalse(compare_recovered_parameters(self.workspace, old, new))
        for change in ('active', 'effect', 'missing', 'name', 'body'):
            with self.subTest(change=change):
                changed = deepcopy(new)
                if change == 'active': changed.find('.//pActive').text = 'new-2'
                if change == 'effect': changed.find('.//EffectFiltersBA').text = 'changed'
                if change == 'missing': changed.find('.//Locals').remove(list(changed.find('.//Locals'))[1])
                if change == 'name': list(changed.iter('Name'))[1].text = 'Changed'
                if change == 'body': list(changed.iter('Body'))[1].text = self.fixture['empty']
                self.assertFalse(compare_imported_history_parameters(self.workspace, old, changed))
        self.assertEqual([node.text for node in old.iter('Body')], [node.text for node in original.iter('Body')])
        report = recovered_parameter_report(self.workspace, old, new, native_import=True)
        self.assertTrue(report['matches'])
        self.assertFalse(report['picture_approval'])
        self.assertFalse(report['unknown_fields_ignored'])

    def test_import_version_save_time_disappears_but_selector_remains_strict(self):
        from xml.etree import ElementTree as ET
        (self.workspace / 'vendor').symlink_to(ROOT / 'vendor', target_is_directory=True)
        # Actual retained Qt fields: typed LastChangedTime then local selection.
        before = ('00000001000000020000001e004c006100730074004300680061006e00670065006400540069006d006500'
                  '00000400000001a115cfb2bd0000002200410063007400690076006500560065007200730069006f006e0054007900700065000000020000000000')
        after = '00000001000000010000002200410063007400690076006500560065007200730069006f006e0054007900700065000000020000000000'
        old = self.sequence('opaque')
        new = self.sequence('opaque', 'new')
        ET.SubElement(next(old.iter('ListMgt::LmVersionTable')), 'FieldsBlob').text = before
        field = ET.SubElement(next(new.iter('ListMgt::LmVersionTable')), 'FieldsBlob')
        field.text = after
        self.assertTrue(compare_imported_history_parameters(self.workspace, old, new))
        self.assertFalse(compare_recovered_parameters(self.workspace, old, new))
        field.text = after[:-2] + '01'
        self.assertFalse(compare_imported_history_parameters(self.workspace, old, new))
        field.text = after + '0000'
        with self.assertRaisesRegex(ValueError, '完整解析失败'):
            compare_imported_history_parameters(self.workspace, old, new)

    def test_failure_report_keeps_active_version_effects_and_missing_version_changes(self):
        old = self.sequence('opaque')
        for change in ('active', 'effect', 'missing', 'name'):
            with self.subTest(change=change):
                new = self.sequence('opaque', 'new', active=2 if change == 'active' else 1)
                if change == 'effect': new.find('.//EffectFiltersBA').text = 'changed-effect'
                if change == 'missing':
                    new.find('.//Locals').remove(list(new.find('.//Locals'))[1])
                if change == 'name': list(new.iter('Name'))[1].text = 'Changed look'
                report = recovered_parameter_report(Path('/not-a-workspace'), old, new)
                self.assertFalse(report['matches'])
                self.assertFalse(report['non_body_parameters_match'])
                self.assertEqual(bool(report['changed_versions']), change in ('missing', 'name'))

    def test_success_report_is_not_pixel_approval_and_preserves_opaque_exact_fast_path(self):
        report = recovered_parameter_report(Path('/not-a-workspace'), self.sequence('opaque'), self.sequence('opaque', 'new'))
        self.assertTrue(report['matches'])
        self.assertEqual(report['changed_versions'], [])
        self.assertFalse(report['picture_approval'])
        report = recovered_parameter_report(self.workspace, self.sequence(self.fixture['empty']),
                                           self.sequence(self.fixture['expanded_active'], 'new'))
        self.assertTrue(report['matches'])
        self.assertTrue(report['non_body_parameters_match'])

    def test_strict_failure_keeps_named_report_but_never_publishes_or_repairs(self):
        fixture = json.loads((ROOT / 'tests/fixtures/native-recovery-styled-unknown-flag.json').read_text())
        job = self.workspace / 'work/openmontage-app-test'
        job.mkdir(parents=True)
        attempt = {'status': 'execution_started', 'imported_project': {'id': 'already-imported'}}
        before = self.sequence(fixture['before'])
        after = self.sequence(fixture['after'], 'new')
        with self.assertRaisesRegex(ValueError, '不一致项：Balanced、Look.*不再次导入'):
            verify_recovery_parameter_readback(self.workspace, job, attempt, before, after)
        report_path = job / 'native-parameter-comparison.json'
        report = json.loads(report_path.read_text())
        self.assertEqual(attempt['parameter_comparison_path'], str(report_path))
        self.assertEqual(attempt['imported_project']['id'], 'already-imported')
        self.assertFalse(report['matches'])
        self.assertFalse((job / 'resolve-receipt.json').exists())
        self.assertEqual(list(job.iterdir()), [report_path])
        self.assertEqual(list(before.iter('Body'))[0].text, fixture['before'])
        self.assertEqual(list(after.iter('Body'))[0].text, fixture['after'])

    def test_verified_parameters_do_not_create_failure_files_or_approve_picture(self):
        job = self.workspace / 'work/openmontage-app-test'
        job.mkdir(parents=True)
        attempt = {'status': 'execution_started'}
        verify_recovery_parameter_readback(self.workspace, job, attempt,
            self.sequence(self.fixture['empty']), self.sequence(self.fixture['expanded_active'], 'new'))
        self.assertEqual(list(job.iterdir()), [])
        self.assertEqual(attempt, {'status': 'execution_started'})
