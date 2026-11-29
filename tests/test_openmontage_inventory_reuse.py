"""Request-local reuse tests; mocked DB fixtures are not producer deliveries."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import material_inventory as material
from scripts import macos_app_bridge as bridge
from scripts import openmontage_resolve as resolve
from scripts.native_video_retrieval_v2 import RetrievalV2DeliveryError
from tests import test_openmontage_resolve as assembly_fixtures
from tests import test_openmontage_idea_choices as idea_fixtures
from tests import test_openmontage_reference as reference_fixtures


class RequestInventoryReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / 'index.sqlite'
        self.inventory = {'semantic_database_sha256': 'd' * 64, 'clips': []}

    def test_same_identity_reuses_one_build_without_serializing_or_copying(self):
        read = material.request_inventory_reader()
        with patch.object(material, 'build_material_inventory', return_value=self.inventory) as build:
            self.assertIs(read(self.database, expected_sha256='d' * 64), self.inventory)
            self.assertIs(read(self.database.parent / '.' / self.database.name, expected_sha256='d' * 64), self.inventory)
        build.assert_called_once_with(self.database, expected_sha256='d' * 64)

    def test_changed_path_or_hash_rejects_instead_of_reusing_stale_inventory(self):
        read = material.request_inventory_reader()
        with patch.object(material, 'build_material_inventory', return_value=self.inventory) as build:
            read(self.database, expected_sha256='d' * 64)
            for database, sha in ((self.database, 'e' * 64), (self.database.with_name('other.sqlite'), 'd' * 64)):
                with self.subTest(database=database, sha=sha), self.assertRaisesRegex(material.InventoryError, 'changed during preparation'):
                    read(database, expected_sha256=sha)
            self.assertIs(read(self.database, expected_sha256='d' * 64), self.inventory)
        self.assertEqual(build.call_count, 1)

    def test_each_request_reads_again_even_for_identical_identity(self):
        with patch.object(material, 'build_material_inventory', return_value=self.inventory) as build:
            for _ in range(2):
                material.request_inventory_reader()(self.database, expected_sha256='d' * 64)
        self.assertEqual(build.call_count, 2)

    def test_failed_first_read_does_not_publish_a_cached_inventory(self):
        read = material.request_inventory_reader()
        with patch.object(material, 'build_material_inventory', side_effect=[material.InventoryError('invalid DB'), self.inventory]) as build:
            with self.assertRaisesRegex(material.InventoryError, 'invalid DB'):
                read(self.database, expected_sha256='d' * 64)
            self.assertIs(read(self.database, expected_sha256='d' * 64), self.inventory)
        self.assertEqual(build.call_count, 2)


class AssemblyInventoryReuseTests(unittest.TestCase):
    def setUp(self):
        self.fixture = assembly_fixtures.OpenMontageResolveTests('test_plan_binds_current_segment_and_requires_approval')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.reader = material.request_inventory_reader()
        loading = patch.object(material, 'build_material_inventory', return_value=self.fixture.inventory)
        self.load = loading.start()
        self.addCleanup(loading.stop)
        self.reader(self.fixture.database, expected_sha256=self.fixture.database_sha)

    def build(self, *, manifest=None, edit=None):
        fixture = self.fixture
        manifest = fixture.manifest if manifest is None else manifest
        edit = fixture.edit if edit is None else edit
        return resolve.build_assembly_plan(manifest, edit,
            {**fixture.checkpoint, 'artifacts': {'asset_manifest': manifest}},
            {**fixture.edit_checkpoint, 'artifacts': {'edit_decisions': edit}},
            fixture.pointer, _inventory_reader=self.reader)

    def gates(self):
        fixture = self.fixture
        return (patch.object(resolve, 'validate_retrieval_v2_database_readonly', return_value=fixture.validation),
                patch.object(resolve, '_current_conflicts', return_value=fixture.manifest['assets'][0]['retrieval_evidence']['conflicts']))

    def test_cached_plan_equals_normal_plan_and_frozen_validator_still_runs(self):
        expected = self.fixture.build()
        before = copy.deepcopy(self.fixture.inventory)
        validation, conflicts = self.gates()
        with validation as validate, conflicts:
            actual = self.build()
        self.assertEqual(actual, expected)
        validate.assert_called_once_with(self.fixture.database,
            contract=self.fixture.database.parent / 'RETRIEVAL_V2_CONTRACT.json',
            expected_database_sha256=self.fixture.database_sha)
        self.assertEqual(self.load.call_count, 1)
        self.assertEqual(before, self.fixture.inventory)

    def test_validator_rejection_precedes_any_cached_read(self):
        with patch.object(resolve, 'validate_retrieval_v2_database_readonly', side_effect=RetrievalV2DeliveryError('coverage rejected')):
            with self.assertRaisesRegex(RetrievalV2DeliveryError, 'coverage rejected'):
                self.build()
        self.assertEqual(self.load.call_count, 1)

    def test_pointer_change_rejected_after_frozen_validation(self):
        self.fixture.pointer.write_text(json.dumps({'database_path': str(self.fixture.database), 'database_sha256': 'e' * 64}))
        with patch.object(resolve, 'validate_retrieval_v2_database_readonly', return_value={'production_ready': True, 'database_sha256': 'e' * 64}) as validate:
            with self.assertRaisesRegex(material.InventoryError, 'changed during preparation'):
                self.build()
        self.assertEqual(validate.call_count, 1)
        self.assertEqual(self.load.call_count, 1)

    def test_source_range_conflicts_and_source_bytes_still_checked_on_reuse(self):
        validation, conflicts = self.gates()
        with validation, conflicts:
            edit = copy.deepcopy(self.fixture.edit)
            edit['cuts'][0]['out_seconds'] = 10
            with self.assertRaisesRegex(resolve.OpenMontageResolveError, 'beyond its reviewed'):
                self.build(edit=edit)
            manifest = copy.deepcopy(self.fixture.manifest)
            manifest['assets'][0]['retrieval_evidence']['conflicts'] = []
            with self.assertRaisesRegex(resolve.OpenMontageResolveError, 'conflict detail differs'):
                self.build(manifest=manifest)
            self.fixture.source.write_bytes(b'changed source')
            with self.assertRaisesRegex(resolve.OpenMontageResolveError, 'changed after indexing'):
                self.build()
        self.assertEqual(self.load.call_count, 1)


class BridgeInventoryWiringTests(unittest.TestCase):
    def test_both_compact_routes_share_one_reader_but_each_request_gets_new_reader(self):
        cases = ((idea_fixtures.IdeaChoicesTests, 'test_bridge_reuses_assembly_gate_with_no_approval_or_resolve_mutation', 'idea_choices_json'),
                 (reference_fixtures.ReferenceProjectTests, 'test_bridge_compact_choices_use_same_plan_gate_without_fake_approvals', 'reference_choices_json'))
        for case_type, test_name, key in cases:
            fixture = case_type(test_name)
            fixture.setUp()
            self.addCleanup(fixture.doCleanups)
            workspace = getattr(fixture, 'workspace', None) or fixture.root
            pointer = workspace / 'semantic_databases/native-video-retrieval-v2-active.json'
            pointer.parent.mkdir()
            pointer.write_text(json.dumps({'database_sha256': 'd' * 64}))
            request, candidates = fixture.choices_fixture()
            params = {'workspace_root': str(workspace), key: json.dumps(request)}
            with (self.subTest(route=key),
                  patch('scripts.semantic_acceptance.load_semantic_policy', return_value={'accepted': True}),
                  patch('scripts.openmontage_project.reference_choice_candidates', return_value=candidates) as choices,
                  patch('scripts.openmontage_project.validate_documents'),
                  patch.object(resolve, 'build_assembly_plan', return_value={'format': 'openmontage-resolve-assembly-1', 'plan_sha256': 'test', 'shots': [], 'duration_seconds': 8, 'deferred_components': []}) as build):
                readers = []
                for _ in range(2):
                    result = bridge._prepare_openmontage_edit_command(params, workspace)
                    readers.append(choices.call_args.kwargs['_inventory_reader'])
                    self.assertIs(readers[-1], build.call_args.kwargs['_inventory_reader'])
                    self.assertFalse(result['editing_authorized'])
                self.assertIsNot(readers[0], readers[1])
                with self.assertRaises(bridge.BlueprintError):
                    bridge._prepare_openmontage_edit_command({**params, '_inventory_reader': {}}, workspace)
                self.assertEqual(build.call_count, 2)


if __name__ == '__main__':
    unittest.main()
