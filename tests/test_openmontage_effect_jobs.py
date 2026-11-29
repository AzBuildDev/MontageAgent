import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from scripts import openmontage_effects as effects, openmontage_preview as preview
from scripts import openmontage_audio as audio
from tests import test_openmontage_effects as native_tests
from tests.test_openmontage_rhythm_provenance import seed_rhythm
from scripts import openmontage_rhythm as rhythm


class EffectJobInspectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.native = native_tests.DissolveExecutionTests()
        await self.native.asyncSetUp()
        self.addCleanup(self.native.doCleanups)
        self.native.job = self.native.job.resolve()
        self.native.phase, self.native.imported = "child", True
        for index, item in enumerate(self.native.child_items):
            item["name"] = f"native row {index}"
        fixture = self.native.fixture
        self.receipt = {**copy.deepcopy(fixture.receipt), "project": {"id": "project", "name": "Parent"},
            "working_timeline": {"id": "child", "name": self.native.child_name},
            "timeline_items": [row for row in self.native.child_items if row["id"] != "imported-transition"]}
        for shot in self.receipt["shots"]:
            shot.update(source_in_seconds=2, source_out_seconds=3)
        candidates = copy.deepcopy(fixture.candidates)
        for raw, row in zip((0, 2, 3), candidates):
            row.update(item_index=raw, timeline_item_id=self.native.child_items[raw]["id"])
        self.receipt["effects_variant"] = {"effects": [fixture.effect], "candidates": candidates,
            "raw_timeline_items": copy.deepcopy(self.native.child_items), "pipeline": {},
            "grade_readback": [{"id": row["timeline_item_id"], "node_graph": {"count": 1}} for row in candidates]}
        rows = []
        for raw, item in enumerate(self.native.child_items):
            row = {**item, "timeline_item_id": item["id"], "source_start": 48, "source_end": 72}
            row["media_pool_item_id"] = None if raw == 1 else candidates[(0, 2, 3).index(raw)]["media_pool_item_id"]
            row.update(file_path=None if raw == 1 else fixture.receipt["shots"][(0, 2, 3).index(raw)]["source_path"],
                       file_exists=raw != 1, media_status=None)
            rows.append(row)
        self.structure = {**fixture.current, "tracks": {"video": {"tracks": [{"items": rows}]}}}

    async def call(self, tool, action, params=None):
        if (tool, action) == ("resolve_control", "launch"):
            return {"success": True}
        if (tool, action) == ("project_manager", "get_current"):
            return self.receipt["project"]
        if action == "get_setting" and params:
            return {"settings": "24"}
        if action == "probe_timeline_structure":
            return copy.deepcopy(self.structure)
        return await self.native.call(tool, action, params)

    async def inspect(self):
        with patch("scripts.openmontage_style.read_pipeline", new=AsyncMock(return_value={})):
            return await preview.inspect_live(self.call, self.receipt)

    async def test_raw_indices_and_logical_cut_numbers_are_distinct(self):
        _, candidates, geometry = await self.inspect()
        self.assertEqual([row["item_index"] for row in candidates], [0, 2, 3])
        self.assertEqual([row["cut_index"] for row in candidates], [1, 2, 3])
        self.assertEqual(len(geometry), 3)
        self.assertEqual([row["record_frame"] for row in candidates[0]["frames"]], [100, 109, 117])
        self.assertEqual([row["record_frame"] for row in candidates[1]["frames"]], [130, 139, 147])
        self.assertEqual(candidates[1]["frames"][0]["expected_source_frame"], 54)
        grade_indices = [params["item_index"] for _, action, params in self.native.calls if action == "grade_boundary_report"]
        self.assertEqual(grade_indices, [0, 2, 3])

    async def test_missing_source_media_cannot_be_projected_away(self):
        self.native.bad_media = True
        with self.assertRaisesRegex(ValueError, "no linked media"):
            await self.inspect()

    async def test_extra_track_and_incomplete_raw_structure_are_rejected(self):
        original = copy.deepcopy(self.structure)
        self.structure["tracks"]["video"]["tracks"].append({"items": []})
        with self.assertRaisesRegex(ValueError, "exact raw sequence"):
            await self.inspect()
        self.structure = original
        self.structure["tracks"]["video"]["tracks"][0]["items"].pop(1)
        with self.assertRaisesRegex(ValueError, "exact raw sequence"):
            await self.inspect()

    async def test_same_ranges_different_native_transition_type_rejected(self):
        actual = self.native.fixture.add_transition
        with patch.object(self.native.fixture, "add_transition", side_effect=lambda **kw: actual(**kw, pretty="Wipe")):
            with self.assertRaisesRegex(ValueError, "requested effect"):
                await self.inspect()

    async def test_native_grades_and_trims_still_verified(self):
        self.native.changed_grade = True
        with self.assertRaisesRegex(ValueError, "existing grades"):
            await self.inspect()
        self.native.changed_grade = False
        self.native.changed_trim = True
        with self.assertRaisesRegex(ValueError, "native assembled source range"):
            await self.inspect()

    async def test_raw_layout_change_rejected_before_export(self):
        self.native.child_items[1]["start"] += 1
        with self.assertRaisesRegex(ValueError, "layout changed"):
            await self.inspect()
        self.assertFalse(any(action == "export_project" for _, action, _ in self.native.calls))

    async def test_review_frames_uses_logical_number_even_in_later_batch(self):
        _, candidates, _ = await self.inspect()
        requested = candidates[2]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            returned = copy.deepcopy(requested)
            for row in returned["frames"]:
                path = root / f"{row['index']}.png"
                path.write_bytes(b"test")
                row.update(absolute_path=str(path), time_seconds=row["source_time_seconds"])
            capture = {"timeline_id": "child", "candidate_count": 1, "candidates": [returned]}
            result = preview.review_frames(capture, [requested], "child", root)
        self.assertEqual([row["cut_index"] for row in result], [3, 3, 3])

    def test_starved_single_clip_region_not_replaced_by_blended_samples(self):
        candidates = copy.deepcopy(self.receipt["effects_variant"]["candidates"])
        transition = {**self.native.fixture.effect, "start_frame": 102}
        with self.assertRaisesRegex(ValueError, "insufficient independent"):
            effects.single_clip_frames(candidates, [transition], {row["id"]: row for row in self.native.fixture.media})

    def test_parent_picture_approval_does_not_cover_effect_composites(self):
        with self.assertRaisesRegex(ValueError, "every effect composite"):
            effects.checked_effect_frames(self.native.job, self.receipt, {})

    def test_all_effect_frames_need_independent_observations_and_existing_images(self):
        clips = self.receipt["timeline_items"]
        rows = []
        for frame in (117, 118, 124, 129, 130):
            image = self.native.job / f"effect-{frame}.png"
            image.write_bytes(b"test")
            rows.append({"path": str(image), "after_cut": 1, "record_frame": frame,
                "left_item_id": clips[0]["id"], "right_item_id": clips[1]["id"]})
        checked = {"effects_review": {"status": "explicit_frame_observations", "frames": rows,
            "observations": [{"path": row["path"], "observation": "test frame evidence"} for row in rows]}}
        effects.checked_effect_frames(self.native.job, self.receipt, checked)
        wrong = copy.deepcopy(checked)
        wrong["effects_review"]["observations"].pop()
        with self.assertRaisesRegex(ValueError, "every effect composite"):
            effects.checked_effect_frames(self.native.job, self.receipt, wrong)
        Path(rows[-1]["path"]).unlink()
        with self.assertRaisesRegex(ValueError, "missing or outside"):
            effects.checked_effect_frames(self.native.job, self.receipt, checked)


class EffectJobPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.native = native_tests.DissolveExecutionTests()
        await self.native.asyncSetUp()
        self.addCleanup(self.native.doCleanups)
        self.parent = self.native.job.resolve()
        self.workspace = self.parent.parent.parent
        self.executed = await self.native.execute()
        self.receipt = {**self.native.receipt, "working_timeline": {"id": "parent", "name": "Parent"},
            "source_timeline": {"id": "original", "name": "Original"}, "openmontage_plan_sha256": "sha"}
        self.captured_receipts = []
        self.fail_capture = self.fail_inherited_audio = False

    async def open_copy(self, call, receipt):
        self.native.phase = "parent" if receipt["working_timeline"]["id"] == "parent" else "child"

    async def live(self, call, receipt):
        if not receipt.get("effects_variant"):
            return self.native.before
        return self.executed["working_timeline"], self.executed["review_candidates"], self.executed["review_geometry"]

    async def capture(self, call, receipt, current, candidates, output):
        self.captured_receipts.append(receipt)
        if self.fail_capture:
            raise ValueError("native capture failed")
        image = output / "fresh.png"
        image.write_bytes(b"fresh test capture")
        return [{"path": str(image), "cut_index": 1, "record_frame": 100}]

    async def publish(self):
        with (patch.object(effects, "inspect_live", side_effect=self.live),
              patch.object(effects, "open_working_copy", side_effect=self.open_copy),
              patch.object(audio, "source_snapshot", new=AsyncMock(return_value={"original": "preserved"})),
              patch.object(audio, "inherit_applied_music", new=AsyncMock(
                  side_effect=ValueError("wrong inherited music") if self.fail_inherited_audio else None)),
              patch.object(preview, "capture_job_frames", side_effect=self.capture)):
            return await effects.publish_effect_job(self.native.call, self.workspace, self.parent,
                {"shots": self.receipt["shots"]}, self.receipt, "sha", self.executed["receipt_path"])

    async def test_publishes_one_independent_child_without_import_or_approval_replay(self):
        self.receipt["picture_check_receipt"] = "/old/approval.json"
        self.receipt["picture_preview"] = "/old/film.mp4"
        self.receipt["style_variant"] = {"grade_readback": [{"id": "old"}]}
        result = await self.publish()
        child = self.workspace / "work" / result["effects_job_id"]
        variant = json.loads((child / "resolve-receipt.json").read_text())
        self.assertEqual(variant["source_timeline"]["id"], "parent")
        self.assertEqual(variant["working_timeline"]["id"], "child")
        self.assertNotIn("picture_check_receipt", variant)
        self.assertNotIn("picture_preview", variant)
        self.assertEqual(variant["style_variant"]["grade_readback"], variant["effects_variant"]["grade_readback"])
        self.assertEqual(len(variant["timeline_items"]), 3)
        self.assertEqual(len(variant["effects_variant"]["raw_timeline_items"]), 4)
        prepared = json.loads(Path(self.executed["prepared_receipt_path"]).read_text())
        for effect in variant["effects_variant"]["effects"]:
            cut = effect["after_cut"]
            self.assertEqual(effect["left"]["timeline_item_id"], variant["timeline_items"][cut - 1]["id"])
            self.assertEqual(effect["right"]["timeline_item_id"], variant["timeline_items"][cut]["id"])
        self.assertNotEqual(variant["effects_variant"]["effects"], prepared["effects"])
        self.assertEqual(prepared["effects"][0]["left"]["timeline_item_id"], self.receipt["timeline_items"][0]["id"])
        self.assertTrue(result["canonical_job_created"])
        self.assertFalse(result["visual_effect_verified"])
        self.assertFalse(result["final_film"])
        self.assertFalse((child / "final-current.json").exists())
        self.assertFalse((child / "picture-check-current.json").exists())
        self.assertEqual(self.native.phase, "parent")
        with self.assertRaises(FileExistsError):
            await self.publish()
        self.assertEqual(sum(action == "import_timeline_checked" for _, action, _ in self.native.calls), 1)

    async def test_failed_capture_keeps_attempt_but_does_not_publish_canonical_plan(self):
        self.fail_capture = True
        with self.assertRaisesRegex(ValueError, "capture failed"):
            await self.publish()
        attempt = json.loads(Path(self.executed["receipt_path"]).with_name("effect-job-attempt.json").read_text())
        child = self.workspace / "work" / attempt["effects_job_id"]
        self.assertEqual(attempt["status"], "failed_requires_inspection")
        self.assertFalse((child / "assembly-plan.json").exists())
        self.assertFalse((child / "resolve-receipt.json").exists())
        self.assertEqual(self.native.phase, "parent")
        with self.assertRaises(FileExistsError):
            await self.publish()

    async def test_effect_child_keeps_beat_provenance_without_old_checks_or_reimport(self):
        marker = seed_rhythm(self.parent, "sha")
        before = {path: path.read_bytes() for path in (self.parent / "beat-rhythm.json", self.parent / "beat-analysis.json")}
        result = await self.publish()
        child = self.workspace / "work" / result["effects_job_id"]
        state = rhythm.rhythm_state(child, "sha")
        self.assertEqual(state["rhythm_source_job_id"], marker["source_job_id"])
        self.assertEqual(state["rhythm_music_request"], marker["music_request"])
        self.assertEqual(json.loads((child / "beat-analysis.json").read_text()), json.loads((self.parent / "beat-analysis.json").read_text()))
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertFalse((child / "picture-check-current.json").exists())
        self.assertFalse((child / "final-current.json").exists())
        self.assertEqual(sum(action == "import_timeline_checked" for _, action, _ in self.native.calls), 1)

    async def test_missing_beat_analysis_rejects_before_publication_or_additional_native_work(self):
        seed_rhythm(self.parent, "sha")
        (self.parent / "beat-analysis.json").unlink()
        before = copy.deepcopy(self.native.calls)
        with self.assertRaises(FileNotFoundError):
            await self.publish()
        self.assertEqual(self.native.calls, before)
        self.assertFalse(Path(self.executed["receipt_path"]).with_name("effect-job-attempt.json").exists())

    async def test_late_rhythm_change_retains_attempt_without_publishing_canonical_child(self):
        seed_rhythm(self.parent, "sha")
        original = self.capture
        async def changed(*args):
            frames = await original(*args)
            (self.parent / "beat-analysis.json").write_text('{"events":[{"time_seconds":99}]}')
            return frames
        self.capture = changed
        with self.assertRaisesRegex(ValueError, "rhythm evidence changed"):
            await self.publish()
        attempt = json.loads(Path(self.executed["receipt_path"]).with_name("effect-job-attempt.json").read_text())
        child = self.workspace / "work" / attempt["effects_job_id"]
        self.assertEqual(attempt["status"], "failed_requires_inspection")
        self.assertFalse((child / "assembly-plan.json").exists())
        self.assertFalse((child / "resolve-receipt.json").exists())
        self.assertFalse((child / "beat-rhythm.json").exists())

    async def test_unverified_inherited_audio_prevents_publication_and_capture(self):
        self.fail_inherited_audio = True
        with self.assertRaisesRegex(ValueError, "wrong inherited music"):
            await self.publish()
        self.assertFalse(self.captured_receipts)
        self.assertEqual(self.native.phase, "parent")


class InheritedEffectMusicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.parent = self.root / "work/openmontage-app-parent"
        self.child = self.root / "work/openmontage-app-child"
        self.parent.mkdir(parents=True)
        self.child.mkdir()
        music = self.parent / "music-original"
        music.mkdir()
        self.wav = music / "Soundtrack.wav"
        self.wav.write_bytes(b"test wav fixture")
        self.original = {"job_id": self.parent.name, "plan_sha256": "sha", "status": "soundtrack_ready_for_listening",
            "receipt_path": str(music / "operation.json"), "soundtrack_path": str(self.wav),
            "technical_probe": {"size_bytes": self.wav.stat().st_size, "duration_seconds": 3,
                "sample_rate": 48000, "channels": 2}, "audio_review": "audio_not_reviewed", "final_film": False}
        self.save(Path(self.original["receipt_path"]), self.original)
        self.save(self.parent / "music-current.json", self.original)
        applied = self.parent / "music-apply-original"
        applied.mkdir()
        old_item = {"id": "old-audio", "start": 100, "end": 172, "duration": 72, "name": "Music"}
        self.application = {"job_id": self.parent.name, "plan_sha256": "sha", "receipt_path": str(applied / "operation.json"),
            "music_receipt_path": self.original["receipt_path"], "status": "soundtrack_applied_pending_listening_render",
            "working_timeline_id": "parent", "timeline_item": old_item, "media_pool_item_id": "soundtrack",
            "track_index": 1, "after_audio": [{"index": 1, "items": [old_item]}], "final_film": False,
            "audio_review": "audio_not_reviewed", "native_audio_readback": {"source_start": 0, "source_end_native": 71}}
        self.save(Path(self.application["receipt_path"]), self.application)
        self.save(self.parent / "music-apply-attempt.json", self.application)
        self.tracks = [{"index": 1, "items": [{**old_item, "id": "child-audio"}]}]
        self.calls = []
        self.bad_media = self.muted = False

    def save(self, path, value):
        path.write_text(json.dumps(value))

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "get_track_count": return {"count": 1}
        if action == "get_items": return {"items": copy.deepcopy(self.tracks[0]["items"])}
        if action == "get_unique_id": return {"id": "child-audio"}
        if action == "get_source_start_frame": return {"frame": 0}
        if action == "get_source_end_frame": return {"frame": 71}
        if action == "get_source_start_time": return {"time": 0.0}
        if action == "get_source_end_time": return {"time": 3.0}
        if action == "get_current": return {"id": "child", "start_frame": 100, "end_frame": 172}
        if action == "get_track_enabled": return {"enabled": not self.muted}
        if action == "get_clip_property": return {"properties": {"File Path": str(self.wav)}}
        if action == "probe_timeline_structure":
            return {"tracks": {"audio": {"tracks": [{"items": [{"timeline_item_id": "child-audio",
                "media_pool_item_id": "wrong" if self.bad_media else "soundtrack", "source_start": 0, "source_end": 72}]}]}}}
        self.fail("unexpected inherited audio operation " + action)

    async def inherit(self):
        await audio.inherit_applied_music(self.call, self.parent, self.child, {"working_timeline": {"id": "child"}}, "sha")

    async def test_exact_original_wav_reused_with_new_native_audio_identity_and_no_append(self):
        original = self.wav.read_bytes()
        await self.inherit()
        self.assertEqual(audio.music_state(self.child, "sha")["soundtrack_path"], str(self.wav))
        application = json.loads((self.child / "music-apply-attempt.json").read_text())
        self.assertEqual(application["timeline_item"]["id"], "child-audio")
        self.assertEqual(application["working_timeline_id"], "child")
        self.assertFalse(application["final_film"])
        self.assertEqual(application["audio_review"], "audio_not_reviewed")
        self.assertEqual(self.wav.read_bytes(), original)
        self.assertFalse(list(self.child.rglob("*.wav")))
        self.assertFalse(any(action in {"safe_import_media", "append_to_timeline"} for _, action, _ in self.calls))
        # Changing the parent's selection cannot retarget this exact preparation.
        self.save(self.parent / "music-current.json", {"new": "different preparation"})
        self.assertEqual(audio.music_state(self.child, "sha")["soundtrack_path"], str(self.wav))

    async def test_modified_original_preparation_invalidates_child_binding(self):
        await self.inherit()
        self.save(Path(self.original["receipt_path"]), {**self.original, "soundtrack_path": "/different.wav"})
        with self.assertRaisesRegex(ValueError, "exact original preparation"):
            audio.music_state(self.child, "sha")

    async def test_wrong_media_or_muted_native_track_is_not_inherited_as_verified(self):
        self.bad_media = True
        with self.assertRaisesRegex(ValueError, "actual source/record ranges"):
            await self.inherit()
        self.bad_media, self.muted = False, True
        with self.assertRaisesRegex(ValueError, "muted"):
            await self.inherit()

    async def test_child_path_cannot_escape_through_parent_job_reference(self):
        await self.inherit()
        pointer = json.loads((self.child / "music-current.json").read_text())
        pointer["inherited_preparation"]["parent_job_id"] = "../openmontage-app-parent"
        self.save(self.child / "music-current.json", pointer)
        with self.assertRaisesRegex(ValueError, "exact original preparation"):
            audio.music_state(self.child, "sha")
