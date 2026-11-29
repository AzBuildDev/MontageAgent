"""Synthetic archive recovery; real Resolve acceptance is recorded separately."""
from copy import deepcopy
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile
from xml.etree import ElementTree as ET

from scripts import openmontage_native_history as native
from scripts import montage_history as history
from scripts import openmontage_resolve as resolve
from scripts import macos_app_bridge as bridge
from scripts import openmontage_style as style
from scripts import openmontage_rhythm as rhythm
from tests import test_openmontage_native_history as fixture


class NativeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixture.NativeHistoryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.source = f.job.parent.parent
        self.workspace = self.source / "new workspace"
        self.archive = self.workspace / "migration-history/migration-synthetic"
        self.job_id = f.job.name
        self.original = {"format": "openmontage-resolve-assembly-1", "shots": deepcopy(f.receipt["shots"]),
                         "duration_seconds": 2, "deferred_components": []}
        for index, shot in enumerate(self.original["shots"]):
            shot.update(candidate_id=f"candidate-{index}", source_sha256="synthetic-source", source_in_seconds=2,
                source_out_seconds=3, record_in_seconds=index, record_out_seconds=index + 1)
        self.original["plan_sha256"] = resolve.plan_sha256(self.original)
        f.receipt.update(openmontage_plan_sha256=self.original["plan_sha256"], shots=self.original["shots"],
            working_timeline={"id": "old-working", "name": "Historical Working"},
            source_timeline={"id": "old-empty", "name": "Historical Empty"})
        f.state.update(current={**f.state["current"], "id": "old-working", "name": "Historical Working"},
            audio=[], audio_sources=[])
        f.basis = {key: deepcopy(f.state[key]) for key in ("current", "candidates", "geometry", "audio", "original")}
        with patch.object(native, "read_native_state", new=AsyncMock(return_value=f.state)):
            self.snapshot = await native.capture_native_checkpoint(f.call, f.job, f.receipt,
                self.original["plan_sha256"], f.basis, f.output)
        self.write(f.job / "assembly-plan.json", self.original)
        self.documents = {"asset_manifest": {}, "edit_decisions": {}}
        for name, value in self.documents.items():
            self.write(f.job / (name + ".json"), value)
        self.write(f.job / "final-current.json", {"plan_sha256": self.original["plan_sha256"],
            "native_checkpoint_path": self.snapshot["receipt_path"]})
        shutil.copytree(f.job, self.archive / "work" / self.job_id)
        self.archived_job = self.archive / "work" / self.job_id
        self.plan = deepcopy(self.original)
        for index, shot in enumerate(self.plan["shots"]):
            media = self.workspace / "media" / f"{index}.mov"
            media.parent.mkdir(parents=True, exist_ok=True)
            media.write_bytes(b"synthetic media")
            shot["source_path"] = str(media)
        self.plan["plan_sha256"] = resolve.plan_sha256(self.plan)
        self.new_job = self.workspace / "work/openmontage-app-recovered"
        self.plan_path = self.new_job / "assembly-plan.json"
        self.write(self.plan_path, self.plan)
        self.revision = history.project_revision(self.original, self.documents)
        self.provenance = {"history_path": str(self.archive), "job_id": self.job_id, "revision": self.revision,
            "plan_path": str(self.plan_path), "plan_sha256": self.plan["plan_sha256"], "approvals_transferred": False}
        self.write(self.new_job / "history-recovery.json", self.provenance)
        for name in ("asset_manifest.json", "edit_decisions.json", "checkpoints/assets.json", "checkpoints/edit.json"):
            self.write(self.new_job / name, {})
        self.patch_archive = patch.object(history, "archive_root", return_value=(self.archive, {"source_workspace": str(self.source)}))
        self.patch_archive.start()
        self.addCleanup(self.patch_archive.stop)
        self.calls = []

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def prepare(self):
        return native.prepare_native_recovery(self.workspace, str(self.plan_path), self.plan["plan_sha256"])

    async def test_speed_snapshot_prepares_only_native_recovery_without_old_approval(self):
        snapshot = deepcopy(self.snapshot)
        snapshot['resolve_receipt']['retime_variant'] = {'synthetic': True}
        with patch.object(native, 'archived_checkpoint', return_value=(snapshot, Path(snapshot['receipt_path']))):
            value = self.prepare()
        self.assertFalse(value['approvals_transferred'])
        self.assertTrue(value['requires_fresh_picture_review'])
        self.assertFalse(value['native_state_restored'])
        self.assertEqual(self.calls, [])
        self.assertFalse((self.new_job / 'resolve-receipt.json').exists())

    async def test_prepare_keeps_archive_and_plan_and_never_transfers_approval(self):
        before = {p: p.read_bytes() for p in self.archived_job.rglob("*") if p.is_file()}
        value = self.prepare()
        self.assertEqual(value["status"], "prepared_pending_native_import")
        self.assertFalse(value["native_state_restored"])
        self.assertFalse(value["approvals_transferred"])
        self.assertTrue(value["requires_fresh_picture_review"])
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(json.loads(self.plan_path.read_text()), self.plan)
        self.assertEqual(native.recovery_state(self.new_job, self.plan["plan_sha256"])["native_recovery_status"], value["status"])
        self.assertFalse((self.new_job / "execution-attempt.json").exists())

    async def test_missing_inactive_pool_music_blocks_preparation_before_output_creation(self):
        snapshot = deepcopy(self.snapshot)
        old_music = self.source / 'work/old-music/Soundtrack.wav'
        snapshot['native_state']['retime_media'] = [{'file_path': str(old_music)}, {'file_path': ''}]
        checkpoint_path = self.archived_job / 'final-synthetic/native-checkpoint.json'
        with patch.object(native, 'archived_checkpoint', return_value=(snapshot, checkpoint_path)):
            with self.assertRaisesRegex(native.NativeRecoveryMediaUnavailable, '素材库文件缺失') as error:
                self.prepare()
        self.assertIn(str(old_music), str(error.exception))
        self.assertIn(str(self.archive / old_music.relative_to(self.source)), str(error.exception))
        self.assertFalse(list(self.new_job.glob('native-recovery-*')))
        self.assertFalse((self.new_job / 'execution-attempt.json').exists())
        self.assertEqual(self.calls, [])

    async def test_missing_pool_media_is_actionable_bridge_error_not_internal_failure(self):
        snapshot = deepcopy(self.snapshot)
        old_music = self.source / 'work/old-music/Soundtrack.wav'
        snapshot['native_state']['retime_media'] = [{'file_path': str(old_music)}]
        before = {p: p.read_bytes() for p in self.archived_job.rglob('*') if p.is_file()}
        with (patch.object(native, 'archived_checkpoint', return_value=(snapshot, self.archived_job / 'final-synthetic/native-checkpoint.json')),
              patch.object(bridge, '_command', side_effect=lambda request: self.prepare())):
            result = json.loads(bridge.handle_line(json.dumps({'command': 'recover_openmontage_native_history'})))
        self.assertFalse(result['ok'])
        self.assertEqual(result['error']['code'], 'native_recovery_media_unavailable')
        message = result['error']['message']
        self.assertIn('目标路径', message)
        self.assertIn('保留原文件名', message)
        self.assertIn('不会自动改走基础硬切', message)
        self.assertIn(str(self.archive / old_music.relative_to(self.source)), message)
        self.assertEqual({p: p.read_bytes() for p in before}, before)
        self.assertEqual(self.calls, [])
        self.assertFalse(list(self.new_job.glob('native-recovery-*')))

    async def test_unrelated_internal_failure_keeps_diagnostic_classification(self):
        with patch.object(bridge, '_command', side_effect=RuntimeError('unexpected native error')):
            result = json.loads(bridge.handle_line('{"command":"recover_openmontage_native_history"}'))
        self.assertEqual(result['error'], {'code': 'internal_error', 'message': 'unexpected native error'})

    async def test_recorded_pool_dependency_removed_after_preparation_blocks_all_live_calls(self):
        snapshot = deepcopy(self.snapshot)
        old_music = self.source / 'work/old-music/Soundtrack.wav'
        archived_music = self.archive / old_music.relative_to(self.source)
        archived_music.parent.mkdir(parents=True)
        archived_music.write_bytes(b'synthetic inactive pool dependency')
        snapshot['native_state']['retime_media'] = [{'file_path': str(old_music)}]
        checkpoint_path = self.archived_job / 'final-synthetic/native-checkpoint.json'
        with (patch.object(native, 'archived_checkpoint', return_value=(snapshot, checkpoint_path)),
              patch.object(resolve, 'build_assembly_plan', return_value=self.plan)):
            prepared = self.prepare()
            archived_music.unlink()
            with self.assertRaisesRegex(native.NativeRecoveryMediaUnavailable, '未导入项目'):
                await native.execute_native_recovery(self.call, self.workspace, str(self.plan_path),
                    self.plan['plan_sha256'], prepared['receipt_path'], prepared['preparation_sha256'])
        self.assertEqual(self.calls, [])
        self.assertFalse((self.new_job / 'execution-attempt.json').exists())

    async def test_pool_preflight_keeps_explicit_external_and_already_relocated_paths(self):
        snapshot = deepcopy(self.snapshot)
        relocated = self.plan['shots'][0]['source_path']
        external = self.source / 'approved external/extra.mov'
        external.parent.mkdir()
        external.write_bytes(b'synthetic external dependency')
        snapshot['native_state']['retime_media'] = [
            {'file_path': self.original['shots'][0]['source_path']},
            {'file_path': relocated}, {'file_path': str(external)}]
        mappings = {self.original['shots'][0]['source_path']: relocated, str(external): str(external)}
        native.check_recovery_media_paths(snapshot, mappings, self.archive, self.source)
        self.assertEqual(native.recovery_media_target(relocated, mappings, self.archive, self.source), Path(relocated))
        self.assertEqual(native.recovery_media_target(str(external), mappings, self.archive, self.source), external)

    async def test_pool_preflight_reports_all_missing_paths_and_rejects_directory_targets(self):
        snapshot = deepcopy(self.snapshot)
        directory = self.workspace / 'missing.wav'
        directory.mkdir()
        snapshot['native_state']['retime_media'] = [{'file_path': '/old/missing.wav'}, {'file_path': '/old/second.wav'}]
        with self.assertRaisesRegex(ValueError, '未导入项目') as error:
            native.check_recovery_media_paths(snapshot, {'/old/missing.wav': str(directory)}, self.archive, self.source)
        self.assertIn('/old/missing.wav', str(error.exception))
        self.assertIn('/old/second.wav', str(error.exception))

    async def test_normal_assembly_cannot_consume_native_preparation_or_intent(self):
        params = {"workspace_root": str(self.workspace), "plan_path": str(self.plan_path),
                  "plan_sha256": self.plan["plan_sha256"]}
        for name in ("native-recovery-current.json", "native-recovery-intent.json"):
            with self.subTest(name=name), patch.object(resolve, "execute_assembly_plan", new_callable=AsyncMock) as execute:
                self.write(self.new_job / name, {})
                with self.assertRaisesRegex(bridge.BlueprintError, "旧 MCP 已停用"):
                    bridge._execute_openmontage_edit_command(params, self.workspace)
                execute.assert_not_called()
                (self.new_job / name).unlink()
        self.assertFalse((self.new_job / "execution-attempt.json").exists())

    async def test_official_default_rejects_unmigrated_native_history_before_preparation(self):
        provenance={k:v for k,v in self.provenance.items() if k not in {'plan_path','plan_sha256'}}
        params={'workspace_root':str(self.workspace),'job_id':self.job_id,'revision':self.revision}
        before={p:p.read_bytes() for p in self.archived_job.rglob('*') if p.is_file()}
        jobs_before=set((self.workspace/'work').glob('openmontage-app-*'))
        with patch.object(history,'recovery_packet',return_value=(({}, {}, {}, {}),None,None,provenance)), \
             patch.object(resolve,'build_assembly_plan',return_value=self.plan), \
             patch.object(native,'prepare_native_recovery',side_effect=AssertionError('legacy preparation invoked')) as prepare:
            response=json.loads(bridge.handle_line(json.dumps({'command':'recover_openmontage_native_history','params':params})))
        self.assertFalse(response['ok']);self.assertEqual(response['error']['code'],'bridge_error')
        self.assertIn('尚未迁移',response['error']['message']);prepare.assert_not_called()
        self.assertEqual(set((self.workspace/'work').glob('openmontage-app-*')),jobs_before)
        self.assertEqual({p:p.read_bytes() for p in before},before)

    async def test_native_commands_have_closed_arguments_and_separate_execution(self):
        value = self.prepare()
        params = {"workspace_root": str(self.workspace), "plan_path": str(self.plan_path),
            "plan_sha256": self.plan["plan_sha256"], "preparation_path": value["receipt_path"],
            "preparation_sha256": value["preparation_sha256"]}
        with patch.object(native, "run_native_recovery", new_callable=AsyncMock, return_value={"synthetic": True}) as execute:
            self.assertEqual(bridge._command({"command": "execute_openmontage_native_recovery", "params": params}), {"synthetic": True})
            execute.assert_awaited_once_with(self.workspace, str(self.plan_path), self.plan["plan_sha256"],
                                            value["receipt_path"], value["preparation_sha256"])
            for changed in ({**params, "force": True}, {k: v for k, v in params.items() if k != "preparation_sha256"}):
                with self.assertRaisesRegex(bridge.BlueprintError, "exact plan and preparation"):
                    bridge._command({"command": "execute_openmontage_native_recovery", "params": changed})
            self.assertEqual(execute.await_count, 1)



    async def test_archived_style_pairs_bind_only_to_fresh_matching_capture(self):
        original_job = self.source / "work" / self.job_id
        rows = []
        for index in range(2):
            old_path = original_job / f"before-{index}.png"
            archived_path = self.archived_job / old_path.name
            archived_path.write_bytes(b"synthetic frame fixture, not visual evidence")
            rows.append({"path": str(old_path), "cut_index": index + 1, "record_frame": 100 + index * 24})
        reference_path = self.source / "reference.png"
        (self.archive / "reference.png").write_bytes(b"synthetic reference fixture")
        checkpoint = deepcopy(self.snapshot)
        checkpoint["resolve_receipt"]["style_variant"] = {"framing_policy": "uniform_16_9"}
        operation = {"styled_job_id": self.job_id, "plan_sha256": self.original["plan_sha256"],
            "status": "styled_variant_pending_review", "review_geometry": checkpoint["native_state"]["geometry"],
            "before_frames": rows, "pairs": [{"cut_index": i + 1, "reference": str(reference_path)} for i in range(2)],
            "skipped": [], "applied": [{"cut_index": 1}], "applied_layouts": []}
        self.write(self.archived_job / "style-variant-operation.json", operation)
        basis = native.archived_style_basis(self.archived_job, self.archive, self.source, checkpoint)
        self.assertFalse(basis["approvals_transferred"])
        receipt = {"style_variant": {}, "native_recovery": {"style_comparison_basis": basis}}
        receipt["style_variant"]["framing_policy"] = "uniform_16_9"
        self.assertEqual(style.comparison_state(self.new_job, receipt, self.plan["plan_sha256"]), {"style_comparison_frames": []})
        frames = []
        for index, old in enumerate(rows):
            image = self.new_job / f"fresh-{index}.png"
            image.write_bytes(b"new synthetic frame")
            frames.append({**old, "path": str(image)})
        capture = {"job_id": self.new_job.name, "plan_sha256": self.plan["plan_sha256"],
            "frames": frames, "review_geometry": basis["geometry"]}
        self.write(self.new_job / "preview-current.json", capture)
        compared = style.comparison_state(self.new_job, receipt, self.plan["plan_sha256"])["style_comparison_frames"]
        self.assertEqual([row["path"] for row in compared], [row["path"] for row in frames])
        self.assertTrue(all(Path(row["before_path"]).is_relative_to(self.archive) for row in compared))
        self.assertEqual([row["applied"] for row in compared], [True, False])
        capture["frames"][0]["record_frame"] += 1
        self.write(self.new_job / "preview-current.json", capture)
        with self.assertRaisesRegex(ValueError, "时间不一致"):
            style.comparison_state(self.new_job, receipt, self.plan["plan_sha256"])
        (self.archive / "reference.png").unlink()
        with self.assertRaisesRegex(ValueError, "图片缺失"):
            native.archived_style_basis(self.archived_job, self.archive, self.source, checkpoint)

    async def test_rhythm_provenance_keeps_original_request_and_blocks_late_change_before_live_call(self):
        marker = {"job_id": self.job_id, "plan_sha256": self.original["plan_sha256"], "source_job_id": "original-rhythm",
            "method": "estimated_beat_events_on_nominal_frame_grid", "changes": [],
            "music_request": {"source_path": "/original/music.mp3", "offset_seconds": 4}}
        self.write(self.archived_job / "beat-rhythm.json", marker)
        self.write(self.archived_job / "beat-analysis.json", {"events": [{"time_seconds": 1}]})
        prepared = self.prepare()
        self.assertEqual(prepared["rhythm"]["beat-rhythm.json"]["music_request"], marker["music_request"])
        self.write(self.archived_job / "beat-analysis.json", {"events": [{"time_seconds": 2}]})
        with self.assertRaisesRegex(ValueError, "历史节奏或风格对照"):
            await native.execute_native_recovery(self.call, self.workspace, str(self.plan_path), self.plan["plan_sha256"],
                prepared["receipt_path"], prepared["preparation_sha256"])
        self.assertEqual(self.calls, [])

    async def test_old_pre_music_backup_cannot_substitute_for_checkpoint(self):
        self.write(self.archived_job / "final-current.json", {"plan_sha256": self.original["plan_sha256"],
            "native_checkpoint_path": str(self.fixture.job / "BeforeMusic.drp")})
        with self.assertRaisesRegex(ValueError, "最终导出"):
            self.prepare()

    async def test_changed_story_or_source_range_rejected(self):
        self.plan["shots"][0]["source_in_seconds"] = 3
        self.plan["plan_sha256"] = resolve.plan_sha256(self.plan)
        self.write(self.plan_path, self.plan)
        self.provenance["plan_sha256"] = self.plan["plan_sha256"]
        self.write(self.new_job / "history-recovery.json", self.provenance)
        with self.assertRaisesRegex(ValueError, "源范围或时序"):
            self.prepare()

    async def test_changed_archive_revision_and_missing_material_rejected(self):
        self.write(self.archived_job / "asset_manifest.json", {"changed": True})
        with self.assertRaisesRegex(ValueError, "准备后已改变"):
            self.prepare()
        self.write(self.archived_job / "asset_manifest.json", {})
        Path(self.plan["shots"][0]["source_path"]).unlink()
        with self.assertRaisesRegex(native.NativeRecoveryMediaUnavailable, "素材库文件缺失"):
            self.prepare()

    async def test_changed_export_or_old_snapshot_status_rejected(self):
        path = self.archived_job / "final-synthetic/native-checkpoint.json"
        value = json.loads(path.read_text())
        value["status"] = "failed_requires_inspection"
        self.write(path, value)
        with self.assertRaisesRegex(ValueError, "尚未通过验证"):
            self.prepare()
        self.write(path, self.snapshot)
        (path.parent / "NativeProject.drp").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "文件已改变"):
            self.prepare()

    async def test_preparation_changed_after_confirmation_stops_before_resolve(self):
        value = self.prepare()
        edited = {**value, "material_paths": {"unexpected": "/other.mov"}}
        self.write(Path(value["receipt_path"]), edited)
        self.write(self.new_job / "native-recovery-current.json", edited)
        with self.assertRaisesRegex(ValueError, "确认后改变"):
            await native.execute_native_recovery(self.call, self.workspace, str(self.plan_path), self.plan["plan_sha256"],
                value["receipt_path"], value["preparation_sha256"])
        self.assertEqual(self.calls, [])

    async def call(self, tool, action, params=None):
        self.calls.append((tool, action, params))
        if action == "launch": return {"success": True}
        if action == "probe_project_lifecycle": return {"current_project": {"name": "Existing"}, "projects": ["Existing"]}
        if action == "get_current": return {"id": "existing-project", "name": "Existing"}
        if action == "is_rendering": return {"rendering": False}
        if action == "save": return {"success": True}
        if action == "import_project": raise TimeoutError("synthetic import response lost")
        raise AssertionError("unexpected action " + action)

    async def test_lost_import_is_retained_and_cannot_be_replayed(self):
        value = self.prepare()
        with patch.object(resolve, "build_assembly_plan", return_value=self.plan):
            with self.assertRaisesRegex(TimeoutError, "response lost"):
                await native.execute_native_recovery(self.call, self.workspace, str(self.plan_path), self.plan["plan_sha256"],
                    value["receipt_path"], value["preparation_sha256"])
            self.assertEqual(native.recovery_state(self.new_job, self.plan["plan_sha256"])["native_recovery_status"], "execution_failed_requires_inspection")
            with self.assertRaises(ValueError):
                await native.execute_native_recovery(self.call, self.workspace, str(self.plan_path), self.plan["plan_sha256"],
                    value["receipt_path"], value["preparation_sha256"])
        self.assertEqual(sum(action == "import_project" for _, action, _ in self.calls), 1)
        self.assertFalse(any(action in {"duplicate", "delete", "append_to_timeline"} for _, action, _ in self.calls))
        self.assertFalse((self.new_job / "resolve-receipt.json").exists())


