"""Synthetic reference fixtures exercise relocation, not new visual analysis."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts.editing_blueprint import canonical_sha256
from scripts.montage_history import restore_reference_evidence
from scripts.openmontage_reference import reference_project_context
from scripts.phase17_contracts import validate_reference_frame_review
from scripts.reference_frame_review_commit import commit_reference_frame_review
from tests.test_reference_frame_review_commit import _Env, _interpretations


class HistoryReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = _Env(self.root)
        self.source = self.env.workspace
        self.rows = _interpretations()
        # An observation containing a path is prose, not a path binding.
        self.rows[0]["editorial_use"] += " observed at " + str(self.source)
        result = commit_reference_frame_review(workspace_root=self.source, run_root=self.env.run_root,
            mechanical_analysis_path=self.env.mechanical_path, interpretations=self.rows)
        self.mechanical = self.env.mechanical
        self.review = json.loads(Path(result["reference_frame_review_path"]).read_text())
        original_context = reference_project_context(self.mechanical, self.review,
            mechanical_path=str(self.env.mechanical_path), review_path=result["reference_frame_review_path"],
            duration=2, profile="story_montage")
        self.binding = original_context["reference_binding"]
        self.material = original_context["brief_template"]["reference_material"]
        self.workspace = self.root / "new workspace"
        self.archive = self.workspace / "migration-history/migration-reference"
        shutil.copytree(self.source, self.archive)
        self.offline = self.root / "old workspace offline"
        self.source.rename(self.offline)
        self.before = {str(p.relative_to(self.archive)): p.read_bytes()
                       for p in self.archive.rglob("*") if p.is_file()}

    def archive_path(self, original):
        return self.archive / Path(original).relative_to(self.source)

    def restore(self):
        return restore_reference_evidence(self.workspace, self.archive, self.source, self.binding, self.material)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def alter_review(self, change):
        review = deepcopy(self.review)
        change(review)
        review["reference_frame_review_sha256"] = canonical_sha256({
            k: v for k, v in review.items() if k != "reference_frame_review_sha256"})
        self.binding["reference_frame_review_sha256"] = review["reference_frame_review_sha256"]
        self.write(self.archive_path(self.binding["reference_frame_review_path"]), review)

    def test_actual_validators_relocate_when_original_directory_is_gone(self):
        context, provenance = self.restore()
        binding = context["reference_binding"]
        mechanical = json.loads(Path(binding["mechanical_analysis_path"]).read_text())
        review = json.loads(Path(binding["reference_frame_review_path"]).read_text())
        validate_reference_frame_review(review, mechanical)
        self.assertEqual(review["shots"], self.review["shots"])
        self.assertEqual(review["reviewer"], self.review["reviewer"])
        self.assertEqual(review["audio_status"], "audio_not_reviewed")
        self.assertEqual(mechanical["ffprobe_receipt"], self.mechanical["ffprobe_receipt"])
        self.assertEqual(mechanical["upstream"], self.mechanical["upstream"])
        self.assertEqual(context["brief_template"]["reference_material"], [str(self.archive_path(self.material[0]))])
        for old, new in zip(self.mechanical["detected_shots"], mechanical["detected_shots"]):
            self.assertEqual((old["id"], old["in_seconds"], old["out_seconds"]), (new["id"], new["in_seconds"], new["out_seconds"]))
            for old_frame, new_frame in zip(old["frames"], new["frames"]):
                self.assertEqual(new_frame, {**old_frame, "absolute_path": str(self.archive_path(old_frame["absolute_path"]))})
        self.assertFalse(provenance["new_visual_review"])
        self.assertFalse(provenance["approvals_transferred"])
        self.assertEqual(provenance["original_binding"], self.binding)
        self.assertEqual(self.before, {str(p.relative_to(self.archive)): p.read_bytes()
                         for p in self.archive.rglob("*") if p.is_file()})

    def test_default_validator_still_rejects_missing_original_files(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            validate_reference_frame_review(self.review, self.mechanical)

    def test_source_frame_and_sidecar_bytes_each_remain_required(self):
        paths = [self.material[0], self.mechanical["detected_shots"][0]["frames"][0]["absolute_path"],
                 self.review["quality_artifact"]["sidecar_path"]]
        for original in paths:
            with self.subTest(original=original):
                path = self.archive_path(original)
                raw = path.read_bytes()
                path.write_bytes(raw + b"changed")
                with self.assertRaisesRegex(ValueError, "bytes changed"):
                    self.restore()
                path.write_bytes(raw)
        self.assertFalse((self.workspace / "work").exists())

    def test_missing_archive_frame_never_falls_back_to_old_directory(self):
        shutil.copytree(self.offline, self.source)
        self.archive_path(self.mechanical["detected_shots"][0]["frames"][0]["absolute_path"]).unlink()
        with self.assertRaisesRegex(ValueError, "归档参考证据缺失"):
            self.restore()
        self.assertFalse((self.workspace / "work").exists())

    def test_binding_hashes_cannot_be_replaced_by_other_valid_records(self):
        for field in ("mechanical_analysis_sha256", "reference_frame_review_sha256", "reference_source_sha256"):
            with self.subTest(field=field):
                original = self.binding[field]
                self.binding[field] = "f" * 64
                with self.assertRaisesRegex(ValueError, "原计划绑定不一致"):
                    self.restore()
                self.binding[field] = original

    def test_wrong_material_list_does_not_silently_retarget_reference(self):
        self.material = ["/another/reference.mov"]
        with self.assertRaisesRegex(ValueError, "原审核来源不一致"):
            self.restore()

    def test_original_canonical_review_hash_is_checked_before_rebinding(self):
        path = self.archive_path(self.binding["reference_frame_review_path"])
        altered = deepcopy(self.review)
        altered["shots"][0]["subject"] = "changed but not resigned"
        self.write(path, altered)
        with self.assertRaisesRegex(ValueError, "canonical artifact"):
            self.restore()

    def test_original_receipt_and_coverage_gates_are_not_bypassed(self):
        changes = [lambda r: r["review_receipt"].update(reviewer="different"),
                   lambda r: r["shots"][0]["frame_reads"].clear(),
                   lambda r: r["quality_artifact"].update(frame_count=99)]
        for change in changes:
            with self.subTest(change=change):
                self.alter_review(change)
                with self.assertRaises(ValueError):
                    self.restore()
        self.assertFalse((self.workspace / "work").exists())

    def test_archived_file_or_directory_links_are_refused(self):
        frame = Path(self.mechanical["detected_shots"][0]["frames"][0]["absolute_path"])
        path = self.archive_path(frame)
        path.unlink()
        path.symlink_to(self.offline / frame.relative_to(self.source))
        with self.assertRaisesRegex(ValueError, "归档外"):
            self.restore()
        path.unlink()
        path.parent.rename(path.parent.with_name("frames-retained"))
        path.parent.symlink_to(self.offline / frame.parent.relative_to(self.source), target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "归档外"):
            self.restore()

    def test_separate_preparations_do_not_overwrite_evidence(self):
        first, _ = self.restore()
        path = Path(first["reference_binding"]["reference_frame_review_path"])
        before = path.read_bytes()
        second, _ = self.restore()
        self.assertNotEqual(first["reference_binding"], second["reference_binding"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(any(p.name == "assembly-plan.json" for p in (self.workspace / "work").rglob("*")))


if __name__ == "__main__":
    unittest.main()
