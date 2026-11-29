from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts.native_video_retrieval_v2 import sha256_file
from scripts.direct_v2_resolve import (DirectResolveError, execute_shots, initialize_new_dolby_project,
                                       initialize_new_sdr_project, native_ranges_from_structure,
                                       previous_resolve_context)
from scripts.openmontage_resolve import (
    OpenMontageResolveError, build_assembly_plan, execute_assembly_plan,
)


class OpenMontageResolveTests(unittest.TestCase):
    def test_native_source_snapshot_keeps_sdk_end_and_cross_checks_timeline_identity(self) -> None:
        early = {"timeline_item_id": "clip-a", "start": 100, "end": 160, "source_start": 12,
                 "source_end": 72, "native_source_end": 132, "right_offset": 12}
        late = {"timeline_item_id": "clip-b", "start": 160, "end": 190, "source_start": 1,
                "source_end": 31, "native_source_end": 29, "right_offset": 0}
        structure = {"tracks": {"video": {"tracks": [{"track_index": 1, "items": [late, early]}]}}}
        items = [{"id": "clip-a", "start": 100, "end": 160}, {"id": "clip-b", "start": 160, "end": 190}]
        self.assertEqual(native_ranges_from_structure(structure, items), [
            {"timeline_item_id": "clip-a", "source_start": 12, "source_end": 132, "right_offset": 12},
            {"timeline_item_id": "clip-b", "source_start": 1, "source_end": 29, "right_offset": 0},
        ])
        with self.assertRaisesRegex(DirectResolveError, "identity or range"):
            native_ranges_from_structure(structure, [items[0], {**items[1], "end": 191}])
        late.pop("native_source_end")
        with self.assertRaisesRegex(DirectResolveError, "lacks exact native source frames"):
            native_ranges_from_structure(structure, items)

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        media = self.root / "media"
        media.mkdir()
        self.source = media / "clip.mp4"
        self.source.write_bytes(b"source video")
        self.source_sha = sha256_file(self.source)
        self.database = self.root / "semantic-index.sqlite"
        self.database.write_bytes(b"fixture database")
        self.database_sha = sha256_file(self.database)
        self.pointer = self.root / "active.json"
        self.pointer.write_text(json.dumps({
            "database_path": str(self.database),
            "database_sha256": self.database_sha,
        }), encoding="utf-8")
        self.manifest = {
            "version": "1.0", "assets": [{
                "id": "asset-1", "scene_id": "scene-1", "type": "video",
                "source_tool": "personal_footage_search", "path": str(self.source),
                "source_sha256": self.source_sha,
                "retrieval_candidate_id": "clip-id:attempt-id:0",
                "source_in_seconds": 1.0, "source_out_seconds": 5.0,
                "retrieval_evidence": {
                    "database_sha256": self.database_sha,
                    "frame_review_status": "verified",
                    "frame_evidence": [{"path": "review-frame.jpg"}],
                    "editing_authorized": False,
                    "conflicts": [{"conflict_index": 0, "kind": "soft", "field": "weather", "detail": "rain vs mist"}],
                    "human_resolution_note": "Reviewer saw mist, not rain",
                },
            }],
        }
        self.edit = {
            "version": "1.0", "renderer_family": "documentary-montage",
            "render_runtime": "resolve", "cuts": [{
                "id": "cut-1", "source": "asset-1", "in_seconds": 1.5,
                "out_seconds": 4.5, "reason": "opening shot",
            }],
        }
        self.checkpoint = {
            "pipeline_type": "documentary-montage", "stage": "assets",
            "status": "completed", "human_approved": True,
            "project_id": "test-project",
            "artifacts": {"asset_manifest": self.manifest},
        }
        self.edit_checkpoint = {
            "pipeline_type": "documentary-montage", "stage": "edit",
            "status": "completed", "human_approved": True,
            "project_id": "test-project",
            "artifacts": {"edit_decisions": self.edit},
        }
        self.inventory = {"clips": [{
            "clip_id": "clip-id", "attempt_id": "attempt-id",
            "relative_path": "clip.mp4", "source_sha256": self.source_sha,
            "segments": [{
                "segment_index": 0, "start_seconds": 1.0,
                "end_seconds": 5.0,
            }],
        }]}
        self.validation = {"production_ready": True, "database_sha256": self.database_sha}

    def build(self, manifest=None, edit=None, checkpoint=None, edit_checkpoint=None):
        selected_edit = edit if edit is not None else self.edit
        selected_edit_checkpoint = edit_checkpoint or {
            **self.edit_checkpoint, "artifacts": {"edit_decisions": selected_edit},
        }
        with (
            patch("scripts.openmontage_resolve.validate_retrieval_v2_database_readonly",
                  return_value=self.validation),
            patch("scripts.openmontage_resolve.build_material_inventory",
                  return_value=self.inventory),
            patch("scripts.openmontage_resolve._current_conflicts",
                  return_value=self.manifest["assets"][0]["retrieval_evidence"]["conflicts"]),
        ):
            return build_assembly_plan(
                manifest if manifest is not None else self.manifest,
                selected_edit,
                checkpoint if checkpoint is not None else self.checkpoint,
                selected_edit_checkpoint,
                self.pointer,
            )

    def test_plan_binds_current_segment_and_requires_approval(self) -> None:
        plan = self.build()
        self.assertEqual(plan["shots"][0]["candidate_id"], "clip-id:attempt-id:0")
        self.assertEqual(plan["shots"][0]["record_out_seconds"], 3.0)
        self.assertFalse(plan["editing_authorized"])
        self.assertTrue(plan["human_confirmation_required"])
        waiting = copy.deepcopy(self.checkpoint)
        waiting["status"] = "awaiting_human"
        waiting["human_approved"] = False
        with self.assertRaisesRegex(OpenMontageResolveError, "human-approved"):
            self.build(checkpoint=waiting)
        waiting_edit = copy.deepcopy(self.edit_checkpoint)
        waiting_edit["human_approved"] = False
        with self.assertRaisesRegex(OpenMontageResolveError, "edit checkpoint"):
            self.build(edit_checkpoint=waiting_edit)

    def test_rejects_unreviewed_conflict_and_defers_audio(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        manifest["assets"][0]["retrieval_evidence"]["human_resolution_note"] = ""
        checkpoint = copy.deepcopy(self.checkpoint)
        checkpoint["artifacts"]["asset_manifest"] = manifest
        with self.assertRaisesRegex(OpenMontageResolveError, "unresolved model conflicts"):
            self.build(manifest=manifest, checkpoint=checkpoint)
        edit = copy.deepcopy(self.edit)
        edit["audio"] = {"music": {"asset_id": "music-1"}}
        edit["end_tag"] = {"offset_seconds": 2.0}
        plan = self.build(edit=edit)
        self.assertEqual(plan["deferred_components"], ["audio", "end_tag"])
        self.assertNotEqual(plan["edit_decisions_sha256"], self.build()["edit_decisions_sha256"])

    def test_rejects_rewritten_conflict_detail(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        manifest["assets"][0]["retrieval_evidence"]["conflicts"][0]["detail"] = "no disagreement"
        checkpoint = copy.deepcopy(self.checkpoint)
        checkpoint["artifacts"]["asset_manifest"] = manifest
        with self.assertRaisesRegex(OpenMontageResolveError, "conflict detail differs"):
            self.build(manifest=manifest, checkpoint=checkpoint)

    def test_disabled_optional_components_are_not_pending_requirements(self) -> None:
        edit = copy.deepcopy(self.edit)
        edit["subtitles"] = {"enabled": False}
        edit["end_tag"] = {"enabled": False}
        self.assertEqual(self.build(edit=edit)["deferred_components"], [])
        edit["subtitles"]["enabled"] = True
        self.assertEqual(self.build(edit=edit)["deferred_components"], ["subtitles"])

    def test_development_policy_accepts_semantics_without_fabricating_approval(self) -> None:
        manifest = copy.deepcopy(self.manifest)
        evidence = manifest["assets"][0]["retrieval_evidence"]
        evidence["human_resolution_note"] = ""
        evidence["frame_review_status"] = "not_rechecked"
        evidence["frame_evidence"] = []
        checkpoint = copy.deepcopy(self.checkpoint)
        checkpoint.update(status="awaiting_human", human_approved=False)
        checkpoint["artifacts"]["asset_manifest"] = manifest
        edit_checkpoint = copy.deepcopy(self.edit_checkpoint)
        edit_checkpoint.update(status="awaiting_human", human_approved=False)
        policy = {"format": "mac-semantic-acceptance-1",
                  "mode": "accept_existing_prefer_qwen4b", "authorization_note": "user development policy"}
        selection = {"status": "accepted_existing_qwen4b_unavailable", "selected_model": None}
        with (patch("scripts.openmontage_resolve.validate_retrieval_v2_database_readonly", return_value=self.validation),
              patch("scripts.openmontage_resolve.build_material_inventory", return_value=self.inventory),
              patch("scripts.openmontage_resolve._current_conflicts", return_value=evidence["conflicts"]),
              patch("scripts.openmontage_resolve.segment_semantics", return_value=selection)):
            plan = build_assembly_plan(manifest, self.edit, checkpoint, edit_checkpoint,
                                       self.pointer, semantic_policy=policy)
        self.assertFalse(plan["semantic_confirmation_required"])
        self.assertTrue(plan["human_confirmation_required"])
        self.assertFalse(plan["editing_authorized"])
        self.assertEqual(plan["shots"][0]["original_conflicts"], evidence["conflicts"])
        self.assertFalse(checkpoint["human_approved"])
        self.assertEqual(evidence["human_resolution_note"], "")

    def test_rejects_source_change_or_out_of_segment_cut(self) -> None:
        edit = copy.deepcopy(self.edit)
        edit["cuts"][0]["out_seconds"] = 6.0
        with self.assertRaisesRegex(OpenMontageResolveError, "beyond its reviewed"):
            self.build(edit=edit)
        self.source.write_bytes(b"changed media")
        with self.assertRaisesRegex(OpenMontageResolveError, "source media changed"):
            self.build()


class OpenMontageResolveExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_official_finishing_fields_are_rebuilt_from_brief_before_native_execution(self):
        from scripts.macos_app_bridge import _openmontage_finishing_intent, _openmontage_finishing_evidence
        from scripts.openmontage_resolve import plan_sha256
        from scripts.resolve_production_backend import OfficialProductionBackend
        from scripts.resolve_task_backend import OFFICIAL
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        shot = {'semantic_selection': {'source': 'local_verified', 'summary': '行人穿过雪中的街道'},
                'source_in_seconds': 0, 'source_out_seconds': 1}
        base = {'shots': [shot], 'deferred_components': [], 'edit_decisions_sha256': 'fixture'}
        brief = {'metadata': {'montage_finishing': {'film_type': '雪夜人物', 'evidence_cuts': [1],
            'creative_direction': '保留环境光', 'delivery': 'sdr'}}}
        intent = _openmontage_finishing_intent({'brief': brief}, 1)
        plan = {**base, 'resolve_backend': OFFICIAL, 'finishing_intent': intent,
                'finishing_evidence': _openmontage_finishing_evidence(base, intent)}
        plan['plan_sha256'] = plan_sha256(plan)
        options = dict(approved_plan_sha256=plan['plan_sha256'], asset_manifest={}, edit_decisions={},
                       assets_checkpoint={}, edit_checkpoint={}, pointer_path=root/'active.json',
                       config_path=root/'.claude/montage-mcp.json', project_name='fixture', output_root=root)
        changed_brief = copy.deepcopy(brief)
        changed_brief['metadata']['montage_finishing']['creative_direction'] = '另一个明确风格'
        with patch('scripts.openmontage_resolve.build_assembly_plan', return_value=base), \
             patch('scripts.resolve_task_backend.task_backend', return_value={'backend':OFFICIAL}), \
             patch('scripts.resolve_internal_transport.native_business_call', return_value=Mock(spec=OfficialProductionBackend)), \
             patch('scripts.direct_v2_resolve.execute_shots', new_callable=AsyncMock, return_value={}) as execute:
            for invalid in (None, changed_brief):
                with self.subTest(invalid=invalid), self.assertRaises(OpenMontageResolveError):
                    await execute_assembly_plan(plan, finishing_brief=invalid, **options)
            execute.assert_not_awaited()
            await execute_assembly_plan(plan, finishing_brief=brief, **options)
            execute.assert_awaited_once()

    async def test_new_project_sdr_initialization_is_exact_and_read_back(self) -> None:
        project = {"id": "new-id", "name": "_mcp_New"}
        before = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 (Scene)",
                  "colorSpaceOutput": "Rec.709 (Scene)", "separateColorSpaceAndGamma": "0",
                  "isAutoColorManage": "0", "hdrMasteringOn": "0", "hdrDolbyControlsOn": "0",
                  "hdr10PlusControlsOn": "0", "colorSpaceTimelineGamma": "", "colorSpaceOutputGamma": ""}
        after = {**before, "colorSpaceTimeline": "Rec.709 Gamma 2.4", "colorSpaceOutput": "Rec.709 Gamma 2.4"}
        call = AsyncMock(side_effect=[project, {"timelines": []}, {"clips": []},
            {"settings": before}, project, {"timelines": []}, {"clips": []},
            {"success": True}, {"settings": after}, project])
        result = await initialize_new_sdr_project(call, project)
        self.assertEqual(result["readback"], after)
        self.assertEqual(call.await_args_list[7].args, ("project_manager", "safe_set_project_settings",
            {"settings": {"colorSpaceTimeline": "Rec.709 Gamma 2.4", "colorSpaceOutput": "Rec.709 Gamma 2.4"},
             "restore": False, "expected_project_id": "new-id", "require_empty_project": True}))

    async def test_dolby_setup_roundtrips_values_in_verified_native_order(self):
        from scripts.resolve_official_actions import HDR_PROBE_SETTINGS
        project = {"id": "new-id", "name": "_mcp_OpenMontage_fixture"}
        settings = {}
        writes = []

        async def call(_tool, action, params=None):
            if action == "list":
                return {"timelines": []}
            if action == "phase18a_inventory_snapshot":
                return {"clips": []}
            if action == "project_settings_snapshot":
                return {"settings": dict(settings), "project": project}
            self.assertEqual(action, "safe_set_project_settings")
            self.assertTrue(params["require_empty_project"])
            self.assertEqual(params["expected_project_id"], project["id"])
            key, value = next(iter(params["settings"].items()))
            if key == "hdrDolbyVersion":
                self.assertEqual(settings["hdrDolbyControlsOn"], "1")
            writes.append(key)
            settings[key] = value
            return {"success": True, "results": {key: {"readback": value}}}

        setup = await initialize_new_dolby_project(call, project)
        self.assertEqual(writes, list(HDR_PROBE_SETTINGS))
        self.assertEqual(setup["readback"], HDR_PROBE_SETTINGS)
        self.assertFalse(setup["input_mapping_verified"])
        self.assertFalse(setup["grade_applied"])

    async def test_sdr_initialization_rejects_nonempty_or_wrong_project_before_write(self) -> None:
        project = {"id": "new-id", "name": "_mcp_New"}
        for events in ([{"id": "other", "name": "_mcp_New"}],
                       [project, {"timelines": [{"id": "existing"}]}],
                       [project, {"timelines": []}, {"clips": [{"id": "existing"}]}]):
            with self.subTest(events=events):
                call = AsyncMock(side_effect=events)
                with self.assertRaisesRegex(DirectResolveError, "exact new empty"):
                    await initialize_new_sdr_project(call, project)
                self.assertFalse(any(c.args[1] == "safe_set_project_settings" for c in call.await_args_list))

    async def test_sdr_initialization_rejects_success_without_readback_and_project_switch(self) -> None:
        project = {"id": "new-id", "name": "_mcp_New"}
        correct = {"colorScienceMode": "davinciYRGB", "colorSpaceTimeline": "Rec.709 Gamma 2.4",
            "colorSpaceOutput": "Rec.709 Gamma 2.4", "separateColorSpaceAndGamma": "0",
            "isAutoColorManage": "0", "hdrMasteringOn": "0", "hdrDolbyControlsOn": "0", "hdr10PlusControlsOn": "0"}
        for readback, last in (({**correct, "colorSpaceOutput": "Rec.709 (Scene)"}, project),
                               (correct, {"id": "other", "name": "_mcp_New"}),
                               ({**correct, "colorSpaceTimelineGamma": "ST2084"}, project)):
            call = AsyncMock(side_effect=[project, {"timelines": []}, {"clips": []},
                {"settings": {}}, project, {"timelines": []}, {"clips": []},
                {"success": True}, {"settings": readback}, last])
            with self.assertRaisesRegex(DirectResolveError, "exact native readback"):
                await initialize_new_sdr_project(call, project)

    async def test_project_switch_during_settings_probe_is_rejected_before_write(self) -> None:
        project = {"id": "new-id", "name": "_mcp_New"}
        call = AsyncMock(side_effect=[project, {"timelines": []}, {"clips": []},
            {"settings": {}}, {"id": "user-id", "name": "User project"}])
        with self.assertRaisesRegex(DirectResolveError, "before SDR settings write"):
            await initialize_new_sdr_project(call, project)
        self.assertFalse(any(c.args[1] == "safe_set_project_settings" for c in call.await_args_list))

    async def test_new_edit_context_accepts_empty_project_without_querying_missing_timeline(self) -> None:
        project = {"name": "Untitled Project", "id": "empty-project"}
        call = AsyncMock(side_effect=[{"current_project": project, "projects": ["Existing"]},
            project, {"timelines": []}])
        self.assertEqual(await previous_resolve_context(call), (project, None, {"projects": ["Existing"]}))
        self.assertEqual([args.args for args in call.await_args_list], [
            ("project_manager", "probe_project_lifecycle"), ("project_manager", "get_current"), ("timeline", "list")])

    async def test_new_edit_context_accepts_no_project_and_preserves_existing_timeline_identity(self) -> None:
        call = AsyncMock(return_value={"current_project": None, "projects": ["User project"]})
        self.assertEqual(await previous_resolve_context(call), (None, None, {"projects": ["User project"]}))
        self.assertEqual(call.await_count, 1)
        project = {"name": "User project", "id": "old-project"}
        timeline = {"id": "original", "name": "User timeline"}
        call = AsyncMock(side_effect=[{"current_project": project, "projects": ["User project"]},
            project, {"timelines": [timeline]}, timeline])
        self.assertEqual(await previous_resolve_context(call), (project, timeline, {"projects": ["User project"]}))

    async def test_context_probe_failure_is_not_treated_as_an_empty_project(self) -> None:
        call = AsyncMock(side_effect=DirectResolveError("connection failed"))
        with self.assertRaisesRegex(DirectResolveError, "connection failed"):
            await previous_resolve_context(call)
        self.assertEqual(call.await_count, 1)

    async def test_existing_drp_is_rejected_before_resolve_connection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            (output / "_mcp_OpenMontage_Test.drp").write_bytes(b"user project")
            with self.assertRaisesRegex(DirectResolveError, "already exists"):
                await execute_shots(
                    [{"source_path": "/unused.mp4"}],
                    config_path=output / "missing-config.json",
                    project_name="_mcp_OpenMontage_Test", output_root=output,
                    source_timeline_name="Source", work_timeline_name="Work",
                )

    async def test_approved_plan_replay_calls_duplicate_assembly(self) -> None:
        fixture = OpenMontageResolveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        plan = fixture.build()
        output = fixture.root / "output"
        output.mkdir()
        receipt = {"status": "assembled_pending_human_confirmation", "timeline_items": [{}]}
        with (
            patch("scripts.openmontage_resolve.validate_retrieval_v2_database_readonly",
                  return_value=fixture.validation),
            patch("scripts.openmontage_resolve.build_material_inventory",
                  return_value=fixture.inventory),
            patch("scripts.openmontage_resolve._current_conflicts",
                  return_value=fixture.manifest["assets"][0]["retrieval_evidence"]["conflicts"]),
            patch("scripts.direct_v2_resolve.execute_shots", new_callable=AsyncMock,
                  return_value=receipt) as assemble,
        ):
            result = await execute_assembly_plan(
                plan, approved_plan_sha256=plan["plan_sha256"],
                asset_manifest=fixture.manifest, edit_decisions=fixture.edit,
                assets_checkpoint=fixture.checkpoint,
                edit_checkpoint=fixture.edit_checkpoint,
                pointer_path=fixture.pointer,
                config_path=fixture.root / "mcp.json", project_name="_mcp_OpenMontage_Test",
                output_root=output,
            )
        self.assertEqual(result["status"], "assembled_pending_audio_render")
        self.assertEqual(assemble.await_count, 1)
        self.assertEqual(assemble.await_args.kwargs["work_timeline_name"], "OpenMontage Assembly")
        self.assertTrue(assemble.await_args.kwargs["initialize_sdr_pipeline"])
        self.assertTrue((output / "resolve-receipt.json").is_file())

    async def test_wrong_hash_never_calls_resolve(self) -> None:
        fixture = OpenMontageResolveTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        plan = fixture.build()
        with patch("scripts.direct_v2_resolve.execute_shots", new_callable=AsyncMock) as assemble:
            with self.assertRaisesRegex(OpenMontageResolveError, "approved plan SHA"):
                await execute_assembly_plan(
                    plan, approved_plan_sha256="0" * 64,
                    asset_manifest=fixture.manifest, edit_decisions=fixture.edit,
                    assets_checkpoint=fixture.checkpoint,
                    edit_checkpoint=fixture.edit_checkpoint,
                    pointer_path=fixture.pointer,
                    config_path=fixture.root / "mcp.json", project_name="_mcp_OpenMontage_Test",
                    output_root=fixture.root,
                )
        assemble.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