class NativeGradeVersionRecoveryTests(unittest.TestCase):
    def test_only_machine_local_cache_expansion_is_not_an_edit_setting_change(self):
        settings = {"perfCacheClipsLocation": "", "timelineFrameRate": "24", "colorSpaceOutput": "Rec.709"}
        expanded = {**settings, "perfCacheClipsLocation": "/local/CacheClip"}
        self.assertEqual(native.native_edit_settings(settings), native.native_edit_settings(expanded))
        for key in ("timelineFrameRate", "colorSpaceOutput", "perfProxyMediaLocation"):
            with self.subTest(key=key):
                self.assertNotEqual(native.native_edit_settings(settings), native.native_edit_settings({**expanded, key: "changed"}))
    def versions(self, prefix="old", active=1):
        return native._parse_sequence(f'''<Sequence><pLmVerTable><ListMgt::LmVersionTable DbId="{prefix}-table">
            <pActive>{prefix}-{active}</pActive><pRemoteTable>{prefix}-remote</pRemoteTable><DbSavedTime>{prefix}-time</DbSavedTime>
            <Locals><Element><ListMgt::LmVersion DbId="{prefix}-1"><Name>Balanced</Name><Body>opaque-A</Body><VerType>0</VerType></ListMgt::LmVersion></Element>
            <Element><ListMgt::LmVersion DbId="{prefix}-2"><Name>Look</Name><Body>opaque-B</Body><VerType>0</VerType></ListMgt::LmVersion></Element></Locals>
            </ListMgt::LmVersionTable></pLmVerTable><EffectFiltersBA>opaque-effect</EffectFiltersBA><Radiometry>opaque-radiometry</Radiometry></Sequence>'''.encode())

    def test_regenerated_ids_and_save_time_equal_without_mutating_archive(self):
        old = self.versions()
        before = ET.tostring(old)
        self.assertEqual(native.recovered_parameter_content(old), native.recovered_parameter_content(self.versions("new")))
        self.assertEqual(ET.tostring(old), before)

    def test_different_active_version_is_not_an_identity_only_change(self):
        self.assertNotEqual(native.recovered_parameter_content(self.versions(active=1)),
                            native.recovered_parameter_content(self.versions("new", active=2)))

    def test_grade_body_version_type_order_and_effects_remain_exact(self):
        old = native.recovered_parameter_content(self.versions())
        for tag in ("Body", "Name", "VerType", "EffectFiltersBA", "Radiometry"):
            with self.subTest(tag=tag):
                changed = self.versions("new")
                changed.find(".//" + tag).text = "changed"
                self.assertNotEqual(old, native.recovered_parameter_content(changed))
        changed = self.versions("new")
        locals = changed.find(".//Locals")
        locals[:] = list(reversed(list(locals)))
        self.assertNotEqual(old, native.recovered_parameter_content(changed))

    def test_missing_active_binding_and_duplicate_identity_rejected(self):
        for kind in ("missing", "duplicate"):
            with self.subTest(kind=kind):
                changed = self.versions()
                if kind == "missing": changed.find(".//pActive").text = "unknown"
                else: list(changed.iter("ListMgt::LmVersion"))[1].attrib["DbId"] = "old-1"
                with self.assertRaises(ValueError): native.recovered_parameter_content(changed)
