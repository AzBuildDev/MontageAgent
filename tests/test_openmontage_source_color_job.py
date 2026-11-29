"""Source-color inspection boundaries without Resolve, App or media analysis."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts import openmontage_source_color_job as color_job
from scripts.openmontage_resolve import plan_sha256


class SourceColorJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.job = self.workspace / "work" / "openmontage-app-inspection"
        self.job.mkdir(parents=True)
        self.source = self.workspace / "source.mov"
        self.source.write_bytes(b"fixture-source-not-real-media")
        self.plan = {"format": "openmontage-resolve-assembly-1", "shots": [{"source_path": str(self.source)}]}
        self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.sha = self.plan["plan_sha256"]
        self.plan_path = self.job / "assembly-plan.json"
        self.plan_path.write_text(json.dumps(self.plan))
        self.receipt = {"openmontage_plan_sha256": self.sha, "status": "assembled_pending_audio_render",
                        "shots": copy.deepcopy(self.plan["shots"]), "source_timeline": {"id": "original"},
                        "working_timeline": {"id": "working-duplicate"}}
        (self.job / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        self.candidates = [{"timeline_item_id": "item-0", "media_pool_item_id": "media-0", "item_index": 0}]
        self.before = ({"id": "working-duplicate"}, self.candidates, [{"transform": {}, "crop": {}}])
        self.pipeline = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 (Scene)",
                         "colorSpaceOutput": "Rec.709 (Scene)", "timeline_settings": {"useCustomSettings": "0"},
                         **{key: "0" for key in ("hdrMasteringOn", "hdrDolbyControlsOn", "hdr10PlusControlsOn",
                                                 "separateColorSpaceAndGamma", "isAutoColorManage")}}
        self.native = {}
        self.dolby = {"analysis_method_exposed": True, "metadata_export_versions": ["4.0"],
                      "related_presets": ["Dolby Vision"], "project_settings": {
                          key: None for key in ("colorSpaceTimeline", "colorSpaceOutput", "hdrMasteringOn",
                              "hdrDolbyControlsOn", "hdrDolbyVersion", "hdrDolbyMasterDisplay")}}
        self.identity_change = None
        self.actions = []
        self.collected = []
        self.collector = Mock(side_effect=self.collect)
        self.call = AsyncMock(side_effect=self.resolve_read)
        self.live = AsyncMock(return_value=self.before)
        self.raw_pipeline = AsyncMock(return_value=self.pipeline)
        self.patches = [patch.object(color_job, "inspect_live", self.live),
                        patch.object(color_job, "_raw_pipeline", self.raw_pipeline)]
        for stub in self.patches:
            stub.start(); self.addCleanup(stub.stop)

    @property
    def pointer(self):
        return self.job / "source-color-current.json"

    async def resolve_read(self, tool, action, params):
        self.actions.append((tool, action))
        if (tool, action) == ("capability", "dolby_delivery"):
            self.assertEqual(params, {})
            return copy.deepcopy(self.dolby)
        if (tool, action) == ("timeline_item", "get_unique_id"):
            return {"id": "changed-item" if self.identity_change == "clip" else "item-" + str(params["item_index"])}
        if (tool, action) == ("timeline_item", "get_media_pool_item"):
            return {"id": "changed-media" if self.identity_change == "media" else "media-" + str(params["item_index"])}
        if (tool, action) == ("media_pool_item", "get_clip_property"):
            native = self.native.get(params["clip_id"], {})
            return {"properties": {"File Path": str(self.workspace / "other.mov") if self.identity_change == "source" else str(self.source), **native}}
        raise AssertionError("Unexpected Resolve operation; inspection must remain read-only")

    def collect(self, path, *, native):
        self.collected.append((path, copy.deepcopy(native)))
        return {"probe": {"color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709"},
                "native": copy.deepcopy(native), "embedded": {},
                "fingerprint": {"sha256": hashlib.sha256(self.source.read_bytes()).hexdigest(),
                                "size_bytes": self.source.stat().st_size}}

    async def inspect(self):
        return await color_job.inspect_source_color(self.call, self.workspace, self.job,
            self.plan, self.receipt, self.sha, collector=self.collector)

    def stored(self):
        pointer = json.loads(self.pointer.read_text())
        path = Path(pointer["receipt_path"])
        return pointer, path, json.loads(path.read_text())

    def replace_receipt(self, mutate):
        saved, path, value = self.stored()
        mutate(value)
        path.write_text(json.dumps(value))
        saved["receipt_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.pointer.write_text(json.dumps(saved))

    async def test_duplicate_source_and_native_binding_collected_once_per_binding(self):
        self.plan["shots"] *= 3
        self.sha = self.plan["plan_sha256"] = plan_sha256(self.plan)
        self.plan_path.write_text(json.dumps(self.plan))
        self.receipt.update(openmontage_plan_sha256=self.sha, shots=copy.deepcopy(self.plan["shots"]))
        (self.job / "resolve-receipt.json").write_text(json.dumps(self.receipt))
        self.candidates[:] = [{"timeline_item_id": "item-" + str(i), "media_pool_item_id": "media-" + str(i),
                               "item_index": i} for i in range(3)]
        self.native = {"media-2": {"Input Color Space": "Rec.709 (Scene)"}}
        result = await self.inspect()
        self.assertEqual(self.collector.call_count, 2)
        self.assertEqual([row["cut_indices"] for row in self.stored()[2]["sources"]], [[1, 2], [3]])
        self.assertEqual(result["source_color_total_count"], 2)
        self.assertEqual(result["source_color_known_count"], 2)
        self.assertEqual(self.collected[1][1], self.native["media-2"])

    async def test_unknown_source_needs_evidence_without_invented_profile(self):
        def unknown(path, *, native):
            value = self.collect(path, native=native)
            value["probe"] = {}
            return value
        self.collector.side_effect = unknown
        result = await self.inspect()
        row = self.stored()[2]["sources"][0]
        self.assertEqual(row["status"], "needs_evidence")
        self.assertNotIn("classification", row)
        self.assertEqual(result["source_color_known_count"], 0)
        self.assertTrue(any("missing or conflicting" in x for x in result["source_color_blockers"]))

    async def test_dolby_preflight_records_tagged_hlg_and_refuses_wrong_target_or_source(self):
        self.plan["finishing_intent"] = {"delivery": "dolby_vision"}
        self.plan["shots"][0]["source_sha256"] = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.sha = self.plan["plan_sha256"] = plan_sha256(self.plan)
        def hlg(path, *, native):
            value = self.collect(path, native=native)
            value["probe"] = {"color_primaries": "bt2020", "color_space": "bt2020nc",
                              "color_transfer": "arib-std-b67"}
            return value
        self.collector.side_effect = hlg
        result = await self.inspect()
        inspection = result["inspection"]
        self.assertEqual(inspection["target_pipeline"], color_job.DOLBY_TARGET)
        self.assertEqual(inspection["pipeline_status"], "hdr_pipeline_requires_native_verification")
        self.assertEqual(inspection["source_groups"][0]["normalization"], "verify_hlg_to_pq_mapping")
        self.assertEqual(inspection["dolby_capabilities"]["related_preset_count"], 1)
        self.assertEqual(self.actions.count(("capability", "dolby_delivery")), 2)
        self.assertEqual(result["source_color_known_count"], 1)
        self.assertFalse(inspection["grade_applied"])
        self.assertFalse(inspection["hdr_project_target_verified"])
        with self.assertRaisesRegex(ValueError, "binding"):
            color_job.inspection_state(self.job, self.sha)
        before = self.pointer.read_bytes()
        self.plan["shots"][0]["source_sha256"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            await self.inspect()
        self.assertEqual(self.pointer.read_bytes(), before)
        self.plan["shots"][0]["source_sha256"] = hashlib.sha256(self.source.read_bytes()).hexdigest()
        def change_preset(path, *, native):
            self.dolby["related_presets"] = ["New HDR preset"]
            return hlg(path, native=native)
        self.collector.side_effect = change_preset
        with self.assertRaisesRegex(ValueError, "capabilities changed"):
            await self.inspect()
        self.assertEqual(self.pointer.read_bytes(), before)

    def test_dolby_project_target_checks_native_settings_and_rejects_timeline_override(self):
        from scripts.resolve_official_actions import HDR_PROBE_SETTINGS
        pipeline = {**HDR_PROBE_SETTINGS, "timeline_settings": {"useCustomSettings": "0"}}
        capabilities = {"project_settings": {key: HDR_PROBE_SETTINGS[key]
                                              for key in self.dolby["project_settings"]}}
        self.assertTrue(color_job._hdr_project_target_verified(pipeline, capabilities))
        self.assertFalse(color_job._hdr_project_target_verified(
            {**pipeline,"timeline_settings":{"useCustomSettings":"1"}}, capabilities))
        capabilities["project_settings"]["colorSpaceOutput"] = "Rec.709 Gamma 2.4"
        self.assertFalse(color_job._hdr_project_target_verified(pipeline, capabilities))

    async def test_long_job_returns_counts_and_groups_without_full_evidence_payload(self):
        native = [{"cut_index": i + 1, "source_path": str(self.workspace / f"source-{i}.mov"),
                   "native": {} if i < 21 else {"Input Color Space": "unknown"}}
                  for i in range(27)]
        with patch.object(color_job, "_native_sources", AsyncMock(return_value=native)):
            result = await self.inspect()
        self.assertEqual(result["source_color_total_count"], 27)
        self.assertEqual(result["source_color_known_count"], 21)
        summary = result["inspection"]
        self.assertNotIn("sources", summary)
        self.assertNotIn("native_source_bindings", summary)
        self.assertNotIn("review_candidates", summary)
        self.assertEqual([group["source_count"] for group in summary["source_groups"]], [21, 6])
        self.assertEqual(summary["source_groups"][0]["omitted_cut_index_count"], 9)
        self.assertEqual(summary["omitted_source_count"], 0)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=True, indent=2).encode()),
                             color_job.MAX_TOOL_RESPONSE_BYTES)
        saved, path, value = self.stored()
        self.assertEqual(str(path), result["source_color_receipt_path"])
        self.assertEqual(len(value["sources"]), 27)
        self.assertEqual(value["native_source_bindings"], native)
        self.assertEqual(saved["receipt_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(color_job.inspection_state(self.job, self.sha)["source_color_known_count"], 21)

    async def test_summary_bounds_group_reasons_and_reports_omitted_evidence(self):
        await self.inspect()
        value = self.stored()[2]
        value["sources"] = [{"status": "needs_evidence", "reason": str(i) + "未知" * 2000,
                             "cut_indices": list(range(i * 1000, (i + 1) * 1000))}
                            for i in range(27)]
        state = {**color_job.inspection_state(self.job, self.sha),
                 "source_color_known_count": 0, "source_color_total_count": 27}
        result = color_job._tool_summary(state, value)
        summary = result["inspection"]
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=True, indent=2).encode()),
                             color_job.MAX_TOOL_RESPONSE_BYTES)
        self.assertEqual(summary["total_group_count"], 27)
        self.assertGreaterEqual(summary["omitted_group_count"], 19)
        self.assertEqual(summary["omitted_source_count"], summary["omitted_group_count"])
        self.assertEqual(result["source_color_total_count"], 27)
        for group in summary["source_groups"]:
            self.assertTrue(group["reason_truncated"])
            self.assertEqual(len(group["cut_indices_sample"]), 12)
            self.assertEqual(group["omitted_cut_index_count"], 988)

    async def test_hdr_is_unsupported_metadata_only_and_never_applies_grade(self):
        self.pipeline["colorSpaceTimeline"] = "Rec.2100 ST2084"
        self.pipeline["hdrMasteringOn"] = "1"
        result = await self.inspect()
        self.assertEqual(result["inspection"]["pipeline_status"], "unsupported_pipeline")
        self.assertTrue(any("HDR" in blocker for blocker in result["source_color_blockers"]))
        for key in ("grade_applied", "visual_verified", "cst_mapping_verified"):
            self.assertIs(result["inspection"][key], False)
        self.assertIs(result["inspection"]["snapshot_only"], True)
        self.assertEqual(set(self.actions), {("timeline_item", "get_unique_id"),
            ("timeline_item", "get_media_pool_item"), ("media_pool_item", "get_clip_property")})

    async def test_source_clip_or_media_identity_mismatch_rejected_before_collection(self):
        for mismatch in ("source", "clip", "media"):
            with self.subTest(mismatch=mismatch):
                self.identity_change = mismatch
                with self.assertRaisesRegex(ValueError, "changed"):
                    await self.inspect()
                self.assertFalse(self.pointer.exists())
        self.collector.assert_not_called()

    async def test_pipeline_or_timeline_change_during_collection_cannot_publish(self):
        changed_pipeline = {**self.pipeline, "hdrMasteringOn": "1"}
        changed_candidates = copy.deepcopy(self.candidates)
        changed_candidates[0]["timeline_item_id"] = "new-item"
        for boundary in ("pipeline", "timeline"):
            with self.subTest(boundary=boundary):
                self.raw_pipeline.side_effect = [self.pipeline, changed_pipeline] if boundary == "pipeline" else None
                self.live.side_effect = [self.before, (self.before[0], changed_candidates)] if boundary == "timeline" else None
                with self.assertRaisesRegex(ValueError, "changed while"):
                    await self.inspect()
                self.assertFalse(self.pointer.exists())
                self.assertEqual(list(self.job.glob("source-color-inspection-*.json")), [])

    async def test_source_clip_or_media_identity_change_during_collection_cannot_publish(self):
        for mismatch in ("source", "clip", "media"):
            with self.subTest(mismatch=mismatch):
                self.identity_change = None
                def change_during_collection(path, *, native):
                    evidence = self.collect(path, native=native)
                    self.identity_change = mismatch
                    return evidence
                self.collector.side_effect = change_during_collection
                with self.assertRaisesRegex(ValueError, "changed"):
                    await self.inspect()
                self.assertFalse(self.pointer.exists())
                self.assertEqual(list(self.job.glob("source-color-inspection-*.json")), [])

    async def test_native_declaration_change_preserves_previous_published_snapshot(self):
        await self.inspect()
        previous = self.pointer.read_bytes()
        def change_during_collection(path, *, native):
            value = self.collect(path, native=native)
            self.native["media-0"] = {"Input Gamma": "Apple Log"}
            return value
        self.collector.side_effect = change_during_collection
        with self.assertRaisesRegex(ValueError, "changed while"):
            await self.inspect()
        self.assertEqual(self.pointer.read_bytes(), previous)
        self.assertEqual(len(list(self.job.glob("source-color-inspection-*.json"))), 1)

    async def test_snapshot_rechecks_finish_before_receipt_then_pointer_publication(self):
        actual_write = color_job.write_json
        writes = []
        def write(path, value):
            self.assertEqual(self.live.await_count, 2)
            self.assertEqual(self.raw_pipeline.await_count, 2)
            self.assertEqual(self.call.await_count, 6)
            if Path(path) == self.pointer:
                receipt = Path(value["receipt_path"])
                self.assertTrue(receipt.is_file())
                self.assertEqual(hashlib.sha256(receipt.read_bytes()).hexdigest(), value["receipt_sha256"])
                self.assertEqual(len(writes), 1)
            else:
                self.assertFalse(self.pointer.exists())
            writes.append(Path(path))
            return actual_write(path, value)
        with patch.object(color_job, "write_json", side_effect=write):
            await self.inspect()
        self.assertEqual(writes[-1], self.pointer)

    async def test_failed_or_oversize_receipt_never_publishes_pointer(self):
        with patch.object(color_job, "write_json", side_effect=OSError("fixture write failure")):
            with self.assertRaises(OSError): await self.inspect()
        self.assertFalse(self.pointer.exists())
        with patch.object(color_job, "MAX_RECEIPT_BYTES", 4):
            with self.assertRaisesRegex(ValueError, "size limit"): await self.inspect()
        self.assertFalse(self.pointer.exists())

    async def test_receipt_hash_and_plan_binding_tampering_rejected(self):
        await self.inspect()
        saved, path, value = self.stored()
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "binding or status"):
            color_job.inspection_state(self.job, self.sha)
        path.write_bytes(original)
        self.replace_receipt(lambda data: data.update(plan_sha256="f" * 64))
        with self.assertRaisesRegex(ValueError, "binding or status"):
            color_job.inspection_state(self.job, self.sha)

    async def test_runner_rejects_changed_plan_before_opening_resolve(self):
        self.plan_path.write_text(json.dumps({**self.plan, "shots": []}))
        with patch.object(color_job, "_server_from_config", side_effect=AssertionError("must not open Resolve")) as connection:
            with self.assertRaisesRegex(ValueError, "plan changed"):
                await color_job.run_source_color_inspection(self.workspace, str(self.plan_path), self.sha)
        connection.assert_not_called()

    async def test_external_receipt_and_symlink_pointer_or_receipt_rejected(self):
        await self.inspect()
        saved, path, _ = self.stored()
        original_pointer = self.pointer.read_bytes()
        outside = self.workspace / path.name
        outside.write_bytes(path.read_bytes())
        self.pointer.write_text(json.dumps({**saved, "receipt_path": str(outside)}))
        with self.assertRaisesRegex(ValueError, "remain in its job"):
            color_job.inspection_state(self.job, self.sha)
        self.pointer.write_bytes(original_pointer)
        path.unlink(); path.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "regular file"):
            color_job.inspection_state(self.job, self.sha)
        self.pointer.unlink(); self.pointer.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "regular file"):
            color_job.inspection_state(self.job, self.sha)

    async def test_readback_rejects_grade_or_visual_approval_even_with_new_receipt_hash(self):
        await self.inspect()
        saved, path, value = self.stored()
        original_receipt = path.read_bytes()
        original_pointer = self.pointer.read_bytes()
        for key in ("grade_applied", "visual_verified", "cst_mapping_verified"):
            with self.subTest(key=key):
                path.write_bytes(original_receipt); self.pointer.write_bytes(original_pointer)
                self.replace_receipt(lambda data: data.update({key: True}))
                with self.assertRaisesRegex(ValueError, "binding or status"):
                    color_job.inspection_state(self.job, self.sha)
        path.write_bytes(original_receipt); self.pointer.write_bytes(original_pointer)
        state = color_job.inspection_state(self.job, self.sha)
        self.assertNotIn("grade_applied", state)
        self.assertNotIn("visual_verified", state)


if __name__ == "__main__":
    unittest.main()
