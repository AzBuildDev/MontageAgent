import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.resolve_navigation_binding import prepare_navigation_binding
from scripts.resolve_production_backend import _event
from scripts.resolve_task_backend import OFFICIAL
import scripts.resolve_recovered_timeline_backend


class NavigationBindingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.job = self.root/'work'/'openmontage-app-test'; self.job.mkdir(parents=True)
        self.plan_path = self.job/'assembly-plan.json'; _event(self.plan_path, {'format':'test'})
        self.journal = self.job/'native-official-navigation-test'; self.journal.mkdir()
        self.source = self.root/'source.mov'; self.source.write_bytes(b'source')
        self.plan = {'resolve_backend':OFFICIAL}
        self.receipt = {'project':{'id':'p','name':'Project'},
            'working_timeline':{'id':'w','name':'Working'}, 'source_timeline':{'id':'s'}}
        _event(self.job/'resolve-receipt.json', self.receipt)
        self.proof = type('Proof', (), {})()
        self.proof.job=self.job;self.proof.plan=self.plan
        self.proof.sources = {str(self.source):hashlib.sha256(b'source').hexdigest()}
        self.proof.receipt = self.receipt
        self.proof._check_anchors = lambda: None
        self.load = patch('scripts.openmontage_preview.load_job', return_value=(self.job,self.plan,self.receipt))
        self.timeline = patch('scripts.resolve_timeline_backend.OfficialTimelineBackend', return_value=self.proof)
        self.load_mock=self.load.start(); self.timeline.start(); self.addCleanup(self.load.stop); self.addCleanup(self.timeline.stop)

    def prepare(self):
        return prepare_navigation_binding(self.root, self.plan_path, 'a'*64, self.journal)

    def test_binding_uses_proven_receipt_and_source(self):
        binding, proof = self.prepare()
        self.assertIs(proof,self.proof)
        self.assertEqual(binding['timeline'],{'id':'w','name':'Working'})
        self.assertEqual(binding['source_timeline_id'],'s')

    def test_changed_source_and_child_variants_fail_closed(self):
        self.source.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'source media changed'): self.prepare()
        self.source.write_bytes(b'source')
        self.receipt['source_color_variant'] = {}
        (self.job/'resolve-receipt.json').unlink();_event(self.job/'resolve-receipt.json',self.receipt)
        with self.assertRaises(ValueError): self.prepare()

    def test_missing_source_suggests_reconnecting_the_original_disk(self):
        self.source.unlink()
        with self.assertRaisesRegex(ValueError,'找不到任务素材.*连接原素材所在的硬盘'):
            self.prepare()

    def test_unreadable_source_is_not_reported_as_changed(self):
        with patch('scripts.resolve_navigation_binding._sha',side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(ValueError,'无法读取任务素材.*访问权限'):
                self.prepare()

    def test_receipt_changed_after_load_is_rejected(self):
        self.receipt['project'] = {'id':'p','name':'Changed'}
        with self.assertRaisesRegex(ValueError,'receipt changed'): self.prepare()

    def test_recovered_child_uses_separate_proof(self):
        self.receipt['source_color_variant']={'publication_kind':'checkpoint_recovery'}
        (self.job/'resolve-receipt.json').unlink()
        _event(self.job/'resolve-receipt.json', self.receipt)
        with patch('scripts.resolve_recovered_timeline_backend.RecoveredTimelineBackend',return_value=self.proof) as recovered:
            binding, proof=self.prepare()
            self.assertIs(proof,self.proof)
            self.assertEqual(binding['timeline']['id'],'w')
            recovered.assert_called_once()
            self.load_mock.assert_not_called()
        self.receipt['effects_variant']={}
        (self.job/'resolve-receipt.json').unlink();_event(self.job/'resolve-receipt.json',self.receipt)
        with self.assertRaisesRegex(ValueError,'child publication'): self.prepare()

    def test_foreign_journal_is_rejected(self):
        foreign = self.root/'native-official-navigation-foreign'; foreign.mkdir()
        with self.assertRaisesRegex(ValueError,'exact new task journal'):
            prepare_navigation_binding(self.root,self.plan_path,'a'*64,foreign)
