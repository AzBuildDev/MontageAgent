import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import jsonschema

from scripts.openmontage_project import ARTIFACTS, GUIDANCE_SECTIONS, STAGE_ARTIFACTS, agent_guidance_result, agent_search_result, compile_personal_choices, project_candidates, project_context, project_guidance, reference_choice_candidates, validate_documents


class OpenMontageProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        self.engine = self.workspace / "separate-engine"
        (self.workspace / "config").mkdir()
        (self.engine / "pipeline_defs").mkdir(parents=True)
        (self.engine / "pipeline_defs/documentary-montage.yaml").write_text("pipeline: test-local")
        (self.engine / "skills/pipelines/documentary-montage").mkdir(parents=True)
        (self.engine / "skills/meta").mkdir()
        (self.engine / "skills/meta/video-reference-analyst.md").write_text("Actual reference analyst guide")
        for stage in ("idea", "scene", "asset", "edit", "compose"):
            (self.engine / f"skills/pipelines/documentary-montage/{stage}-director.md").write_text("Actual test " + stage)
        (self.engine / "schemas/artifacts").mkdir(parents=True)
        for name in ARTIFACTS:
            (self.engine / f"schemas/artifacts/{name}.schema.json").write_text(json.dumps({
                "type": "object", "required": ["version"], "properties": {"version": {"const": "1.0"}}
            }))
        self.media = self.workspace / "media"
        self.media.mkdir()
        self.config = {"engine_root": str(self.engine), "media_root": str(self.media)}
        self.save_config()
        (self.workspace / "config/semantic-acceptance.json").write_text(json.dumps({
            "format": "mac-semantic-acceptance-1", "mode": "accept_existing_prefer_qwen4b", "authorization_note": "user"
        }))
        self.documents = {name: {"version": "1.0"} for name in ARTIFACTS}
        self.documents["brief"]["target_duration_seconds"] = 3
        self.documents["scene_plan"]["scenes"] = [{"id": "s1", "start_seconds": 0, "end_seconds": 3}]
        self.documents["asset_manifest"]["assets"] = [{"scene_id": "s1"}]

    def save_config(self):
        (self.workspace / "config/openmontage-engine.json").write_text(json.dumps(self.config))

    def test_reference_choices_read_current_database_projection_not_model_fields(self):
        directory = self.workspace / "semantic_databases"
        directory.mkdir()
        database = directory / "semantic-index.sqlite"
        (directory / "native-video-retrieval-v2-active.json").write_text(json.dumps({"database_path": str(database), "database_sha256": "d" * 64}))
        (directory / "RETRIEVAL_V2_CONTRACT.json").write_text(json.dumps({"coverage": {"segments": [
            {"clip_id": "c", "attempt_id": "a", "segment_index": 0, "conflict_count": 1}]}}))
        (self.media / "clip.mp4").write_bytes(b"immutable source")
        inventory = {"semantic_database_sha256": "d" * 64, "clips": [{"clip_id": "c", "attempt_id": "a",
            "relative_path": "clip.mp4", "source_sha256": "b" * 64,
            "segments": [{"segment_index": 0, "start_seconds": 5, "end_seconds": 10}]}]}
        conflict = [{"kind": "hard", "field": "people", "detail": "preserved disagreement"}]
        semantic = {"status": "accepted_existing_qwen4b_unavailable", "report": {"visible_subject": "original coast"}}
        request = {"database_sha256": "d" * 64, "choices": [{"candidate_id": "c:a:0"}]}
        before = copy.deepcopy((request, inventory))
        with (patch("scripts.material_inventory.build_material_inventory", return_value=inventory) as build,
              patch("scripts.openmontage_resolve._current_conflicts", return_value=conflict) as conflicts,
              patch("scripts.semantic_acceptance.segment_semantics", return_value=semantic) as semantics):
            candidates = reference_choice_candidates(self.workspace, request)
            self.assertEqual(set(candidates), {"c:a:0"})
            fields = candidates["c:a:0"]
            self.assertEqual(fields["path"], str(self.media / "clip.mp4"))
            self.assertEqual(fields["source_in_seconds"], 5)
            self.assertEqual(fields["retrieval_evidence"]["conflicts"], conflict)
            self.assertEqual(fields["retrieval_evidence"]["semantic_selection"], semantic)
            self.assertFalse(fields["retrieval_evidence"]["editing_authorized"])
            self.assertNotIn("frame_review_status", fields)
            build.assert_called_once_with(database, expected_sha256="d" * 64)
            conflicts.assert_called_once_with(database, "c", "a", 0, 1)
            semantics.assert_called_once_with(database, "c", "a", 0)
            for bad in ({**request, "database_sha256": "0" * 64}, {**request, "choices": [{}]}):
                with self.assertRaises(ValueError):
                    reference_choice_candidates(self.workspace, bad)
            self.assertEqual(build.call_count, 1)
        self.assertEqual(before, (request, inventory))

    def test_guidance_and_schemas_are_read_from_separate_engine(self):
        context = project_context(self.workspace)
        self.assertFalse(context["upstream_bundled"])
        self.assertEqual(context["stage_guidance"]["idea"], "Actual test idea")
        self.assertEqual(set(context["artifact_schemas"]), set(ARTIFACTS))
        self.assertIn("project_json", " ".join(context["mac_overrides"]))
        self.assertIsNone(context["local_retrieval"])

    def test_shared_choice_errors_use_reviewed_source_wording_and_keep_exact_boundaries(self):
        identity = "local:source:shot"
        scenes = [{"id": "arrival", "start_seconds": 0, "end_seconds": 2}]
        choice = {"scene_id": "arrival", "candidate_id": identity, "source_in_seconds": 1, "reason": "opening"}
        candidates = {identity: {"source_in_seconds": 1, "source_out_seconds": 6}}
        before = copy.deepcopy((scenes, choice, candidates))
        assets, cuts = compile_personal_choices(scenes, [choice], candidates, asset_prefix="local-")
        self.assertEqual(assets[0]["id"], "local-arrival")
        self.assertEqual((cuts[0]["in_seconds"], cuts[0]["out_seconds"]), (1, 3))
        with self.assertRaises(ValueError) as missing:
            compile_personal_choices(scenes, [{**choice, "candidate_id": "unknown"}], candidates, asset_prefix="local-")
        missing_message = str(missing.exception)
        self.assertTrue(missing_message.startswith("personal choice is not a current reviewed candidate; candidate_errors="))
        self.assertNotIn("Windows", missing_message)
        errors = json.loads(missing_message.split("candidate_errors=", 1)[1].split("; range_errors=", 1)[0])
        self.assertEqual(errors, [{"scene_id": "arrival", "candidate_id": "unknown"}])
        with self.assertRaises(ValueError) as out_of_range:
            compile_personal_choices(scenes, [{**choice, "source_in_seconds": 5}], candidates, asset_prefix="local-")
        range_message = str(out_of_range.exception)
        self.assertTrue(range_message.startswith("personal choice extends beyond its current reviewed segment; candidate_errors=[]; range_errors="))
        self.assertNotIn("Windows", range_message)
        ranges = json.loads(range_message.split("range_errors=", 1)[1].split("; shorten", 1)[0])
        self.assertEqual(ranges, [{"scene_id": "arrival", "candidate_id": identity,
            "requested_in_seconds": 5, "requested_out_seconds": 7.0, "requested_duration_seconds": 2.0,
            "segment_in_seconds": 1.0, "segment_out_seconds": 6.0, "max_duration_at_requested_start_seconds": 1.0}])
        self.assertIn("preserve the requested total duration", range_message)
        self.assertEqual((scenes, choice, candidates), before)

    def test_compact_guidance_uses_closed_search_inputs_not_copied_asset_reports(self):
        overrides = " ".join(project_context(self.workspace, include_documents=False)["mac_overrides"])
        self.assertIn("only database_path, contract_path, query, model_bundle_lock and top_k", overrides)
        self.assertIn("candidate_evidence_preserved is a returned marker, not an input", overrides)
        self.assertIn("without copying reports/evidence into compact choices", overrides)
        self.assertIn("including first/last, must set transition_in/transition_out to cut", overrides)
        self.assertIn("project_json imports retain full asset evidence", overrides)
        self.assertIn("separate montage_execute_openmontage_edit approval", overrides)
        self.assertIn("Fix every range_errors entry together", overrides)
        self.assertIn("not proof that footage is absent", overrides)
        self.assertNotIn("Assign your own unique asset id", overrides)
        self.assertNotIn("preserve the complete retrieval_evidence", overrides)

    def test_lean_overview_and_complete_closed_stage_reads(self):
        long_guide = "complete guide " + "a" * 23000
        (self.engine / "skills/pipelines/documentary-montage/asset-director.md").write_text(long_guide)
        full = project_context(self.workspace)
        overview = project_context(self.workspace, include_documents=False)
        self.assertNotIn("stage_guidance", overview)
        self.assertNotIn("artifact_schemas", overview)
        self.assertNotIn("workspace_guidance", overview)
        self.assertNotIn("manifest", overview)
        self.assertLess(len(json.dumps(overview)), 5000)
        self.assertEqual(overview["guidance_sections"], list(GUIDANCE_SECTIONS))
        for section in GUIDANCE_SECTIONS:
            value = project_guidance(self.workspace, section)
            if section in STAGE_ARTIFACTS:
                name = STAGE_ARTIFACTS[section]
                self.assertEqual(value["artifact_schemas"], {name: full["artifact_schemas"][name]})
                self.assertEqual(value["stage_guidance"], full["stage_guidance"][section])
            elif section == "compose":
                self.assertEqual(value["stage_guidance"], full["stage_guidance"][section])
                self.assertEqual(value["artifact_schemas"], {})
            elif section == "pipeline":
                self.assertEqual(value["manifest"], full["manifest"])
            elif section == "reference":
                self.assertEqual(value["stage_guidance"], "Actual reference analyst guide")
                self.assertIn("canonical", value["mac_reference_route"])
            else:
                self.assertEqual(value["workspace_guidance"], full["workspace_guidance"])
        self.assertEqual(project_guidance(self.workspace, "asset")["stage_guidance"], long_guide)
        for section in ("all", "../../outside", "/etc/passwd"):
            with self.assertRaisesRegex(ValueError, "unknown"):
                project_guidance(self.workspace, section)

    def test_mac_compact_guidance_declares_view_preserves_full_schemas_and_bounds_prose(self):
        # Oversized upstream prose never becomes a partial document. The MCP
        # view replaces it with authored Mac instructions and retains all schemas.
        schema = {"type": "object", "required": ["theme", "nested"], "properties": {
            "theme": {"type": "string", "description": "完整schema描述" * 4000},
            "nested": {"$ref": "#/$defs/complete"}}, "$defs": {"complete": {
                "type": "object", "properties": {"all": {"enum": ["first", "last"]}},
                "additionalProperties": False}}}
        for name in ("brief", "scene_plan"):
            (self.engine / f"schemas/artifacts/{name}.schema.json").write_text(json.dumps(schema))
        forbidden_prose = "UNSUPPORTED_UPSTREAM_SHELL_AND_GENERATION " * 4000
        for stage in ("idea", "scene"):
            (self.engine / f"skills/pipelines/documentary-montage/{stage}-director.md").write_text(forbidden_prose)
        total_non_schema_bytes = 0
        all_guidance = []
        for section in ("workspace", "pipeline", "idea", "scene"):
            raw = project_guidance(self.workspace, section)
            before = copy.deepcopy(raw)
            compact = agent_guidance_result(section, raw)
            self.assertEqual(compact["response_view"], "mac_compact_view")
            self.assertEqual(compact["view_version"], 1)
            self.assertEqual(compact["guidance_origin"], "authored_mac_route")
            self.assertTrue(compact["upstream_guidance_omitted"])
            self.assertNotIn("mac_overrides", compact)
            self.assertNotIn("UNSUPPORTED_UPSTREAM", json.dumps(compact))
            if section in ("idea", "scene"):
                self.assertEqual(compact["artifact_schemas"], raw["artifact_schemas"])
                self.assertEqual(compact["artifact_schemas"][STAGE_ARTIFACTS[section]], schema)
                compact["artifact_schemas"][STAGE_ARTIFACTS[section]]["properties"]["theme"]["description"] = "changed copy"
            self.assertEqual(raw, before)
            self.assertEqual(project_guidance(self.workspace, section), before)
            prose = {key: value for key, value in compact.items() if key != "artifact_schemas"}
            total_non_schema_bytes += len(json.dumps(prose, ensure_ascii=False).encode("utf-8"))
            all_guidance.append(compact["stage_guidance"])
        self.assertLessEqual(total_non_schema_bytes, 8 * 1024)
        guidance = " ".join(all_guidance)
        for text in ("launch Resolve first", "clearly named duplicate", "Before editorial decisions, run picture repair",
                     "Human picture, listening and final acceptance", "No source overwrite, cloud media, generated footage",
                     "never blindly retry", "technical source color before music", "brief, scene_plan, database_sha256, choices, limitations, contract_sha256, media_root",
                     "Do not add a top-level idea", "transition_in=cut and transition_out=cut", "at most 3 successful recall queries per task",
                     "normally top_k=6", "do not repeat fixed Read calls", "honest gap in limitations"):
            self.assertIn(text, guidance)

    def test_mac_compact_guidance_passes_other_sections_and_unexpected_evidence_unchanged(self):
        complete_observations = "source frame grounded observation " * 5000 + "final observation retained"
        for section in ("reference", "asset", "edit", "compose"):
            raw = project_guidance(self.workspace, section)
            raw["frame_descriptions"] = [{"description": complete_observations}]
            raw["reference_page"] = {"next_start": 8, "shots": [{"description": complete_observations}]}
            self.assertIs(agent_guidance_result(section, raw), raw)
            self.assertEqual(raw["frame_descriptions"][0]["description"], complete_observations)
        for section in ("workspace", "pipeline", "idea", "scene"):
            raw = project_guidance(self.workspace, section)
            raw["unexpected_source_evidence"] = complete_observations
            self.assertIs(agent_guidance_result(section, raw), raw)
        raw = project_guidance(self.workspace, "idea")
        self.assertIs(agent_guidance_result("scene", raw), raw)

    def test_mac_compact_guidance_rejects_missing_or_invalid_schema_without_reading_files(self):
        raw = project_guidance(self.workspace, "idea")
        for schemas in (None, {}, {"brief": []}, {"scene_plan": {"type": "object"}}):
            with self.subTest(schemas=schemas), patch.object(Path, "read_text", side_effect=AssertionError("projection must not read files")):
                with self.assertRaisesRegex(ValueError, "complete stage artifact schema"):
                    agent_guidance_result("idea", {**raw, "artifact_schemas": schemas})
        with patch.object(Path, "read_text", side_effect=AssertionError("projection must not read files")):
            self.assertEqual(agent_guidance_result("idea", {**raw, "artifact_schemas": {"brief": True}})["artifact_schemas"], {"brief": True})

    def test_overview_and_stage_reads_do_not_open_unrelated_documents(self):
        skill = self.workspace / ".agents/skills/resolve-agent-editor/SKILL.md"
        safety = skill.parent / "references/resolve-safety.md"
        safety.parent.mkdir(parents=True)
        skill.write_text("workspace rules")
        safety.write_text("live safety rules")
        configuration = self.workspace / "config/openmontage-engine.json"
        read_text = Path.read_text
        observed = []
        allowed = {configuration}

        def bounded_read(path, *args, **kwargs):
            self.assertIn(path, allowed, "opened a document outside the requested section")
            observed.append(path)
            return read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", autospec=True, side_effect=bounded_read):
            self.assertEqual(project_context(self.workspace, include_documents=False)["status"], "configured")
            self.assertEqual(set(observed), {configuration})
            for section in GUIDANCE_SECTIONS:
                expected = set()
                if section == "workspace":
                    expected = {skill, safety}
                elif section == "pipeline":
                    expected = {self.engine / "pipeline_defs/documentary-montage.yaml"}
                elif section == "reference":
                    expected = {self.engine / "skills/meta/video-reference-analyst.md"}
                else:
                    expected = {self.engine / f"skills/pipelines/documentary-montage/{section}-director.md"}
                    if section in STAGE_ARTIFACTS:
                        expected.add(self.engine / f"schemas/artifacts/{STAGE_ARTIFACTS[section]}.schema.json")
                allowed = {configuration, *expected}
                observed.clear()
                project_guidance(self.workspace, section)
                self.assertEqual(set(observed), allowed)

        required = self.engine / "schemas/artifacts/brief.schema.json"
        required.unlink()
        self.assertEqual(project_context(self.workspace, include_documents=False)["status"], "configured")
        self.assertEqual(project_guidance(self.workspace, "scene")["section"], "scene")
        with self.assertRaises(FileNotFoundError):
            project_guidance(self.workspace, "idea")
        with self.assertRaises(FileNotFoundError):
            validate_documents(self.workspace, self.documents)

    def test_schema_and_scene_identity_not_silently_rewritten(self):
        before = copy.deepcopy(self.documents)
        validate_documents(self.workspace, self.documents)
        self.assertEqual(self.documents, before)
        bad = copy.deepcopy(self.documents)
        bad["brief"]["version"] = "2.0"
        with self.assertRaises(jsonschema.ValidationError):
            validate_documents(self.workspace, bad)
        bad = copy.deepcopy(self.documents)
        bad["scene_plan"]["scenes"].append({"id": "s1"})
        with self.assertRaisesRegex(ValueError, "unique"):
            validate_documents(self.workspace, bad)
        bad = copy.deepcopy(self.documents)
        bad["asset_manifest"]["assets"][0]["scene_id"] = "other"
        with self.assertRaisesRegex(ValueError, "asset scene"):
            validate_documents(self.workspace, bad)
        with self.assertRaisesRegex(ValueError, "exactly"):
            validate_documents(self.workspace, {**self.documents, "shell_command": "no"})
        for end in (0, float("inf"), float("nan")):
            bad = copy.deepcopy(self.documents)
            bad["scene_plan"]["scenes"][0]["end_seconds"] = end
            with self.assertRaisesRegex(ValueError, "timing"):
                validate_documents(self.workspace, bad)

    def test_candidates_keep_windows_result_immutable_and_model_truthful(self):
        (self.media / "clip.mp4").write_bytes(b"source")
        result = {"database_file": "semantic-index.sqlite", "database": {"path": "/db.sqlite"}, "results": [{
            "clip_id": "c", "attempt_id": "a", "segment_index": 0, "similarity": 0.1,
            "database_sha256": "d" * 64, "conflicts": [{"kind": "soft", "field": "weather", "detail": "unknown"}],
            "source": {"relative_path": "clip.mp4", "source_sha256": "s" * 64, "start_seconds": 0, "end_seconds": 5}
        }]}
        before = copy.deepcopy(result)
        selection = {"status": "accepted_existing_qwen4b_unavailable", "selected_model": None}
        with patch("scripts.semantic_acceptance.segment_semantics", return_value=selection) as semantics:
            candidates = project_candidates(self.workspace, result)
        self.assertEqual(semantics.call_args.args[0], Path("/db.sqlite"))
        self.assertEqual(result, before)
        fields = candidates[0]["asset_fields"]
        self.assertEqual(fields["retrieval_candidate_id"], "c:a:0")
        self.assertEqual(fields["retrieval_evidence"]["conflicts"], result["results"][0]["conflicts"])
        self.assertFalse(fields["retrieval_evidence"]["editing_authorized"])
        self.assertIsNone(fields["retrieval_evidence"]["semantic_selection"]["selected_model"])
        result["results"][0]["source"]["relative_path"] = "../escape.mp4"
        with self.assertRaisesRegex(ValueError, "escapes"):
            project_candidates(self.workspace, result)

    def test_agent_view_removes_duplicate_raw_reports_not_candidate_evidence(self):
        result = {"results": [{"original_report": "raw" * 20000}], "database": {"path": "db"},
            "recall_only": True, "editing_authorized": False, "warning": "limited coverage"}
        candidate = {"asset_fields": {"retrieval_evidence": {"conflicts": [{"kind": "soft", "detail": "disagreement"}],
            "semantic_selection": {"selected_model": "real-qwen", "report": {"visible_event": "Actual unchanged report"}}}}}
        before = copy.deepcopy(result)
        with patch("scripts.openmontage_project.project_candidates", return_value=[candidate]):
            lean = agent_search_result(self.workspace, result)
        self.assertEqual(result, before)
        self.assertNotIn("results", lean)
        self.assertTrue(lean["candidate_evidence_preserved"])
        self.assertEqual(lean["mac_openmontage_candidates"], [candidate])
        self.assertEqual(lean["warning"], "limited coverage")
        self.assertFalse(lean["editing_authorized"])
        self.assertLess(len(json.dumps(lean)), len(json.dumps(result)) / 20)
        with patch("scripts.openmontage_project.project_candidates", return_value=[]):
            self.assertIs(agent_search_result(self.workspace, result), result)
