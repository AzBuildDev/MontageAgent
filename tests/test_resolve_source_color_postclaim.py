import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import resolve_source_color_postclaim as recovery
from scripts.openmontage_source_color_preparation import READY, FORMAT as PREPARATION_FORMAT
from scripts.openmontage_source_color_execution import FORMAT as OPERATION_FORMAT


class PostclaimArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.parent = self.root / 'work' / ('openmontage-app-' + 'a' * 32)
        self.child = self.root / 'work' / ('openmontage-app-' + 'b' * 32)
        self.parent.mkdir(parents=True)
        self.child.mkdir()
        self.sha = 'c' * 64
        self.plan = {'shots': [{}, {}]}
        self.receipt = {'project': {'id': 'project'}, 'working_timeline': {'id': 'parent'},
                        'source_timeline': {'id': 'source'}}
        self.write(self.parent / 'assembly-plan.json', self.plan)
        self.write(self.parent / 'resolve-receipt.json', self.receipt)
        inspection = self.parent / 'inspection.json'
        inspection_sha = self.write(inspection, {'status': 'inspected'})
        self.prepared_path = self.parent / ('source-color-preparation-' + 'd' * 32 + '.json')
        self.prepared = {'format': PREPARATION_FORMAT, 'status': READY, 'job_id': self.parent.name, 'plan_sha256': self.sha,
                         'review_timeline': {'id': 'parent'},
                         'review_candidates': [{'timeline_item_id': 'parent-1'}, {'timeline_item_id': 'parent-2'}],
                         'review_geometry': [{'transform': {}}, {'transform': {}}],
                         'before_grades': [{'item': {}}, {'item': {}}],
                         'blockers': [], 'inspection_receipt_path': str(inspection),
                         'inspection_sha256': inspection_sha,
                         'cuts': [{'cut_index': n, 'recipe': {'profile': 'fixture'}} for n in (1, 2)]}
        prepared_sha = self.write(self.prepared_path, self.prepared)
        self.claim_path = self.parent / 'source-color-execution-claim.json'
        self.write(self.claim_path, {'child_job_id': self.child.name, 'prepared_sha256': prepared_sha})
        originals = []
        for n in (1, 2):
            folder = self.child / f'original-grade-{n}'
            folder.mkdir()
            grade = folder / 'OriginalGrade.drx'
            grade.write_bytes(b'fixture-original-grade')
            originals.append(str(grade))
        backup = self.child / 'BeforeTechnicalColor.drp'
        backup.write_bytes(b'fixture-backup')
        self.operation_path = self.child / 'source-color-operation.json'
        self.operation = {'format': OPERATION_FORMAT, 'receipt_path': str(self.operation_path), 'parent_job_id': self.parent.name,
                          'plan_sha256': self.sha, 'prepared_receipt_path': str(self.prepared_path),
                          'prepared_sha256': prepared_sha, 'status': 'failed_requires_inspection',
                          'mutation_attempted': True, 'grade_applied': True,
                          'final_film': False, 'visual_verified': False,
                          'working_timeline': {'id': 'child'}, 'original_grade_paths': originals,
                          'project_backup': str(backup), 'applied': [
                              {'cut_index': 1, 'recipe': {'profile': 'fixture'},
                               'timeline_item_id': 'child-item', 'status': 'started'}]}
        self.save_operation()
        self.loader = patch('scripts.openmontage_preview.load_job',
                            return_value=(self.parent, self.plan, self.receipt))
        self.loader.start()
        self.addCleanup(self.loader.stop)

    def write(self, path, value):
        data = json.dumps(value).encode()
        path.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def save_operation(self):
        sha = self.write(self.operation_path, self.operation)
        self.write(self.parent / 'source-color-execution-current.json',
                   {'receipt_path': str(self.operation_path), 'receipt_sha256': sha})

    def bind(self):
        return recovery.bind_artifacts(self.root, str(self.parent / 'assembly-plan.json'),
                                       self.sha, str(self.prepared_path))

    def test_local_binding_never_claims_native_recovery_or_changes_files(self):
        before = {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        result = self.bind()
        self.assertFalse(result['native_isolation_verified'])
        self.assertEqual(result['mode'], 'postclaim_artifacts_only')
        self.assertEqual(len(result['original_grade_paths']), 2)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_changed_operation_without_pointer_update_rejected(self):
        self.operation['error'] = 'altered'
        self.write(self.operation_path, self.operation)
        with self.assertRaisesRegex(ValueError, 'operation binding'):
            self.bind()

    def test_parent_or_source_identity_cannot_be_quarantined_as_child(self):
        for identity in ('parent', 'source'):
            self.operation['working_timeline']['id'] = identity
            self.save_operation()
            with self.assertRaisesRegex(ValueError, 'isolated'):
                self.bind()

    def test_missing_original_and_duplicate_original_rejected(self):
        originals = self.operation['original_grade_paths']
        self.operation['original_grade_paths'] = [originals[0], originals[0]]
        self.save_operation()
        with self.assertRaisesRegex(ValueError, 'distinct retained'):
            self.bind()
        self.operation['original_grade_paths'] = originals
        self.save_operation()
        Path(originals[1]).unlink()
        with self.assertRaises((ValueError, FileNotFoundError)):
            self.bind()

    def test_symlink_and_hardlink_originals_rejected(self):
        first, second = map(Path, self.operation['original_grade_paths'])
        first.unlink()
        first.symlink_to(second)
        with self.assertRaises(ValueError):
            self.bind()
        first.unlink()
        first.hardlink_to(second)
        with self.assertRaisesRegex(ValueError, 'singly-linked'):
            self.bind()

    def test_published_child_is_not_downgraded(self):
        self.write(self.child / 'assembly-plan.json', {})
        with self.assertRaisesRegex(ValueError, 'published child'):
            self.bind()

    def test_claim_cannot_point_to_different_child(self):
        self.write(self.claim_path, {'child_job_id': self.parent.name,
                                    'prepared_sha256': self.operation['prepared_sha256']})
        with self.assertRaisesRegex(ValueError, 'distinct'):
            self.bind()

    def test_missing_applied_item_and_mismatched_recipe_rejected(self):
        for field, value in [('timeline_item_id', ''), ('recipe', {'profile': 'other'}),
                             ('cut_index', 2), ('status', 'completed')]:
            with self.subTest(field=field):
                old = self.operation['applied'][0][field]
                self.operation['applied'][0][field] = value
                self.save_operation()
                with self.assertRaisesRegex(ValueError, 'applied-item'):
                    self.bind()
                self.operation['applied'][0][field] = old

    def test_changed_inspection_rejected(self):
        self.write(Path(self.prepared['inspection_receipt_path']), {'changed': True})
        with self.assertRaisesRegex(ValueError, 'inspection receipt changed'):
            self.bind()


    def test_loaded_parent_replacement_is_rejected(self):
        def load(*args):
            self.write(self.parent / 'resolve-receipt.json', {**self.receipt, 'changed': True})
            return self.parent, self.plan, self.receipt
        with patch('scripts.openmontage_preview.load_job', side_effect=load):
            with self.assertRaisesRegex(ValueError, 'loaded parent changed'):
                self.bind()

    def test_late_original_replacement_is_rejected(self):
        original = recovery._binary_sha
        def read(path, *args):
            result = original(path, *args)
            if path.name == 'BeforeTechnicalColor.drp':
                Path(self.operation['original_grade_paths'][0]).write_bytes(b'changed')
            return result
        with patch.object(recovery, '_binary_sha', side_effect=read):
            with self.assertRaisesRegex(ValueError, 'evidence changed'):
                self.bind()

    def test_boolean_applied_index_rejected(self):
        self.operation['applied'][0]['cut_index'] = True
        self.save_operation()
        with self.assertRaisesRegex(ValueError, 'applied-item'):
            self.bind()

    def test_incomplete_snapshot_rejected_after_consistent_resealing(self):
        del self.prepared['before_grades']
        checksum = self.write(self.prepared_path, self.prepared)
        self.write(self.claim_path, {'child_job_id': self.child.name, 'prepared_sha256': checksum})
        self.operation['prepared_sha256'] = checksum
        self.save_operation()
        with self.assertRaisesRegex(ValueError, 'native snapshots'):
            self.bind()

    def test_duplicate_json_key_rejected(self):
        self.claim_path.write_text('{"child_job_id":"a","child_job_id":"b"}')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.bind()


if __name__ == '__main__':
    unittest.main()
