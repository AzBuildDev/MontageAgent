import copy
import json
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scripts import macos_app_bridge as bridge, openmontage_local_index as local
from scripts.openmontage_resolve import build_assembly_plan, execute_assembly_plan, plan_sha256
from tests import test_local_semantic_app_integration as fixtures


class LocalOpenMontageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.fixture = fixtures.LocalSemanticAppIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        with sqlite3.connect(f.database) as c:
            c.execute("CREATE TABLE frame_observations(shot_id TEXT,frame_index INTEGER,time_seconds REAL,review_path TEXT,image_sha256 TEXT)")
            for clip in ("light", "phone", "bad"):
                frame = f.media / (clip + "-review.png")
                frame.write_bytes((clip + "-review-evidence").encode())
                c.execute("INSERT INTO frame_observations VALUES(?,?,?,?,?)", (clip + ":shot-0001", 1, 2.0, str(frame), f._sha(frame)))
        f._write_contract()
        self.workspace = f.workspace.resolve()
        installed = f._install_local_index()
        self.pointer = self.workspace / "semantic_databases/local-semantic-active.json"
        self.binding = {"database_sha256": installed["database_sha256"],
                        "contract_sha256": installed["contract_sha256"], "media_root": str(f.media)}
        self.policy = {"format": "mac-semantic-acceptance-1", "mode": "accept_existing_prefer_qwen4b", "authorization_note": "test authorization"}
        self.request = {"brief": {"version": "1.0", "target_duration_seconds": 4},
            "scene_plan": {"version": "1.0", "scenes": [
                {"id": "coast", "start_seconds": 0, "end_seconds": 2},
                {"id": "street", "start_seconds": 2, "end_seconds": 4}]},
            **self.binding, "limitations": ["Audio has not been reviewed"],
            "choices": [
                {"scene_id": "coast", "candidate_id": "local:light:light:shot-0001", "source_in_seconds": 1, "reason": "Establish the coast"},
                {"scene_id": "street", "candidate_id": "local:phone:phone:shot-0001", "source_in_seconds": 2, "reason": "Move to the snow-clearing person"}]}
        schemas = self.workspace / "engine/schemas/artifacts"
        schemas.mkdir(parents=True)
        pipeline = self.workspace / "engine/pipeline_defs"
        pipeline.mkdir()
        (pipeline / "documentary-montage.yaml").write_text("pipeline: test")
        for name in ("brief", "scene_plan", "asset_manifest", "edit_decisions"):
            (schemas / (name + ".schema.json")).write_text(json.dumps({"type": "object", "required": ["version"]}))
        config = self.workspace / "config"
        config.mkdir()
        (config / "openmontage-engine.json").write_text(json.dumps({"engine_root": str(self.workspace / "engine")}))
        (config / "semantic-acceptance.json").write_text(json.dumps(self.policy))

    def prepare(self, request=None):
        return bridge._prepare_openmontage_edit_command({"workspace_root": str(self.workspace),
            "local_idea_choices_json": json.dumps(request or self.request)}, self.workspace)

    def packet(self, job):
        return tuple(json.loads((job / name).read_text()) for name in (
            "asset_manifest.json", "edit_decisions.json", "checkpoints/assets.json", "checkpoints/edit.json"))

    def test_production_binding_is_readonly_and_uses_active_snapshot(self):
        before = {p: p.read_bytes() for p in self.pointer.parent.rglob('*') if p.is_file()}
        result = bridge._command({'command': 'bind_local_production_source', 'params': {
            'workspace_root': str(self.workspace), 'media_root': str(self.fixture.media)}})
        self.assertEqual(result['database_sha256'], self.binding['database_sha256'])
        self.assertEqual(result['contract_sha256'], self.binding['contract_sha256'])
        self.assertEqual(result['media_root'], str(self.fixture.media.resolve()))
        self.assertEqual(set(result), {'workspace', 'database_path', 'contract_path',
            'database_sha256', 'contract_sha256', 'media_root'})
        self.assertEqual(before, {p:p.read_bytes() for p in self.pointer.parent.rglob('*') if p.is_file()})

    def test_production_binding_rejects_empty_subdirectory_before_planning(self):
        empty_scope = self.fixture.media / "empty"
        empty_scope.mkdir()
        before = self.pointer.read_bytes()
        with self.assertRaisesRegex(ValueError, "所选目录没有已索引且可读取的视频"):
            bridge._command({'command': 'bind_local_production_source', 'params': {
                'workspace_root': str(self.workspace), 'media_root': str(empty_scope)}})
        self.assertEqual(before, self.pointer.read_bytes())

    def test_guided_folder_matches_only_readable_indexed_scope(self):
        before = {p: p.read_bytes() for p in self.pointer.parent.rglob('*') if p.is_file()}
        params = {'workspace_root': str(self.workspace), 'media_root': str(self.fixture.media)}
        result = bridge._command({'command': 'match_production_media_scope', 'params': params})
        self.assertEqual(result['media_root'], str(self.fixture.media.resolve()))
        self.assertEqual(result['local_binding']['database_sha256'], self.binding['database_sha256'])
        empty = self.fixture.media / 'empty'
        empty.mkdir()
        link = self.fixture.media / 'redirect'
        link.symlink_to(self.fixture.media, target_is_directory=True)
        for folder, error in ((empty, '没有匹配'), (link, '不可用')):
            with self.assertRaisesRegex(bridge.BlueprintError, error):
                bridge._command({'command': 'match_production_media_scope', 'params': {
                    **params, 'media_root': str(folder)}})
        self.assertEqual(before, {p: p.read_bytes() for p in self.pointer.parent.rglob('*') if p.is_file()})

    def test_guided_music_intent_is_preserved_and_limits_external_queries(self):
        intent = {'film_type': '旅行', 'evidence_cuts': [1], 'creative_direction': '自然光', 'delivery': 'sdr'}
        def read(extra):
            return bridge._openmontage_finishing_intent({'brief': {'metadata': {
                'montage_finishing': {**intent, **extra}}}}, 1)
        self.assertNotIn('music_mode', read({}))
        self.assertEqual(read({'music_mode': 'local'})['music_mode'], 'local')
        self.assertEqual(read({'music_mode': 'online', 'music_mood': 'gentle piano'})['music_mood'], 'gentle piano')
        with self.assertRaisesRegex(bridge.BlueprintError, '通用曲风'):
            read({'music_mode': 'online', 'music_mood': '/private/footage.mov'})

    def test_local_plan_replay_reads_utf8_under_ascii_host_locale(self):
        prepared = self.prepare()
        job = Path(prepared["plan_path"]).parent
        packet = self.packet(job)
        expected = json.loads(Path(prepared["plan_path"]).read_text(encoding="utf-8"))
        pointer = json.loads(self.pointer.read_text(encoding="utf-8"))
        pointer["note"] = "中文素材目录"
        self.pointer.write_text(json.dumps(pointer, ensure_ascii=False), encoding="utf-8")
        before = self.pointer.read_bytes()
        original_open = Path.open

        def ascii_default(path, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
            if "b" not in mode and encoding in (None, "locale"):
                encoding = "ascii"
            return original_open(path, mode, buffering, encoding, errors, newline)

        with patch.object(Path, "open", ascii_default):
            actual = build_assembly_plan(*packet, self.workspace / "no-windows-pointer",
                semantic_policy=self.policy, local_pointer_path=self.pointer)
        actual['resolve_backend'] = expected['resolve_backend']
        actual['plan_sha256'] = plan_sha256(actual)
        self.assertEqual(actual, expected)
        self.assertEqual(self.pointer.read_bytes(), before)

    def test_production_binding_rejects_changed_pointer_and_redirected_root(self):
        pointer = json.loads(self.pointer.read_text())
        pointer['database_sha256'] = '0' * 64
        self.pointer.write_text(json.dumps(pointer))
        with self.assertRaisesRegex(ValueError, 'changed'):
            local.active_local_binding(self.pointer, str(self.fixture.media))
        pointer['database_sha256'] = self.binding['database_sha256']
        self.pointer.write_text(json.dumps(pointer))
        link = self.workspace/'linked-media'; link.symlink_to(self.fixture.media)
        with self.assertRaisesRegex(ValueError, 'redirected'):
            local.active_local_binding(self.pointer, str(link))

    def test_production_binding_rejects_extra_inputs(self):
        with self.assertRaises(Exception):
            bridge._command({'command': 'bind_local_production_source', 'params': {
                'workspace_root': str(self.workspace), 'media_root': str(self.fixture.media), 'database_path':'/other'}})

    def test_local_preparation_preserves_source_evidence_and_separate_authority(self):
        pointer_before = self.pointer.read_bytes()
        result = self.prepare()
        job = Path(result["plan_path"]).parent
        plan = json.loads(Path(result["plan_path"]).read_text())
        self.assertEqual(plan["source_index_kind"], "local_verified")
        self.assertEqual(plan["duration_seconds"], 4)
        self.assertEqual(plan["plan_sha256"], plan_sha256(plan))
        self.assertFalse(plan["editing_authorized"])
        self.assertTrue(plan["human_confirmation_required"])
        packet = self.packet(job)
        for asset in packet[0]["assets"]:
            evidence = asset["retrieval_evidence"]
            self.assertFalse(evidence["editing_authorized"])
            self.assertFalse(evidence["phase17_compatible"])
            self.assertTrue(evidence["frame_evidence"])
            self.assertEqual(evidence["semantic_selection"]["audio_status"], "audio_not_reviewed")
        self.assertEqual(self.pointer.read_bytes(), pointer_before)
        self.assertFalse((self.workspace / "semantic_databases/native-video-retrieval-v2-active.json").exists())
        with self.assertRaisesRegex(ValueError, "separate local-index route"):
            build_assembly_plan(*packet, self.workspace / "no-windows-pointer", semantic_policy=self.policy)

    def test_stale_rejected_outside_and_invented_choices_create_no_job(self):
        mutations = [lambda r: r.update(database_sha256="0" * 64),
            lambda r: r.update(contract_sha256="0" * 64),
            lambda r: r.update(media_root=str(self.workspace)),
            lambda r: r["choices"][0].update(candidate_id="local:bad:bad:shot-0001"),
            lambda r: r["choices"][0].update(path="/invented.mp4"),
            lambda r: r["choices"][0].update(source_in_seconds=11),
            lambda r: r.update(human_approved=True)]
        for mutate in mutations:
            request = copy.deepcopy(self.request)
            mutate(request)
            with self.subTest(request=request), self.assertRaises((ValueError, KeyError)):
                self.prepare(request)
        self.assertFalse(list((self.workspace / "work").glob("openmontage-app-*")))

    def test_local_timing_fit_limits_holds_and_keeps_choices_and_duration(self):
        choices=[{"scene_id":"opening","candidate_id":"a","source_in_seconds":3.5},
                 {"scene_id":"ending","candidate_id":"b","source_in_seconds":10}]
        request={"brief":{"target_duration_seconds":10},"scene_plan":{"scenes":[
            {"id":"opening","start_seconds":0,"end_seconds":4},
            {"id":"ending","start_seconds":4,"end_seconds":10}]},"choices":choices}
        candidates={"a":{"source_in_seconds":3,"source_out_seconds":12.1},
                    "b":{"source_in_seconds":9,"source_out_seconds":13.5}}
        fitted,changes=local._fit_local_timing(request,candidates)
        self.assertEqual(fitted["choices"],choices)
        self.assertEqual([(row["id"],row["start_seconds"],row["end_seconds"])
                          for row in fitted["scene_plan"]["scenes"]],[("opening",0,6.5),("ending",6.5,10)])
        self.assertEqual([row["fitted_ms"] for row in changes],[6500,3500])
        candidates["a"]["source_out_seconds"]=9
        with self.assertRaisesRegex(ValueError,"cannot fit"):
            local._fit_local_timing(request,candidates)

    def test_extra_top_level_idea_reports_unexpected_key_without_echoing_values(self):
        request = copy.deepcopy(self.request)
        request["idea"] = "private-theme-value-must-not-appear"
        with patch.object(local, "local_candidates") as candidates:
            with self.assertRaises(ValueError) as raised:
                self.prepare(request)
            candidates.assert_not_called()
        message = str(raised.exception)
        self.assertTrue(message.startswith("local idea choices need the exact creative request and local index bindings"))
        self.assertIn("missing keys: (none)", message)
        self.assertIn("unexpected keys: idea", message)
        self.assertIn("top-level idea is not allowed; put the theme in brief fields", message)
        self.assertNotIn(request["idea"], message)
        self.assertNotIn(self.binding["media_root"], message)
        self.assertFalse(list((self.workspace / "work").glob("openmontage-app-*")))

    def test_missing_local_bindings_report_exact_missing_keys_before_reading_snapshot(self):
        for removed in (("contract_sha256",), ("media_root",), ("database_sha256", "contract_sha256", "media_root")):
            request = copy.deepcopy(self.request)
            for key in removed:
                request.pop(key)
            with self.subTest(missing=removed), patch.object(local, "local_candidates") as candidates:
                with self.assertRaises(ValueError) as raised:
                    self.prepare(request)
                candidates.assert_not_called()
                message = str(raised.exception)
                self.assertIn("missing keys: " + ", ".join(sorted(removed)), message)
                self.assertIn("unexpected keys: (none)", message)
                self.assertIn("required top-level keys: " + ", ".join(local.LOCAL_CHOICE_KEYS), message)
                for value in self.binding.values():
                    self.assertNotIn(value, message)
        request = copy.deepcopy(self.request)
        request.pop("contract_sha256")
        request["idea"] = {"theme": "do-not-echo-nested-value"}
        with self.assertRaises(ValueError) as raised:
            local.compile_local_choices(self.workspace, request)
        self.assertIn("missing keys: contract_sha256; unexpected keys: idea", str(raised.exception))
        self.assertNotIn("do-not-echo-nested-value", str(raised.exception))
        self.assertFalse(list((self.workspace / "work").glob("openmontage-app-*")))

    def test_non_object_local_choices_report_object_and_required_keys(self):
        for request in (None, [], "private-request-value", 42):
            with self.subTest(kind=type(request).__name__), self.assertRaises(ValueError) as raised:
                local.compile_local_choices(self.workspace, request)
            self.assertIn("request must be a JSON object", str(raised.exception))
            self.assertIn("required top-level keys: " + ", ".join(local.LOCAL_CHOICE_KEYS), str(raised.exception))
            self.assertNotIn("private-request-value", str(raised.exception))

    def test_local_guidance_names_exact_keys_and_places_theme_in_brief(self):
        from scripts.openmontage_project import project_context
        context = project_context(self.workspace, include_documents=False)
        guidance = next(text for text in context["mac_overrides"] if "use local_idea_choices_json" in text)
        self.assertIn("required top-level keys: " + ", ".join(local.LOCAL_CHOICE_KEYS), guidance)
        self.assertIn("Do not add a top-level idea key", guidance)
        self.assertIn("put the theme in brief fields using the upstream brief schema", guidance)
        self.assertNotIn("with the idea fields", guidance)
        self.assertEqual(set(local.LOCAL_CHOICE_KEYS), set(self.request))

    def test_changed_source_or_review_frame_is_rejected(self):
        source = self.fixture.media / "coast/lighthouse.mp4"
        original = source.read_bytes()
        source.write_bytes(b"changed source")
        with self.assertRaisesRegex(ValueError, "source SHA"):
            self.prepare()
        source.write_bytes(original)
        (self.fixture.media / "light-review.png").write_bytes(b"changed frame")
        with self.assertRaisesRegex(ValueError, "reviewed frame"):
            self.prepare()

    def test_redirected_root_and_non_string_id_fail_without_creating_job(self):
        alias = self.workspace / "media-alias"
        alias.symlink_to(self.fixture.media, target_is_directory=True)
        request = copy.deepcopy(self.request)
        request["media_root"] = str(alias)
        with self.assertRaisesRegex(ValueError, "redirected"):
            self.prepare(request)
        request["media_root"] = self.binding["media_root"]
        request["choices"][0]["candidate_id"] = {"fake": "identity"}
        with self.assertRaisesRegex(ValueError, "candidate IDs"):
            self.prepare(request)
        self.assertFalse(list((self.workspace / "work").glob("openmontage-app-*")))

    def test_local_packet_import_revalidates_assets_and_exposes_recall_paths(self):
        from scripts.openmontage_project import project_context
        documents = local.compile_local_choices(self.workspace, self.request)
        context = project_context(self.workspace, include_documents=False)["local_fts_retrieval"]
        self.assertEqual(context["contract_sha256"], self.binding["contract_sha256"])
        self.assertTrue(context["recall_only"])
        self.assertFalse(context["editing_authorized"])
        params = {"workspace_root": str(self.workspace), "project_json": json.dumps(documents)}
        result = bridge._prepare_openmontage_edit_command(params, self.workspace)
        self.assertEqual(json.loads(Path(result["plan_path"]).read_text())["source_index_kind"], "local_verified")
        documents["asset_manifest"]["assets"][0]["source_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "local asset differs"):
            bridge._prepare_openmontage_edit_command({**params, "project_json": json.dumps(documents)}, self.workspace)

    async def test_execution_revalidates_exact_local_plan_before_resolve_mutation(self):
        result = self.prepare()
        job = Path(result["plan_path"]).parent
        plan = json.loads(Path(result["plan_path"]).read_text())
        packet = self.packet(job)
        options = dict(approved_plan_sha256=plan["plan_sha256"], asset_manifest=packet[0],
            edit_decisions=packet[1], assets_checkpoint=packet[2], edit_checkpoint=packet[3],
            pointer_path=self.workspace / "semantic_databases/native-video-retrieval-v2-active.json",
            config_path=self.workspace / ".claude/montage-mcp.json", project_name="_mcp_Local", output_root=job,
            semantic_policy=self.policy)
        from scripts.resolve_production_backend import OfficialProductionBackend
        backend=OfficialProductionBackend(self.workspace,str(job/'assembly-plan.json'),plan['plan_sha256'])
        with patch("scripts.resolve_internal_transport.native_business_call",return_value=backend), \
             patch("scripts.direct_v2_resolve.execute_shots", new=AsyncMock(return_value={"shots": plan["shots"]})) as execute:
            receipt = await execute_assembly_plan(plan, **options)
            self.assertEqual(receipt["openmontage_plan_sha256"], plan["plan_sha256"])
            self.assertEqual(execute.await_count, 1)
        source = self.fixture.media / "coast/lighthouse.mp4"
        source.write_bytes(b"changed after preparation")
        with patch("scripts.direct_v2_resolve.execute_shots", new=AsyncMock()) as execute:
            with self.assertRaisesRegex(ValueError, "source SHA"):
                await execute_assembly_plan(plan, **options)
            execute.assert_not_awaited()

    def test_forged_asset_and_unsupported_effects_do_not_pass_replay(self):
        result = self.prepare()
        job = Path(result["plan_path"]).parent
        packet = self.packet(job)
        for mutate in (lambda p: p[0]["assets"][0]["retrieval_evidence"].update(phase17_compatible=True),
                       lambda p: p[1]["cuts"][0].update(speed=2),
                       lambda p: p[1]["cuts"][0].update(out_seconds=20)):
            bad = copy.deepcopy(packet)
            mutate(bad)
            bad[2]["artifacts"]["asset_manifest"] = bad[0]
            bad[3]["artifacts"]["edit_decisions"] = bad[1]
            with self.assertRaises(ValueError):
                build_assembly_plan(*bad, self.workspace / "unused-v2", semantic_policy=self.policy,
                                    local_pointer_path=self.pointer)


if __name__ == "__main__":
    unittest.main()
