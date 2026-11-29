import copy
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge
from scripts import openmontage_revision as revision
from scripts import openmontage_style as style
from tests import test_openmontage_preview as preview_tests
from tests.test_openmontage_rhythm_provenance import seed_rhythm
from scripts import openmontage_rhythm, openmontage_rhythm_qc
from scripts.openmontage_retime import speed_review_frames


class OpenMontageRevisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = preview_tests.OpenMontagePreviewTests()
        fixture.setUp()
        self.fixture = fixture
        self.addCleanup(fixture.temp.cleanup)
        self.workspace, self.parent = fixture.workspace, fixture.job
        self.plan_path, self.sha, self.receipt = fixture.plan_path, fixture.sha, fixture.receipt
        fixture.check_picture()
        self.geometry = [{"transform": {"RotationAngle": 0}, "crop": {}}]
        self.frames = [{"path": str(self.parent / f"checked-{index}.png"), "cut_index": 1,
                        "record_frame": frame} for index, frame in enumerate((100, 112, 123))]
        self.preview = {"job_id": self.parent.name, "plan_sha256": self.sha,
                        "status": "frames_ready_for_review", "frames": self.frames,
                        "review_geometry": self.geometry}
        (self.parent / "preview-current.json").write_text(json.dumps(self.preview))
        for name in revision.ARTIFACTS:
            (self.parent / (name + ".json")).write_text(json.dumps({"source": name}))
        self.selected = "working"
        self.current = {"id": "working", "start_frame": 100, "end_frame": 124}
        self.new_items = [{**self.receipt["timeline_items"][0], "id": "new-item"}]
        self.rows = [{"id": "working", "name": "Duplicate", "index": 4}]
        self.final = {"final_status": "completed", "final_audio_mode": "picture_only"}
        self.calls = []
        self.overrides = {}
        self.audio = []
        self.child_audio = None
        self.verified_music = False
        self.audio_binding_change = False
        self.backup = True
        self.new_grade = "base"
        self.old_grade = "base"
        self.new_pipeline = "SDR"
        self.inspect_count = 0
        self.inspect_change = None

    def tracks(self, *_):
        if self.selected == "new":
            if self.child_audio is None:
                self.child_audio = copy.deepcopy(self.audio)
                for track in self.child_audio:
                    for item in track["items"]:
                        item["id"] = "copied-" + item["id"]
            return copy.deepcopy(self.child_audio)
        return copy.deepcopy(self.audio)

    async def final_binding(self, call, job, receipt, sha, mode, current):
        tracks = self.tracks()
        if mode == "picture_only" and any(track["items"] for track in tracks):
            raise ValueError("silent delivery requires empty audio; existing audio is not owned")
        if mode == "prepared_music" and not self.verified_music:
            raise ValueError("soundtrack must have a verified one-shot import before delivery")
        return tracks

    async def audio_bindings(self, call, tracks):
        return [{"track_index": track["index"], "item_index": index,
            "media_pool_item_id": "changed" if self.selected == "new" and self.audio_binding_change else "music-media",
            "source_start": 0, "source_end": 24}
            for track in tracks for index, _ in enumerate(track["items"])]

    async def inspect(self, call, receipt):
        self.inspect_count += 1
        self.assertEqual(self.selected, receipt["working_timeline"]["id"])
        items = receipt["timeline_items"]
        value = ({**self.current, "id": self.selected},
                 [{"timeline_item_id": row["id"]} for row in items], copy.deepcopy(self.geometry))
        return self.inspect_change(self.inspect_count, value) if self.inspect_change else value

    async def grades(self, call, candidates):
        return [{"item": {"id": row["timeline_item_id"], "node_graph": self.new_grade
            if self.selected == "new" else self.old_grade}} for row in candidates]

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action in self.overrides:
            value = self.overrides[action]
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        if action == "project_settings_snapshot":
            return {"settings": {"colorScienceMode": "DaVinciYRGB", "output": self.new_pipeline
                if self.selected == "new" else "SDR"}, "timeline_count": len(self.rows),
                "current_timeline": {"id": self.selected}}
        if action == "export_project" and self.backup:
            Path(params["path"]).write_bytes(b"recoverable fixture")
        if action == "duplicate":
            self.rows.append({"id": "new", "name": params["name"], "index": 5})
            return {"success": True, "name": params["name"]}
        if action == "list":
            return {"timelines": self.rows}
        if action == "set_current":
            self.selected = next(row["id"] for row in self.rows if row["index"] == params["index"])
        if action == "get_items":
            return {"items": self.new_items}
        if action == "get_current":
            return {**self.current, "id": self.selected}
        if action == "delete_clips":
            self.assertEqual(self.selected, "new")
            self.assertFalse(params["ripple"])
            self.assertEqual(params["clip_ids"], [item["id"] for track in self.child_audio for item in track["items"]])
            self.child_audio = [{**track, "items": []} for track in self.child_audio]
        return {"success": True}

    async def create(self):
        with (patch.object(revision, "final_state", side_effect=lambda *_: copy.deepcopy(self.final)),
              patch.object(revision, "inspect_live", new=AsyncMock(side_effect=self.inspect)),
              patch.object(revision, "read_grades", new=AsyncMock(side_effect=self.grades)),
              patch.object(revision, "audio_tracks", new=AsyncMock(side_effect=self.tracks)),
              patch.object(revision, "final_audio_binding", new=AsyncMock(side_effect=self.final_binding)),
              patch.object(revision, "read_audio_bindings", new=AsyncMock(side_effect=self.audio_bindings))):
            return await revision.create_music_version(self.call, self.workspace, str(self.plan_path), self.sha)

    def children(self):
        return [path for path in (self.workspace / "work").iterdir() if path != self.parent]

    def count(self, action):
        return sum(row[1] == action for row in self.calls)

    def failure(self):
        child, = self.children()
        operation = json.loads((child / "execution-attempt.json").read_text())
        self.assertEqual(operation["status"], "execution_failed_requires_inspection")
        self.assertFalse((child / "resolve-receipt.json").exists())
        return operation

    def seed_speed(self):
        """Synthetic publication/review fixture, not native-map or pixel evidence."""
        curve = {"cut": 1, "timeline_item_id": "basis-item", "source_start_frame": 0,
            "record_start_frame": 100, "record_end_frame": 124,
            "source_rate": {"numerator": 24, "denominator": 1},
            "points": [{"record_frame": 0, "source_offset_frame": {"numerator": 0, "denominator": 1}},
                       {"record_frame": 12, "source_offset_frame": {"numerator": 6, "denominator": 1}},
                       {"record_frame": 24, "source_offset_frame": {"numerator": 30, "denominator": 1}}]}
        speed = {"parent_job_id": "original-speed-parent", "workspace_root": str(self.workspace),
            "operation_receipt_path": "original-speed-publication.json",
            "native_execution_receipt_path": "original-speed-import.json",
            "native_readback_path": "original-speed-readback.drp", "native_readback_entry": "original.xml",
            "basis_receipt": {"historical": "immutable authoring receipt"},
            "basis_candidates": [{"timeline_item_id": "basis-item"}],
            "exported_sequence": {"live_to_exported_item_ids": {"basis-item": "exported-item"}},
            "curves": [curve], "geometry": self.geometry, "pipeline": {"output": "SDR"},
            "review_candidates": [{"timeline_item_id": "item", "item_index": 0}],
            "grade_readback": [{"id": "item", "node_graph": "base"}]}
        self.receipt["retime_variant"] = speed
        (self.parent / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        (self.parent / "retime-job-operation.json").write_text(json.dumps({
            "status": "retime_variant_pending_review", "canonical_job_created": True,
            "retime_job_id": self.parent.name, "plan_sha256": self.sha,
            "receipt_path": speed["operation_receipt_path"], "retime_variant": speed}))
        frames = []
        for sample in speed_review_frames(curve):
            image = self.parent / f'speed-{sample["record_frame"]}.png'
            image.write_bytes(b"synthetic frame; no actual pixels")
            frames.append({**sample, "path": str(image), "cut_index": 1, "retime_sample": True})
        self.frames = frames
        self.preview["frames"] = frames
        (self.parent / "preview-current.json").write_text(json.dumps(self.preview))
        checked_path = Path(self.receipt["picture_check_receipt"])
        checked = json.loads(checked_path.read_text())
        checked["retime_review"] = {"frames": frames,
            "observations": [{"path": row["path"], "observation": "synthetic test observation"} for row in frames]}
        checked_path.write_text(json.dumps(checked))
        return copy.deepcopy(speed)

    async def test_speed_music_copy_rebinds_own_publication_without_changing_map_basis_or_approvals(self):
        self.prepared_parent()
        speed = self.seed_speed()
        before = {path: path.read_bytes() for path in self.parent.rglob("*") if path.is_file()}
        result = await self.create()
        child, _, bound = revision.load_job(self.workspace, result["plan_path"], self.sha)
        copied = bound["retime_variant"]
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        for key in ("curves", "basis_receipt", "basis_candidates", "exported_sequence", "native_readback_path",
                    "native_readback_entry", "native_execution_receipt_path", "geometry", "pipeline"):
            self.assertEqual(copied[key], speed[key], key)
        self.assertEqual(copied["review_candidates"], [{"timeline_item_id": "new-item", "item_index": 0}])
        self.assertEqual(copied["grade_readback"], [{"id": "new-item", "node_graph": "base"}])
        self.assertEqual(copied["parent_job_id"], self.parent.name)
        self.assertEqual(copied["operation_receipt_path"], str(child / "music-version-operation.json"))
        proof = json.loads((child / "retime-job-operation.json").read_text())
        self.assertEqual(proof["retime_variant"], copied)
        self.assertEqual(proof["retime_job_id"], child.name)
        self.assertEqual(proof["binding_method"], "native_timeline_duplicate_preserved_retime")
        self.assertTrue(proof["requires_fresh_picture_review"])
        self.assertFalse(proof["picture_approval_inherited"])
        for name in ("picture-check-current.json", "preview-current.json", "music-current.json",
                     "music-apply-attempt.json", "final-current.json", "final-review-current.json"):
            self.assertFalse((child / name).exists(), name)
        self.assertEqual(self.count("duplicate"), 1)
        self.assertEqual(self.count("delete_clips"), 1)
        proof["retime_variant"]["curves"][0]["record_end_frame"] += 1
        (child / "retime-job-operation.json").write_text(json.dumps(proof))
        with self.assertRaisesRegex(ValueError, "publication did not complete"):
            revision.load_job(self.workspace, result["plan_path"], self.sha)

    async def test_speed_copy_requires_all_boundary_frames_not_only_three_base_samples(self):
        self.seed_speed()
        self.preview["frames"] = self.frames[:3]
        (self.parent / "preview-current.json").write_text(json.dumps(self.preview))
        with self.assertRaisesRegex(ValueError, "comparison frames are not current"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 0)
        self.assertEqual(self.children(), [])

    async def test_speed_copy_with_inherited_reference_look_does_not_require_wrong_normal_speed_pairs(self):
        self.seed_speed()
        self.receipt["style_variant"] = {"grade_readback": [{"id": "item", "node_graph": "base"}]}
        (self.parent / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        result = await self.create()
        _, _, bound = revision.load_job(self.workspace, result["plan_path"], self.sha)
        self.assertEqual(bound["style_variant"]["grade_readback"], bound["retime_variant"]["grade_readback"])
        self.assertEqual(bound["revision_parent"]["comparison_frames"], [])

    async def test_speed_copy_unknown_audio_removal_keeps_failed_child_and_never_publishes(self):
        self.prepared_parent()
        self.seed_speed()
        self.overrides["delete_clips"] = ValueError("speed copied soundtrack response lost")
        with self.assertRaisesRegex(ValueError, "response lost"):
            await self.create()
        self.assertEqual(self.count("delete_clips"), 1)
        operation = self.failure()
        self.assertEqual(operation["soundtrack_removal"], "started")
        child, = self.children()
        self.assertFalse((child / "retime-job-operation.json").exists())

    async def test_speed_copy_changed_geometry_grade_or_pipeline_stops_before_audio_delete(self):
        self.prepared_parent()
        self.seed_speed()
        self.new_grade = "changed"
        with self.assertRaisesRegex(ValueError, "preserve the picture, grades or pipeline"):
            await self.create()
        self.assertEqual(self.count("delete_clips"), 0)
        self.failure()

    def test_repeated_speed_rebinding_keeps_authoring_basis_and_does_not_mutate_previous_versions(self):
        original = self.seed_speed()
        first = revision.rebound_retime(original, [{"id": "item"}], [{"id": "first-item"}],
            {"parent_job_id": "first-parent", "receipt_path": "first-copy.json"})
        snapshot = copy.deepcopy(first)
        second = revision.rebound_retime(first, [{"id": "first-item"}], [{"id": "second-item"}],
            {"parent_job_id": "second-parent", "receipt_path": "second-copy.json"})
        self.assertEqual(first, snapshot)
        self.assertEqual(original, self.receipt["retime_variant"])
        self.assertEqual(second["curves"], original["curves"])
        self.assertEqual(second["basis_receipt"], original["basis_receipt"])
        self.assertEqual(second["review_candidates"][0]["timeline_item_id"], "second-item")
        self.assertEqual(second["grade_readback"][0]["id"], "second-item")
        self.assertEqual(second["operation_receipt_path"], "second-copy.json")

    async def test_native_version_keeps_parent_bytes_and_requires_own_picture_music_and_playback(self):
        before = {path: path.read_bytes() for path in self.parent.iterdir() if path.is_file()}
        result = await self.create()
        child = Path(result["plan_path"]).parent
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        receipt = json.loads((child / "resolve-receipt.json").read_text())
        self.assertEqual(receipt["source_timeline"]["id"], "working")
        self.assertEqual(receipt["working_timeline"]["id"], "new")
        self.assertEqual(receipt["timeline_items"], self.new_items)
        self.assertNotIn("picture_check_receipt", receipt)
        self.assertNotIn("picture_preview", receipt)
        for name in ("picture-check-current.json", "preview-current.json", "music-current.json",
                     "music-apply-attempt.json", "final-current.json", "final-review-current.json"):
            self.assertFalse((child / name).exists())
        self.assertEqual(receipt["revision_parent"]["picture_frames"], self.frames)
        self.assertEqual(receipt["revision_parent"]["geometry"], self.geometry)
        self.assertEqual(json.loads((child / "assembly-plan.json").read_text()), json.loads(self.plan_path.read_text()))
        self.assertTrue(Path(receipt["project_export"]).is_file())
        self.assertEqual(result["status"], "assembled_pending_audio_render")
        operation = json.loads((child / "execution-attempt.json").read_text())
        self.assertTrue(operation["requires_fresh_picture_review"])
        self.assertFalse(operation["picture_approval_inherited"])
        self.assertEqual(operation["audio_review"], "audio_not_reviewed")
        self.assertFalse(result["final_film"])
        self.assertEqual(self.count("duplicate"), 1)
        self.assertEqual(self.selected, "new")
        self.assertTrue(all(row[1] in {"project_settings_snapshot", "save", "export_project", "duplicate",
            "list", "set_current", "get_items"} for row in self.calls))
        jobs = bridge._list_openmontage_jobs({"workspace_root": str(self.workspace)}, self.workspace)["jobs"]
        listed = next(row for row in jobs if row["job_id"] == child.name)
        self.assertEqual(listed["revision_parent_job_id"], self.parent.name)
        self.assertEqual(listed["picture_check_status"], "pending")
        self.assertIsNone(listed["final_status"])

    async def test_unfinished_audio_or_missing_picture_and_geometry_stop_before_persistent_mutation(self):
        for state in ("started", "failed_requires_inspection", "rendered_pending_inspection", None):
            self.final["final_status"] = state
            with self.assertRaisesRegex(ValueError, "exported picture"):
                await self.create()
        self.final.update(final_status="completed", final_audio_mode="prepared_music")
        with self.assertRaisesRegex(ValueError, "verified one-shot"):
            await self.create()
        self.final["final_audio_mode"] = "picture_only"
        self.audio = [{"items": [{"id": "retained-audio"}]}]
        with self.assertRaisesRegex(ValueError, "existing audio"):
            await self.create()
        self.audio = []
        self.geometry[0]["crop"] = {"left": 4}
        with self.assertRaisesRegex(ValueError, "original picture changed"):
            await self.create()
        self.geometry[0]["crop"] = {}
        self.receipt.pop("picture_check_receipt")
        (self.parent / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        with self.assertRaisesRegex(ValueError, "picture check"):
            await self.create()
        self.assertFalse(self.children())
        self.assertEqual(self.count("duplicate"), 0)
        self.assertEqual(self.count("export_project"), 0)

    async def test_pending_playback_silent_export_can_version_without_inheriting_approval(self):
        self.final["final_status"] = "rendered_pending_review"
        self.assertFalse((await self.create())["final_film"])

    async def test_rhythm_version_preserves_original_music_request_without_approvals(self):
        marker = seed_rhythm(self.parent, self.sha)
        before = {path: path.read_bytes() for path in self.parent.iterdir() if path.is_file()}
        child = Path((await self.create())["plan_path"]).parent
        state = openmontage_rhythm.rhythm_state(child, self.sha)
        self.assertEqual(state["rhythm_music_request"], marker["music_request"])
        self.assertEqual(state["rhythm_source_job_id"], marker["source_job_id"])
        self.assertEqual(json.loads((child / "beat-analysis.json").read_text()),
            json.loads((self.parent / "beat-analysis.json").read_text()))
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual(openmontage_rhythm_qc.alignment_state(child, self.sha)["rhythm_alignment"]["status"], "pending_music")
        for name in ("final-current.json", "picture-check-current.json", "music-current.json"):
            self.assertFalse((child / name).exists())

    async def test_missing_rhythm_analysis_stops_before_any_native_call_or_child(self):
        seed_rhythm(self.parent, self.sha)
        (self.parent / "beat-analysis.json").unlink()
        with self.assertRaises(FileNotFoundError):
            await self.create()
        self.assertFalse(self.calls)
        self.assertFalse(self.children())

    async def test_late_parent_rhythm_change_keeps_failed_copy_not_canonical_receipt(self):
        seed_rhythm(self.parent, self.sha)
        original = self.call
        async def changed(tool, action, params=None):
            value = await original(tool, action, params)
            if action == "duplicate":
                (self.parent / "beat-analysis.json").write_text('{"events":[{"time_seconds":99}]}')
            return value
        self.call = changed
        with self.assertRaisesRegex(ValueError, "rhythm evidence changed"):
            await self.create()
        self.failure()
        self.assertEqual(self.count("duplicate"), 1)
        child, = self.children()
        self.assertFalse((child / "beat-rhythm.json").exists())

    async def test_effect_revision_requires_completed_child_publication_before_native_call(self):
        self.receipt["effects_variant"] = {"effects": [{"after_cut": 1}]}
        (self.parent / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        before = {path: path.read_bytes() for path in self.parent.rglob("*") if path.is_file()}
        with self.assertRaises(FileNotFoundError):
            await self.create()
        self.assertFalse(self.calls)
        self.assertFalse(self.children())
        self.assertEqual(before, {path: path.read_bytes() for path in self.parent.rglob("*") if path.is_file()})

    def prepared_parent(self):
        self.final.update(final_status="rendered_pending_review", final_audio_mode="prepared_music")
        self.verified_music = True
        self.audio = [{"index": 1, "items": [{"id": "parent-music", "name": "Bound music",
            "start": 100, "end": 124, "duration": 24}]}]

    async def test_prepared_music_removes_only_child_copy_without_inheriting_any_receipts(self):
        self.prepared_parent()
        before = copy.deepcopy(self.audio)
        parent_bytes = {path: path.read_bytes() for path in self.parent.rglob("*") if path.is_file()}
        result = await self.create()
        child = Path(result["plan_path"]).parent
        self.assertEqual(self.audio, before)
        self.assertEqual(parent_bytes, {path: path.read_bytes() for path in parent_bytes})
        self.assertEqual(self.count("delete_clips"), 1)
        deletion = next(row for row in self.calls if row[1] == "delete_clips")
        self.assertEqual(deletion[2], {"clip_ids": ["copied-parent-music"], "ripple": False})
        operation = json.loads((child / "music-version-operation.json").read_text())
        self.assertEqual(operation["parent_audio"], before)
        self.assertEqual(operation["soundtrack_removal"], "verified_empty_child_audio")
        for name in ("music-current.json", "music-apply-attempt.json", "final-current.json", "picture-check-current.json"):
            self.assertFalse((child / name).exists())

    async def test_changed_copied_music_media_never_deletes_anything(self):
        self.prepared_parent()
        self.audio_binding_change = True
        with self.assertRaisesRegex(ValueError, "copied soundtrack source"):
            await self.create()
        self.assertEqual(self.count("delete_clips"), 0)
        self.failure()

    async def test_copied_audio_parent_or_video_identity_collision_never_deletes(self):
        self.prepared_parent()
        for identity in ("parent-music", "new-item", "item"):
            self.selected = "working"
            self.rows = self.rows[:1]
            self.child_audio = copy.deepcopy(self.audio)
            self.child_audio[0]["items"][0]["id"] = identity
            with self.assertRaisesRegex(ValueError, "copied soundtrack source"):
                await self.create()
        self.assertEqual(self.count("delete_clips"), 0)
        self.assertTrue(all(not (child / "resolve-receipt.json").exists() for child in self.children()))

    async def test_unknown_removal_is_retained_and_not_replayed_or_published(self):
        self.prepared_parent()
        self.overrides["delete_clips"] = ValueError("removal response lost")
        with self.assertRaisesRegex(ValueError, "removal response lost"):
            await self.create()
        self.assertEqual(self.count("delete_clips"), 1)
        operation = self.failure()
        self.assertEqual(operation["soundtrack_removal"], "started")
        self.assertEqual(operation["copied_audio"][0]["items"][0]["id"], "copied-parent-music")

    async def test_false_or_success_without_removal_cannot_publish(self):
        self.prepared_parent()
        self.overrides["delete_clips"] = {"success": False}
        with self.assertRaisesRegex(ValueError, "removal was not confirmed"):
            await self.create()
        self.overrides["delete_clips"] = {"success": True}
        self.selected = "working"
        self.rows = self.rows[:1]
        with self.assertRaisesRegex(ValueError, "soundtrack remains"):
            await self.create()
        self.assertTrue(all(not (child / "resolve-receipt.json").exists() for child in self.children()))

    async def test_parent_music_change_before_clone_and_after_delete_cannot_succeed(self):
        self.prepared_parent()
        original = self.inspect
        async def change(call, receipt):
            value = await original(call, receipt)
            if self.inspect_count == 2:
                self.audio[0]["items"][0]["duration"] = 23
            return value
        self.inspect = change
        with self.assertRaisesRegex(ValueError, "original soundtrack changed before"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 0)

    async def test_parent_music_change_after_child_removal_is_not_success(self):
        self.prepared_parent()
        original = self.inspect
        async def change(call, receipt):
            value = await original(call, receipt)
            if self.inspect_count == 5:
                self.audio[0]["items"][0]["duration"] = 23
            return value
        self.inspect = change
        with self.assertRaisesRegex(ValueError, "original picture changed while"):
            await self.create()
        self.assertEqual(self.count("delete_clips"), 1)
        self.failure()

    async def test_effect_and_music_revision_publishes_own_proof_and_logical_not_raw_items(self):
        self.prepared_parent()
        plan = json.loads(self.plan_path.read_text())
        plan["shots"].append({**plan["shots"][0], "source_in_seconds": 1, "source_out_seconds": 2})
        plan["duration_seconds"] = 2
        plan["plan_sha256"] = preview_tests.plan_sha256(plan)
        self.sha = plan["plan_sha256"]
        self.plan_path.write_text(json.dumps(plan))
        self.receipt.update(openmontage_plan_sha256=self.sha, shots=plan["shots"],
            timeline_items=[self.receipt["timeline_items"][0],
                {"id": "item-right", "name": "right", "start": 124, "end": 148, "duration": 24}])
        transition = {"id": "transition", "name": "Cross Dissolve", "start": 118, "end": 130, "duration": 12}
        raw = [self.receipt["timeline_items"][0], transition, self.receipt["timeline_items"][1]]
        self.current["end_frame"] = 148
        self.audio[0]["items"][0].update(end=148, duration=48)
        effect = {"after_cut": 1, "start_frame": 118, "end_frame": 130, "duration_frames": 12,
            "left": {"timeline_item_id": "item"}, "right": {"timeline_item_id": "item-right"}}
        self.receipt["effects_variant"] = {"raw_timeline_items": raw, "effects": [effect],
            "candidates": [{"timeline_item_id": "item", "item_index": 0},
                           {"timeline_item_id": "item-right", "item_index": 2}],
            "grade_readback": [{"id": "item", "node_graph": "base"}, {"id": "item-right", "node_graph": "base"}],
            "pipeline": {"output": "SDR"}, "parent_job_id": "original-parent",
            "operation_receipt_path": "old-import.json", "native_execution_receipt_path": "old-native.json"}
        self.receipt["style_variant"] = {"grade_readback": copy.deepcopy(self.receipt["effects_variant"]["grade_readback"])}
        (self.parent / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        (self.parent / "effects-job-operation.json").write_text(json.dumps({"status": "effects_variant_pending_review",
            "canonical_job_created": True, "effects_job_id": self.parent.name,
            "plan_sha256": self.sha, "receipt_path": "old-import.json"}))
        self.new_items = [{**item, "id": "new-" + item["id"]} for item in raw]
        self.geometry *= 2
        frames = [{"path": str(self.parent / "checked-0.png"), "record_frame": index, "cut_index": 1}
                  for index in range(11)]
        before = {path: path.read_bytes() for path in self.parent.rglob("*") if path.is_file()}
        base_inspect = self.inspect
        async def inspect(call, receipt):
            current, candidates, geometry = await base_inspect(call, receipt)
            for candidate, index in zip(candidates, (0, 2)):
                candidate["item_index"] = index
            return current, candidates, geometry
        self.inspect = inspect
        checked = {"candidates": [{"picture_repair": {"transform_after": row["transform"], "crop_after": row["crop"]}}
                                  for row in self.geometry]}
        with (patch.object(revision, "checked_picture", return_value=checked),
              patch.object(revision, "preview_state", return_value={"picture_check_status": "verified_existing", "picture_frames": frames}),
              patch.object(revision, "comparison_state", return_value={"style_comparison_frames": []})):
            result = await self.create()
        child, _, bound = revision.load_job(self.workspace, result["plan_path"], self.sha)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertEqual([item["id"] for item in bound["timeline_items"]], ["new-item", "new-item-right"])
        self.assertEqual(bound["effects_variant"]["raw_timeline_items"], self.new_items)
        self.assertEqual(bound["effects_variant"]["candidates"], [{"timeline_item_id": "new-item", "item_index": 0},
                                                                 {"timeline_item_id": "new-item-right", "item_index": 2}])
        self.assertEqual(bound["effects_variant"]["effects"][0]["right"]["timeline_item_id"], "new-item-right")
        self.assertEqual(bound["style_variant"]["grade_readback"], bound["effects_variant"]["grade_readback"])
        proof = json.loads((child / "effects-job-operation.json").read_text())
        self.assertEqual(proof["receipt_path"], str(child / "music-version-operation.json"))
        self.assertEqual(proof["binding_method"], "native_timeline_duplicate_preserved_effects")
        self.assertFalse(proof["picture_approval_inherited"])
        self.assertEqual(self.count("delete_clips"), 1)
        self.assertEqual(self.tracks(), [{"index": 1, "items": []}])

    def test_effect_rebinding_preserves_every_other_field_and_raw_locator(self):
        old = [{"id": "left"}, {"id": "right"}]
        new = [{"id": "new-left"}, {"id": "new-right"}]
        effect = {"effects": [{"after_cut": 1, "start_frame": 112, "duration_frames": 12,
            "left": {"timeline_item_id": "older-preparation-left", "source_start": 5},
            "right": {"timeline_item_id": "older-preparation-right", "source_end": 20}}],
            "candidates": [{"timeline_item_id": "left", "item_index": 0},
                           {"timeline_item_id": "right", "item_index": 2}],
            "grade_readback": [{"id": "left", "grade": "base"}, {"id": "right", "grade": "look"}],
            "pipeline": {"output": "SDR"}, "native_execution_receipt_path": "original-import.json"}
        before = copy.deepcopy(effect)
        raw = [{"id": "new-left"}, {"id": "new-transition"}, {"id": "new-right"}]
        result = revision.rebound_effects(effect, old, new, raw,
            {"parent_job_id": "parent", "receipt_path": "own-duplication.json"})
        self.assertEqual(effect, before)
        self.assertEqual(result["raw_timeline_items"], raw)
        self.assertEqual(result["candidates"], [{"timeline_item_id": "new-left", "item_index": 0},
                                              {"timeline_item_id": "new-right", "item_index": 2}])
        self.assertEqual(result["effects"][0]["right"], {"timeline_item_id": "new-right", "source_end": 20})
        self.assertEqual(result["effects"][0]["left"], {"timeline_item_id": "new-left", "source_start": 5})
        self.assertEqual(result["grade_readback"], [{"id": "new-left", "grade": "base"}, {"id": "new-right", "grade": "look"}])
        self.assertEqual(result["operation_receipt_path"], "own-duplication.json")
        self.assertEqual(result["pipeline"], effect["pipeline"])

    async def test_stale_parent_preview_fails_before_child_or_backup(self):
        self.preview["plan_sha256"] = "other"
        (self.parent / "preview-current.json").write_text(json.dumps(self.preview))
        with self.assertRaisesRegex(ValueError, "another job or plan"):
            await self.create()
        self.assertFalse(self.children())

    async def test_missing_backup_never_duplicates_and_failed_operation_remains(self):
        self.backup = False
        with self.assertRaisesRegex(ValueError, "export is missing"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 0)
        self.failure()

    async def test_unknown_duplicate_response_is_never_retried_deleted_or_approved(self):
        self.overrides["duplicate"] = ValueError("response lost")
        with self.assertRaisesRegex(ValueError, "response lost"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 1)
        self.assertEqual(self.count("delete"), 0)
        self.failure()

    async def test_nonunique_duplicate_readback_is_not_success(self):
        self.overrides["list"] = {"timelines": [{"id": "working", "name": "Duplicate", "index": 4}]}
        with self.assertRaisesRegex(ValueError, "uniquely identified"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 1)
        self.failure()

    async def test_changed_native_cut_is_not_success(self):
        self.new_items[0]["end"] = 123
        with self.assertRaisesRegex(ValueError, "original cut layout"):
            await self.create()
        self.failure()

    async def test_reused_parent_item_identity_is_not_success(self):
        self.new_items[0]["id"] = "item"
        with self.assertRaisesRegex(ValueError, "original cut layout"):
            await self.create()
        self.failure()

    async def test_parent_changed_before_clone_stops_before_duplicate(self):
        def changed(count, value):
            if count == 2:
                value[2][0]["crop"] = {"left": 1}
            return value
        self.inspect_change = changed
        with self.assertRaisesRegex(ValueError, "original changed before"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 0)
        self.failure()

    async def test_changed_grade_stops_after_one_clone_before_success(self):
        self.new_grade = "different"
        with self.assertRaisesRegex(ValueError, "grades or pipeline"):
            await self.create()
        self.assertEqual(self.count("duplicate"), 1)
        self.failure()

    async def test_changed_pipeline_is_not_ignored_with_expected_timeline_count_change(self):
        self.new_pipeline = "PQ"
        with self.assertRaisesRegex(ValueError, "grades or pipeline"):
            await self.create()
        self.failure()

    async def test_parent_changed_during_clone_is_not_accepted(self):
        def changed(count, value):
            if count == 5:
                value[2][0]["crop"] = {"left": 1}
            return value
        self.inspect_change = changed
        with self.assertRaisesRegex(ValueError, "original picture changed while"):
            await self.create()
        self.failure()

    def test_rebound_style_changes_only_native_item_identities(self):
        original = {"pipeline": {"output": "SDR"}, "grade_readback": [{"id": "item", "gain": 0.9}],
                    "layout_readback": [{"timeline_item_id": "item", "source_binding": {"trim_in": -300},
                                         "spec": {"size": 0.4}}]}
        before = copy.deepcopy(original)
        rebound = revision.rebound_style(original, self.receipt["timeline_items"], self.new_items)
        self.assertEqual(original, before)
        self.assertEqual(rebound["grade_readback"][0], {"id": "new-item", "gain": 0.9})
        self.assertEqual(rebound["layout_readback"][0], {"timeline_item_id": "new-item",
            "source_binding": {"trim_in": -300}, "spec": {"size": 0.4}})

    def test_revision_reference_comparisons_bind_previous_version_at_exact_same_times(self):
        child = self.workspace / "work/openmontage-app-comparison"
        child.mkdir()
        after = []
        for index, frame in enumerate(self.frames):
            image = child / f"frame-{index}.png"
            image.write_bytes(b"new pixels")
            after.append({**frame, "path": str(image)})
        reference = self.parent / "reference.png"
        reference.write_bytes(b"reference")
        receipt = {"style_variant": {"pipeline": "SDR"}, "revision_parent": {
            "geometry": self.geometry, "picture_frames": self.frames,
            "comparison_frames": [{**frame, "reference_path": str(reference), "applied": True,
                                   "layout_applied": True} for frame in self.frames]}}
        self.assertEqual(style.comparison_state(child, receipt, self.sha)["style_comparison_frames"], [])
        capture = {"frames": after, "review_geometry": self.geometry}
        pointer = child / "preview-current.json"
        pointer.write_text(json.dumps(capture))
        rows = style.comparison_state(child, receipt, self.sha)["style_comparison_frames"]
        self.assertEqual([row["before_path"] for row in rows], [row["path"] for row in self.frames])
        self.assertEqual([row["path"] for row in rows], [row["path"] for row in after])
        self.assertTrue(all(row["layout_applied"] and row["applied"] for row in rows))
        capture["frames"][0]["record_frame"] += 1
        pointer.write_text(json.dumps(capture))
        with self.assertRaisesRegex(ValueError, "picture times differ"):
            style.comparison_state(child, receipt, self.sha)
        capture["frames"][0]["record_frame"] -= 1
        capture["review_geometry"] = [{"crop": {"left": 1}}]
        pointer.write_text(json.dumps(capture))
        self.assertEqual(style.comparison_state(child, receipt, self.sha)["style_comparison_frames"], [])
        capture["review_geometry"] = self.geometry
        pointer.write_text(json.dumps(capture))
        reference.unlink()
        with self.assertRaisesRegex(ValueError, "frame is unavailable"):
            style.comparison_state(child, receipt, self.sha)

    async def test_closed_bridge_command_accepts_only_exact_exported_job(self):
        params = {"workspace_root": str(self.workspace), "plan_path": str(self.plan_path), "plan_sha256": self.sha}
        with patch.object(revision, "run_music_version", new=AsyncMock(return_value={"status": "assembled"})) as run:
            self.assertEqual(bridge._command({"command": "new_openmontage_music_version", "params": params}), {"status": "assembled"})
            with self.assertRaisesRegex(bridge.BlueprintError, "exact exported"):
                bridge._command({"command": "new_openmontage_music_version", "params": {**params, "timeline": "arbitrary"}})
            self.assertEqual(run.await_count, 1)
