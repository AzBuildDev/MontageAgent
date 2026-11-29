"""Dispatch boundaries only; evidence acceptance is tested by each binder."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.resolve_color_lineage import bind_color_lineage


class ColorLineageSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.workspace=Path(self.tmp.name);self.job=self.workspace/'work'/'child';self.job.mkdir(parents=True)

    def test_explicit_recovery_uses_recovery_verifier_and_never_falls_back(self):
        receipt={'source_color_variant':{'publication_kind':'checkpoint_recovery'}}
        with patch('scripts.resolve_color_recovery_publication.validate_checkpoint_recovery',return_value={'proof':'closed'}) as recover, \
             patch('scripts.resolve_color_child_binding.bind_completed_color_child',side_effect=AssertionError('wrong route')):
            self.assertEqual(bind_color_lineage(self.workspace,self.job,{},'a'*64,receipt),{'proof':'closed'})
            recover.assert_called_once_with(self.workspace,self.job,{},'a'*64,receipt)
        with patch('scripts.resolve_color_recovery_publication.validate_checkpoint_recovery',side_effect=ValueError('tampered')), \
             patch('scripts.resolve_color_child_binding.bind_completed_color_child',side_effect=AssertionError('fallback forbidden')):
            with self.assertRaisesRegex(ValueError,'tampered'):
                bind_color_lineage(self.workspace,self.job,{},'a'*64,receipt)

    def test_missing_malformed_and_unknown_lineage_reject_without_binders(self):
        receipts=[{},*({'source_color_variant':v} for v in (None,[],{},'recovery')),
                  *({'source_color_variant':{'publication_kind':k}} for k in (None,'','ordinary','other'))]
        with patch('scripts.resolve_color_recovery_publication.validate_checkpoint_recovery',side_effect=AssertionError('must reject first')), \
             patch('scripts.resolve_color_child_binding.bind_completed_color_child',side_effect=AssertionError('must reject first')):
            for receipt in receipts:
                with self.subTest(receipt=receipt),self.assertRaises(ValueError):
                    bind_color_lineage(self.workspace,self.job,{},'a'*64,receipt)

    def test_broken_recovery_marker_symlink_cannot_downgrade(self):
        (self.job/'recovery-publication.json').symlink_to(self.job/'missing')
        with patch('scripts.resolve_color_child_binding.bind_completed_color_child',side_effect=AssertionError('must reject first')):
            with self.assertRaisesRegex(ValueError,'cannot be attached'):
                bind_color_lineage(self.workspace,self.job,{},'a'*64,{'source_color_variant':{'parent_job_id':'parent'}})
