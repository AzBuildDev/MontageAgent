import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.macos_app_bridge import BlueprintError, _list_openmontage_jobs
from scripts.openmontage_resolve import plan_sha256
from scripts.openmontage_rhythm import rhythm_state


class HistorySelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.oldest = self.make_plan(1, 10, 100)
        self.sibling = self.make_plan(2, 10, 200)
        self.newest = self.make_plan(3, 20, 300)

    def make_plan(self, identity, duration, timestamp):
        job = self.workspace / 'work' / f'openmontage-app-{identity:032x}'
        job.mkdir(parents=True)
        plan = {'format': 'openmontage-resolve-assembly-1', 'duration_seconds': duration,
                'shots': [{}], 'deferred_components': []}
        plan['plan_sha256'] = plan_sha256(plan)
        path = job / 'assembly-plan.json'
        path.write_text(json.dumps(plan))
        os.utime(path, (timestamp, timestamp))
        return job

    def list_jobs(self, **params):
        return _list_openmontage_jobs({'workspace_root': str(self.workspace), **params}, self.workspace)['jobs']

    def test_selected_family_keeps_full_results_and_other_plans_have_no_readback_claim(self):
        baseline = self.list_jobs()
        with patch('scripts.openmontage_rhythm.rhythm_state', wraps=rhythm_state) as read_rhythm:
            scoped = self.list_jobs(selected_job_id=self.oldest.name)
        self.assertEqual(read_rhythm.call_count, 2)
        self.assertEqual(scoped[:2], baseline[:2])
        self.assertEqual(scoped[2]['status'], 'history_metadata_only')
        self.assertNotIn('resolve_backend', scoped[2])
        self.assertNotIn('final_status', scoped[2])
        self.assertEqual([row['job_id'] for row in scoped], [row['job_id'] for row in baseline])

    def test_catalog_never_promotes_a_bad_receipt_when_selected(self):
        (self.oldest / 'resolve-receipt.json').write_text('not valid JSON')
        latest = self.list_jobs(selected_job_id='latest')
        self.assertEqual([row['status'] for row in latest], [
            'history_metadata_only', 'history_metadata_only', 'assembly_plan_ready'])
        with self.assertRaises(BlueprintError):
            self.list_jobs(selected_job_id=self.oldest.name)

    def test_selected_id_must_be_a_literal_task_id_or_latest(self):
        for value in (None, '*', '../latest', str(self.oldest), []):
            with self.subTest(value=value), self.assertRaises(BlueprintError):
                self.list_jobs(selected_job_id=value)
