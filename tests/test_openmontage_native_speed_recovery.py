"""Recovery identities and publication; mocked SDK is not live acceptance."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from scripts import openmontage_native_history as native
from scripts import openmontage_retime_job as speed
from scripts import openmontage_retime_native as maps
from scripts import openmontage_style as style
from scripts.openmontage_preview import load_job
from scripts.openmontage_retime_effects import joint_review_candidates
from scripts.openmontage_resolve import plan_sha256


class NativeSpeedBindingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name).resolve()
        self.job = self.workspace / "work/openmontage-app-recovered"
        self.job.mkdir(parents=True)
        self.items = [{"id": f"old-{i}", "name": f"{i}.mov", "start": 100 + i * 24,
            "end": 124 + i * 24, "duration": 24} for i in range(2)]
        self.new_items = [{**row, "id": f"new-{i}"} for i, row in enumerate(self.items)]
        self.shots = [{"source_path": f"/old/{i}.mov", "candidate_id": f"candidate-{i}",
            "source_sha256": f"source-{i}"} for i in range(2)]
        self.mappings = {row["source_path"]: f"/external-approved-volume/{i}.mov" for i, row in enumerate(self.shots)}
        self.old_media = [{"id": f"media-{i}", "file_path": shot["source_path"], "fps": 24, "frames": "240"}
            for i, shot in enumerate(self.shots)]
        self.media = [{**row, "id": f"new-media-{i}", "file_path": self.mappings[row["file_path"]]}
            for i, row in enumerate(self.old_media)]
        self.candidates = [{"timeline_item_id": row["id"], "media_pool_item_id": f"media-{i}",
            "record_start_frame": row["start"], "record_end_frame": row["end"], "source_start_frame": 48,
            "source_end_frame": 72, "item_index": i, "frames": [], "track_index": 1}
            for i, row in enumerate(self.items)]
        self.curve = {"cut": 1, "timeline_item_id": "old-0", "media_pool_item_id": "media-0",
            "source_path": "/old/0.mov", "source_sha256": "source-0", "source_start_frame": 48,
            "source_end_frame": 60, "source_rate": {"numerator": 24, "denominator": 1},
            "timeline_rate": {"numerator": 24, "denominator": 1}, "record_start_frame": 100,
            "record_end_frame": 124, "allowed_start_frame": 0, "allowed_end_frame": 240,
            "points": [{"record_frame": 0, "source_offset_frame": {"numerator": 0, "denominator": 1}},
                {"record_frame": 24, "source_offset_frame": {"numerator": 12, "denominator": 1}}]}
        self.verified = {"entry": "SeqContainer/new.xml", "clips": [{"item": row, "item_index": i,
            "source_start_frame": 48, "source_end_frame": 60 if i == 0 else 72}
            for i, row in enumerate(self.items)]}
        self.geometry = [{"transform": {"RotationAngle": 0}, "crop": {}}] * 2
        variant = {"workspace_root": "/old/workspace", "basis_receipt": {
            "shots": deepcopy(self.shots), "timeline_items": deepcopy(self.items), "timeline_fps": 24},
            "basis_candidates": deepcopy(self.candidates), "curves": [deepcopy(self.curve)],
            "exported_sequence": {"clips": [{"id": f"export-{i}", "source_path": shot["source_path"]}
                for i, shot in enumerate(self.shots)], "live_to_exported_item_ids": {f"old-{i}": f"export-{i}" for i in range(2)}},
            "review_candidates": speed.review_candidates(self.verified, self.candidates, [self.curve]),
            "grade_readback": [{"id": row["id"], "grade": "opaque"} for row in self.items],
            "geometry": deepcopy(self.geometry), "pipeline": {"colorScienceMode": "davinciYRGB"},
            "binding_method": "native_timeline_duplicate_preserved_retime",
            "native_readback_path": "/old/runtime/readback.drp", "native_readback_entry": "old.xml"}
        self.checkpoint = {"resolve_receipt": {"timeline_items": deepcopy(self.items), "retime_variant": variant},
            "native_state": {"retime_media": deepcopy(self.old_media), "geometry": deepcopy(self.geometry),
                "audio": [{"index": 1, "items": []}], "audio_sources": []},
            "sequence": {"entry": "SeqContainer/old.xml"}}
        self.operation = {"history_job_id": "archived-job", "receipt_path": str(self.job / "native-recovery/execution.json")}
        self.receipt = {"project": {"name": "Recovered", "id": "new-project"},
            "working_timeline": {"id": "new-timeline"}, "timeline_items": self.new_items,
            "project_export": str(self.job / "RecoveredNative.drp")}
        self.current = {"id": "new-timeline"}
        self.probes = [{"item": row} for row in self.new_items]
        self.checkpoint_path = self.workspace / "archive/native-checkpoint.json"
        self.checkpoint_path.parent.mkdir()
        self.archive(self.checkpoint_path.with_name("NativeProject.drp"), "SeqContainer/old.xml")
        self.calls = []

    @staticmethod
    def archive(path, entry, parameter="unchanged"):
        with ZipFile(path, "w") as archive:
            archive.writestr(entry, '<Sm2SequenceContainer><AudioTrackVec><EffectFiltersBA>'
                + parameter + '</EffectFiltersBA></AudioTrackVec></Sm2SequenceContainer>')

    def basis(self, media=None):
        return native.recovered_speed_basis(self.checkpoint, self.mappings,
            self.media if media is None else media, self.workspace, self.job, self.operation, self.new_items)

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "phase18a_inventory_snapshot": return {"clips": self.media}
        if action == "get_current": return self.current
        if action == "export_project":
            self.archive(Path(params["path"]), "SeqContainer/new.xml")
            return {"success": True}
        raise AssertionError((tool, action, params))

    async def bind(self, *, mismatch=None, joint=False):
        expected = self.basis()
        verified = deepcopy(self.verified)
        for row, item in zip(verified["clips"], self.new_items): row["item"] = item
        if joint:
            verified["raw_timeline_items"] = self.new_items
            self.receipt["effects_variant"] = {"effects": []}
            old = self.checkpoint["resolve_receipt"]["retime_variant"]
            old["review_candidates"] = joint_review_candidates(self.verified, self.candidates, [self.curve], [], self.old_media)
            expected = self.basis()
        if mismatch == "range": verified["clips"][0]["source_end_frame"] += 1
        if mismatch == "item": verified["clips"][0]["item"] = {**self.new_items[0], "id": "unbound"}
        geometry = deepcopy(self.geometry)
        if mismatch == "geometry": geometry[0] = {"transform": {"RotationAngle": 90}, "crop": {}}
        grades = [{"item": row} for row in expected["grade_readback"]]
        if mismatch == "grade": grades[0]["item"] = {**grades[0]["item"], "grade": "changed"}
        with (patch.object(speed, "read_video_probes", new=AsyncMock(return_value=(self.probes, geometry))),
              patch.object(maps, "verify_retimed_sequence", return_value=verified) as verify,
              patch.object(style, "read_pipeline", new=AsyncMock(return_value=expected["pipeline"])),
              patch.object(native, "read_grades", new=AsyncMock(return_value=grades))):
            await native.bind_recovered_speed(self.call, self.workspace, self.job, self.checkpoint,
                self.checkpoint_path, self.receipt, self.mappings, self.operation)
        return verify

    def test_basis_changes_only_approved_paths_and_media_and_live_review_ids(self):
        before = deepcopy(self.checkpoint)
        result = self.basis(list(reversed(self.media)))
        old = before["resolve_receipt"]["retime_variant"]
        self.assertEqual(result["basis_receipt"]["timeline_items"], old["basis_receipt"]["timeline_items"])
        self.assertEqual(result["exported_sequence"]["live_to_exported_item_ids"], old["exported_sequence"]["live_to_exported_item_ids"])
        self.assertEqual(result["curves"][0], {**old["curves"][0], "source_path": self.mappings["/old/0.mov"], "media_pool_item_id": "new-media-0"})
        self.assertEqual(result["review_candidates"][0]["timeline_item_id"], "new-0")
        self.assertEqual(result["grade_readback"][0]["id"], "new-0")
        self.assertEqual(result["basis_candidates"][0]["timeline_item_id"], "old-0")
        self.assertEqual(result["binding_method"], "verified_full_native_history_recovery")
        self.assertEqual(self.checkpoint, before)

    def test_duplicate_or_changed_source_is_rejected_not_bound_by_position(self):
        for name in ("fps", "frames", "missing", "duplicate_path", "duplicate_id"):
            media = deepcopy(self.media)
            if name == "fps": media[0]["fps"] = 30
            if name == "frames": media[0]["frames"] = "241"
            if name == "missing": media.pop(0)
            if name == "duplicate_path": media.append({**media[0], "id": "other"})
            if name == "duplicate_id": media[1]["id"] = media[0]["id"]
            with self.subTest(name=name), self.assertRaises(ValueError): self.basis(media)

    async def test_full_native_baseline_and_canonical_operation_use_new_job(self):
        verify = await self.bind()
        variant = self.receipt["retime_variant"]
        self.assertEqual(variant["native_readback_path"], self.receipt["project_export"])
        self.assertEqual(variant["native_readback_entry"], "SeqContainer/new.xml")
        self.assertEqual(variant["operation_receipt_path"], str(self.job / "retime-job-operation.json"))
        self.assertEqual(verify.call_args.args[0], self.workspace)
        root = native._parse_sequence(native._archive(Path(variant["native_readback_path"]))[variant["native_readback_entry"]])
        self.assertIs(speed.retime_picture_parameter_root(root, variant), root)
        self.assertIsNotNone(root.find("AudioTrackVec"))

    async def test_joint_candidate_frames_use_actual_joint_rebuilder(self):
        verify = await self.bind(joint=True)
        self.assertEqual(verify.call_args.kwargs, {"effects": []})
        self.assertEqual(self.receipt["retime_variant"]["review_candidates"][0]["cut_index"], 1)

    async def test_speed_recovery_front_gate_uses_verified_import_metadata_comparator(self):
        with patch.object(native, 'verify_recovery_parameter_readback',
                          wraps=native.verify_recovery_parameter_readback) as comparison:
            await self.bind()
        self.assertEqual(comparison.call_args.kwargs, {'native_import': True})
        self.assertEqual(comparison.call_args.args[1], self.job)

    async def test_changed_ranges_geometry_identity_and_grade_do_not_publish_variant(self):
        for name in ("range", "geometry", "item", "grade"):
            with self.subTest(name=name), self.assertRaises(ValueError): await self.bind(mismatch=name)
            self.assertNotIn("retime_variant", self.receipt)

    async def test_native_audio_parameters_are_not_removed_from_comparison(self):
        self.archive(self.checkpoint_path.with_name("NativeProject.drp"), "SeqContainer/old.xml", "changed-audio-fx")
        with self.assertRaisesRegex(ValueError, "调色或效果参数不同"): await self.bind()
        self.assertNotIn("retime_variant", self.receipt)

    async def test_audio_topology_source_range_and_path_preserved(self):
        old_tracks = [{"index": 1, "items": [{"id": "old-audio", "start": 100, "end": 148, "duration": 48}]},
            {"index": 2, "items": []}]
        tracks = deepcopy(old_tracks)
        tracks[0]["items"][0]["id"] = "new-audio"
        old_row = {"track_index": 1, "item_index": 0, "media_pool_item_id": "old-music",
            "source_start": 9, "source_end": 57, "source_path": "/old/music.wav"}
        self.checkpoint["native_state"].update(audio=old_tracks, audio_sources=[old_row])
        self.mappings["/old/music.wav"] = "/new/music.wav"
        binding = {key: value for key, value in old_row.items() if key != "source_path"}
        binding["media_pool_item_id"] = "new-music"
        for kind in ("same", "range", "path", "extra_track", "extra_clip"):
            current = deepcopy(tracks)
            row = deepcopy(binding)
            path = "/new/music.wav"
            if kind == "range": row["source_end"] += 1
            if kind == "path": path = "/other/music.wav"
            if kind == "extra_track": current.append({"index": 3, "items": []})
            if kind == "extra_clip": current[1]["items"] = [{"id": "extra"}]
            call = AsyncMock(return_value={"properties": {"File Path": path}})
            with (patch.object(native, "audio_tracks", new=AsyncMock(return_value=current)),
                  patch.object(native, "read_audio_bindings", new=AsyncMock(return_value=[row]))):
                if kind == "same": await native.verify_recovered_audio(call, self.checkpoint, self.mappings)
                else:
                    with self.subTest(kind=kind), self.assertRaises(ValueError):
                        await native.verify_recovered_audio(call, self.checkpoint, self.mappings)

    async def test_published_retime_operation_is_required_by_existing_preview(self):
        await self.bind()
        from scripts.openmontage_retime_effects import joint_speed_publication
        plan = {"format": "openmontage-resolve-assembly-1", "shots": self.shots}
        plan["plan_sha256"] = plan_sha256(plan)
        receipt = {**self.receipt, "openmontage_plan_sha256": plan["plan_sha256"],
            "status": "assembled_pending_audio_render", "shots": self.shots, "source_timeline": {"id": "new-original"}}
        for name, value in (("assembly-plan.json", plan), ("resolve-receipt.json", receipt)):
            (self.job / name).write_text(json.dumps(value))
        path = self.job / "assembly-plan.json"
        with self.assertRaises(FileNotFoundError): load_job(self.workspace, str(path), plan["plan_sha256"])
        operation = joint_speed_publication(Path("archived-job"), self.job, plan["plan_sha256"], receipt["retime_variant"], True)
        record = self.job / "retime-job-operation.json"
        record.write_text(json.dumps(operation))
        self.assertEqual(load_job(self.workspace, str(path), plan["plan_sha256"])[2], receipt)
        operation["retime_variant"]["curves"][0]["source_end_frame"] += 1
        record.write_text(json.dumps(operation))
        with self.assertRaisesRegex(ValueError, "publication"): load_job(self.workspace, str(path), plan["plan_sha256"])


class NativeSpeedExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests.test_openmontage_native_recovery import NativeRecoveryTests
        self.base = NativeRecoveryTests()
        await self.base.asyncSetUp()
        self.addCleanup(self.base.doCleanups)
        self.calls = []
        self.imported = False
        self.duplicated = False
        b = self.base
        self.items = [{**row, "id": "recovered-" + row["id"]} for row in b.fixture.items]
        self.original = {"id": "imported-original", "name": "Historical Working", "index": 1}
        self.duplicate = {"id": "recovered-timeline", "name": "OpenMontage Recovered " + b.new_job.name[-12:], "index": 2}
        self.media = [{"id": f"new-media-{i}", "file_path": shot["source_path"], "fps": 24, "frames": "240"}
            for i, shot in enumerate(b.plan["shots"])]
        b.plan["edit_decisions_sha256"] = "synthetic-decisions"
        b.plan["plan_sha256"] = plan_sha256(b.plan)
        b.write(b.plan_path, b.plan)
        b.provenance["plan_sha256"] = b.plan["plan_sha256"]
        b.write(b.new_job / "history-recovery.json", b.provenance)
        self.snapshot = deepcopy(b.snapshot)
        self.snapshot["resolve_receipt"]["status"] = "assembled_pending_audio_render"
        self.snapshot["resolve_receipt"]["retime_variant"] = {"archived": "speed"}
        for index, row in enumerate(self.snapshot["native_state"]["candidates"]): row["item_index"] = index
        self.snapshot["native_state"]["audio"] = [{"index": 1, "items": []}]

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        b = self.base
        name = "_mcp_OpenMontage_Recovered_" + b.new_job.name[-16:]
        if action == "launch": return {"success": True}
        if action == "probe_project_lifecycle": return {"current_project": None, "projects": []}
        if action == "import_project": self.imported = True; return {"success": True}
        if tool == "project_manager" and action == "list": return {"projects": [name]}
        if action in {"load", "save", "set_current"}: return {"success": True}
        if tool == "project_manager" and action == "get_current": return {"name": name, "id": "recovered-project"}
        if tool == "timeline" and action == "list": return {"timelines": [self.original] + ([self.duplicate] if self.duplicated else [])}
        if action == "duplicate": self.duplicated = True; return {"success": True, "name": params["name"]}
        if tool == "timeline" and action == "get_current": return self.duplicate if self.duplicated else self.original
        if action == "phase18a_inventory_snapshot": return {"clips": self.media}
        if action == "get_items": return {"items": self.items}
        if action == "project_settings_snapshot": return {"settings": b.fixture.state["project_settings"]}
        if action == "get_setting": return {"settings": b.fixture.state["timeline_settings"]}
        if action == "export_project":
            b.fixture.archive(Path(params["path"]))
            return {"success": True}
        raise AssertionError((tool, action, params))

    async def execute(self, *, fail=False):
        from scripts import openmontage_resolve as resolve
        b = self.base
        checkpoint_path = b.archived_job / "final-synthetic/native-checkpoint.json"
        state = {**deepcopy(b.fixture.state), "audio": self.snapshot["native_state"]["audio"]}
        async def bind(call, workspace, job, checkpoint, record, receipt, mappings, operation):
            self.assertEqual(receipt["shots"], b.plan["shots"])
            self.assertNotIn("picture_check_receipt", receipt)
            if fail: raise ValueError("synthetic actual curve mismatch")
            receipt["retime_variant"] = {"workspace_root": str(workspace),
                "operation_receipt_path": str(job / "retime-job-operation.json"),
                "native_execution_receipt_path": operation["receipt_path"], "curves": [{"cut": 1}],
                "native_readback_path": receipt["project_export"], "binding_method": "verified_full_native_history_recovery"}
        with (patch.object(native, "archived_checkpoint", return_value=(self.snapshot, checkpoint_path)),
              patch.object(resolve, "build_assembly_plan", return_value=b.plan),
              patch.object(native, "bind_recovered_speed", side_effect=bind) as binding,
              patch.object(native, "inspect_live", new=AsyncMock(return_value=(self.duplicate, [], state["geometry"]))),
              patch.object(native, "read_native_state", new=AsyncMock(return_value=state)),
              patch.object(native, "bind_native_sequence", return_value={"entry": "SeqContainer/working.xml"}),
              patch.object(native, "verify_recovered_audio", new=AsyncMock()) as audio):
            prepared = b.prepare()
            result = await native.execute_native_recovery(self.call, b.workspace, str(b.plan_path), b.plan["plan_sha256"],
                prepared["receipt_path"], prepared["preparation_sha256"])
        binding.assert_awaited_once()
        audio.assert_awaited_once()
        return result

    async def test_executor_publishes_speed_operation_and_existing_preview_can_load_it(self):
        result = await self.execute()
        b = self.base
        job, plan, receipt = load_job(b.workspace, str(b.plan_path), b.plan["plan_sha256"])
        self.assertEqual(result["status"], "assembled_pending_audio_render")
        self.assertEqual(job, b.new_job)
        self.assertFalse(receipt["editing_authorized"])
        self.assertFalse(receipt["native_recovery"]["approvals_transferred"])
        self.assertEqual(sum(action == "import_project" for _, action, _ in self.calls), 1)
        self.assertEqual(sum(action == "duplicate" for _, action, _ in self.calls), 1)
        self.assertFalse(any(action == "append_to_timeline" for _, action, _ in self.calls))
        operation = json.loads((job / "retime-job-operation.json").read_text())
        self.assertEqual(operation["retime_variant"], receipt["retime_variant"])
        self.assertFalse(operation["visual_speed_verified"])
        self.assertFalse(operation["final_film"])

    async def test_curve_failure_retains_import_without_publication_or_replay(self):
        with self.assertRaisesRegex(ValueError, "curve mismatch"): await self.execute(fail=True)
        b = self.base
        self.assertTrue(self.imported)
        self.assertFalse((b.new_job / "resolve-receipt.json").exists())
        self.assertFalse((b.new_job / "retime-job-operation.json").exists())
        value = json.loads((b.new_job / "native-recovery-current.json").read_text())
        self.assertEqual(value["status"], "execution_failed_requires_inspection")
        self.assertFalse(value["native_state_restored"])
        self.assertEqual(sum(action == "import_project" for _, action, _ in self.calls), 1)


class NativeRecoveryDuplicateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old = {"id": "old", "name": "Original", "index": 1}
        self.copy = {"id": "new", "name": "Recovered", "index": 3}
        self.archive = {"id": "archive", "name": "Original_archived_v01", "index": 2}
        self.response = {"success": True, "name": "Recovered", "_versioning": {
            "archived": True, "archived_version": 1, "analysis_run_id": "specific-run"}}
        self.version = {"timeline_name": "Original", "version": 1, "analysis_run_id": "specific-run",
            "archived_timeline_name": "Original_archived_v01"}

    async def test_one_confirmed_archive_is_bound_to_operation_version_not_name_guess(self):
        call = AsyncMock(return_value={"success": True, "versions": [self.version]})
        copy, archive = await native.bind_recovery_duplicate(call, [self.old],
            [self.old, self.archive, self.copy], self.old, self.response, "Recovered")
        self.assertEqual(copy, self.copy)
        self.assertEqual(archive["version"], self.version)
        call.assert_awaited_once_with("timeline_versioning", "list_versions", {"timeline_name": "Original"})

    async def test_no_archive_needs_no_version_call(self):
        call = AsyncMock(side_effect=AssertionError("unexpected version query"))
        copy, archive = await native.bind_recovery_duplicate(call, [self.old], [self.old, self.copy],
            self.old, {"success": True, "name": "Recovered"}, "Recovered")
        self.assertEqual(copy, self.copy)
        self.assertIsNone(archive)

    async def test_archive_version_run_original_or_name_mismatch_rejected(self):
        for key in self.version:
            row = {**self.version, key: "wrong"}
            call = AsyncMock(return_value={"success": True, "versions": [row]})
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "版本读回"):
                await native.bind_recovery_duplicate(call, [self.old], [self.old, self.archive, self.copy],
                    self.old, self.response, "Recovered")

    async def test_unowned_extra_or_modified_original_or_duplicate_ids_rejected(self):
        call = AsyncMock(return_value={"success": True, "versions": [self.version]})
        for rows in ([self.old, self.archive, self.copy, {"id": "extra", "name": "Other"}],
                     [{**self.old, "name": "Modified"}, self.copy],
                     [self.old, self.copy, self.copy]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                await native.bind_recovery_duplicate(call, [self.old], rows, self.old, self.response, "Recovered")
