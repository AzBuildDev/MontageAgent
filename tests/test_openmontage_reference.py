"""Real contract fixture tests; imagery in these fixtures is synthetic evidence."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import macos_app_bridge as bridge
from scripts.openmontage_reference import REFERENCE_PARTS, compile_reference_choices, reference_context_part, reference_project_context, validate_reference_project
from tests.test_reference_brief_planner import _strict_fixture


class ReferenceProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.mechanical, self.review = _strict_fixture(self.root)
        self.mechanical_path = self.root / "mechanical.json"
        self.review_path = self.root / "review.json"
        self.mechanical_path.write_text(json.dumps(self.mechanical))
        self.review_path.write_text(json.dumps(self.review))
        self.context = self.make_context()
        scenes = self.context["scene_plan_template"]["scenes"]
        self.documents = {"brief": copy.deepcopy(self.context["brief_template"]),
            "scene_plan": copy.deepcopy(self.context["scene_plan_template"]),
            "asset_manifest": {"version": "1.0", "assets": [
                {"id": f"asset-{index}", "scene_id": scene["id"], "path": str(self.root / f"personal-{index}.mp4")}
                for index, scene in enumerate(scenes)]},
            "edit_decisions": {"version": "1.0", "cuts": [
                {"source": f"asset-{index}", "in_seconds": 2,
                    "out_seconds": 2 + scene["end_seconds"] - scene["start_seconds"]}
                for index, scene in enumerate(scenes)]}}

    def make_context(self, **kwargs):
        return reference_project_context(self.mechanical, self.review,
            mechanical_path=str(self.mechanical_path), review_path=str(self.review_path), duration=8, **kwargs)

    def choices_fixture(self):
        fields = {"type": "video", "source_tool": "personal_footage_search",
            "path": str(self.root / "personal.mp4"), "source_sha256": "a" * 64,
            "source_in_seconds": 0, "source_out_seconds": 10, "retrieval_candidate_id": "clip:attempt:0",
            "retrieval_evidence": {"database_sha256": "d" * 64, "editing_authorized": False,
                "conflicts": [{"kind": "soft", "field": "light", "detail": "original disagreement"}],
                "semantic_selection": {"status": "accepted_existing_qwen4b_unavailable", "report": {"subject": "original report"}}}}
        request = {"reference_binding": copy.deepcopy(self.context["reference_binding"]),
            "database_sha256": "d" * 64, "limitations": ["Use personal landscape rather than reference people"],
            "choices": [{"scene_id": scene["id"], "candidate_id": "clip:attempt:0", "source_in_seconds": 1,
                "reason": "personal replacement"} for scene in self.context["scene_plan_template"]["scenes"]]}
        return request, {"clip:attempt:0": fields}

    def test_compact_choices_preserve_exact_templates_and_complete_evidence(self):
        request, candidates = self.choices_fixture()
        before = copy.deepcopy((self.context, request, candidates))
        documents = compile_reference_choices(self.context, request, candidates, database_sha256="d" * 64)
        self.assertEqual(documents["brief"], self.context["brief_template"])
        self.assertEqual(documents["scene_plan"], self.context["scene_plan_template"])
        self.assertEqual([row["out_seconds"] for row in documents["edit_decisions"]["cuts"]], [3, 4, 4])
        self.assertEqual(len({row["id"] for row in documents["asset_manifest"]["assets"]}), 3)
        for asset in documents["asset_manifest"]["assets"]:
            self.assertEqual(asset["retrieval_evidence"], candidates["clip:attempt:0"]["retrieval_evidence"])
            self.assertNotIn("frame_review_status", asset)
        self.assertEqual(documents["edit_decisions"]["metadata"]["reference_substitution_limitations"], request["limitations"])
        self.assertFalse(documents["edit_decisions"]["metadata"]["reference_music_copied"])
        self.assertEqual(before, (self.context, request, candidates))
        documents["asset_manifest"]["assets"][0]["retrieval_evidence"]["conflicts"].clear()
        self.assertEqual(len(candidates["clip:attempt:0"]["retrieval_evidence"]["conflicts"]), 1)
        self.assertEqual(len(documents["asset_manifest"]["assets"][1]["retrieval_evidence"]["conflicts"]), 1)

    def test_compact_choices_reject_partial_stale_invented_and_out_of_range(self):
        request, candidates = self.choices_fixture()
        mutations = [
            lambda r: r.update(human_approved=True),
            lambda r: r.update(database_sha256="0" * 64),
            lambda r: r["reference_binding"].update(mode="create"),
            lambda r: r["reference_binding"].update(reference_frame_review_path="/outside/review.json"),
            lambda r: r["choices"].pop(), lambda r: r["choices"].reverse(),
            lambda r: r["choices"][1].update(scene_id="s1"),
            lambda r: r["choices"][0].update(candidate_id="clip:old:0"),
            lambda r: r["choices"][0].update(path="/invented.mp4"),
            lambda r: r["choices"][0].update(semantic_selection={"verified": True}),
            lambda r: r["choices"][0].update(reason=""),
            lambda r: r.update(limitations="none"), lambda r: r.update(limitations=[{}]),
        ]
        mutations += [lambda r, value=value: r["choices"][0].update(source_in_seconds=value)
            for value in (True, "1", float("nan"), float("inf"), -1, 9)]
        for mutate in mutations:
            bad = copy.deepcopy(request)
            mutate(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                compile_reference_choices(self.context, bad, candidates, database_sha256="d" * 64)

    def test_bridge_compact_choices_use_same_plan_gate_without_fake_approvals(self):
        request, candidates = self.choices_fixture()
        pointer = self.root / "semantic_databases/native-video-retrieval-v2-active.json"
        pointer.parent.mkdir()
        pointer.write_text(json.dumps({"database_sha256": "d" * 64}))
        with (patch("scripts.semantic_acceptance.load_semantic_policy", return_value={"accepted": True}),
              patch("scripts.openmontage_project.reference_choice_candidates", return_value=candidates),
              patch("scripts.openmontage_project.validate_documents") as validate,
              patch("scripts.openmontage_resolve.build_assembly_plan", return_value={"format": "openmontage-resolve-assembly-1", "plan_sha256": "test", "shots": [],
                  "duration_seconds": 8, "deferred_components": []}) as build):
            result = bridge._prepare_openmontage_edit_command({"workspace_root": str(self.root),
                "reference_choices_json": json.dumps(request)}, self.root)
            validate.assert_called_once()
            self.assertEqual(build.call_args.kwargs["reference_binding"], self.context["reference_binding"])
            for checkpoint in build.call_args.args[2:4]:
                self.assertFalse(checkpoint["human_approved"])
                self.assertEqual(checkpoint["status"], "awaiting_human")
            self.assertFalse(result["editing_authorized"])
            self.assertTrue(result["human_confirmation_required"])
            saved = Path(result["plan_path"]).parent
            self.assertEqual(json.loads((saved / "scene_plan.json").read_text()), self.context["scene_plan_template"])
            before = sorted(saved.parent.iterdir())
            request["choices"].pop()
            with self.assertRaisesRegex(ValueError, "cover every scene"):
                bridge._prepare_openmontage_edit_command({"workspace_root": str(self.root),
                    "reference_choices_json": json.dumps(request)}, self.root)
            self.assertEqual(sorted(saved.parent.iterdir()), before)
            self.assertEqual(build.call_count, 1)

    def test_reference_finishing_metadata_preserves_canonical_reference_templates(self):
        request, candidates = self.choices_fixture()
        finishing = {'film_type': '活动实录', 'evidence_cuts': [1], 'creative_direction': '保留环境光',
                     'delivery': 'dolby_vision'}
        request['montage_finishing'] = finishing
        documents = compile_reference_choices(self.context, request, candidates, database_sha256='d' * 64)
        self.assertEqual(documents['scene_plan'], self.context['scene_plan_template'])
        self.assertEqual(documents['brief']['metadata']['mac_reference'], self.context['reference_binding'])
        self.assertEqual(documents['brief']['metadata']['montage_finishing'], finishing)
        self.assertNotIn('montage_finishing', self.context['brief_template']['metadata'])

    def test_real_reference_planner_drives_timing_grammar_and_queries(self):
        before = copy.deepcopy((self.mechanical, self.review))
        scenes = self.context["scene_plan_template"]["scenes"]
        self.assertEqual([row["id"] for row in scenes], ["s1", "s2", "s3"])
        self.assertEqual([(row["start_seconds"], row["end_seconds"]) for row in scenes], [(0, 2), (2, 5), (5, 8)])
        self.assertIn("cyclist", scenes[0]["description"])
        self.assertEqual(scenes[1]["movement"], self.review["shots"][1]["movement"])
        self.assertEqual(self.context["shot_queries"][2]["reference_shot_id"], self.mechanical["detected_shots"][2]["id"])
        self.assertEqual(self.context["audio_status"], "audio_not_reviewed")
        self.assertFalse(self.context["reference_music_copied"])
        self.assertEqual(before, (self.mechanical, self.review))
        validate_reference_project(self.documents, self.context)

    def test_hybrid_adds_user_intent_without_changing_reference_grammar(self):
        context = self.make_context(mode="hybrid", idea="用自己的海岸素材，保留舒缓的推进")
        self.assertEqual(context["reference_binding"]["mode"], "hybrid")
        self.assertIn("海岸", context["shot_queries"][0]["query"])
        self.assertEqual(context["scene_plan_template"]["scenes"][0]["framing"], self.review["shots"][0]["composition"])
        self.assertEqual(context["brief_template"]["target_duration_seconds"], 8)

    def test_guidance_distinguishes_base_assembly_from_supported_separate_app_variants(self):
        limitations = " ".join(self.context["limitations"])
        self.assertIn("base assembly", limitations)
        self.assertIn("hard cuts and normal-speed footage", limitations)
        for capability in ("native speed curves", "cross-dissolves", "SDR reference colour",
                           "static insets", "uniform 16:9"):
            self.assertIn(capability, limitations)
        self.assertIn("not automatically reconstructed", limitations)
        self.assertIn("execution confirmation and fresh picture checks", limitations)
        self.assertIn("HDR reference matching remain unsupported", limitations)
        self.assertNotIn("matching creative grade remain explicit unsupported", limitations)
        self.assertTrue(all(scene["transition_in"] == scene["transition_out"] == "cut"
                            for scene in self.context["scene_plan_template"]["scenes"]))

    def test_overview_does_not_advertise_app_variants_as_agent_execution_tools(self):
        before = copy.deepcopy(self.context)
        overview = reference_context_part(self.context)
        preparation = overview["prepare_input"]
        self.assertEqual(preparation["tool"], "montage_prepare_openmontage_edit")
        self.assertEqual(preparation["fields"], ["reference_binding", "database_sha256", "choices", "limitations"])
        self.assertIn("base assembly only", preparation["instructions"])
        self.assertIn("not effects already applied or permission to execute", preparation["instructions"])
        self.assertEqual(self.context, before)

    def test_capability_guidance_reaches_each_reference_page_without_changing_evidence(self):
        before = copy.deepcopy(self.context)
        for part in REFERENCE_PARTS:
            page = reference_context_part(self.context, part)
            self.assertEqual(page["limitations"], before["limitations"])
            self.assertEqual(page["reference_binding"], before["reference_binding"])
            self.assertEqual(page["audio_status"], before["audio_status"])
            self.assertFalse(page["reference_music_copied"])
        request, candidates = self.choices_fixture()
        documents = compile_reference_choices(self.context, request, candidates, database_sha256="d" * 64)
        self.assertEqual(documents["brief"], before["brief_template"])
        self.assertEqual(documents["scene_plan"], before["scene_plan_template"])
        self.assertEqual(documents["edit_decisions"]["metadata"]["reference_substitution_limitations"], request["limitations"])

    def test_music_guidance_keeps_three_sources_separate_from_audio_review_and_rights(self):
        limitations = " ".join(self.context["limitations"])
        for source in ("reference audio", "recommended/library music", "user-provided local music"):
            self.assertIn(source, limitations)
        self.assertIn("does not copy reference music or establish rights", limitations)
        self.assertIn("import and listening checks remain separate", limitations)
        self.assertEqual(self.context["audio_status"], "audio_not_reviewed")
        self.assertFalse(self.context["reference_music_copied"])

    def test_reference_project_mismatches_reject(self):
        mutations = [
            lambda d: d["brief"]["metadata"]["mac_reference"].update(mode="create"),
            lambda d: d["brief"].update(target_duration_seconds=9),
            lambda d: d["brief"].update(reference_material=["/other/reference.mp4"]),
            lambda d: d["scene_plan"]["scenes"].reverse(),
            lambda d: d["scene_plan"]["scenes"][0].update(description="unrelated invented scene"),
            lambda d: d["scene_plan"]["scenes"][0].update(movement="invented camera movement"),
            lambda d: d["edit_decisions"]["cuts"].pop(),
            lambda d: d["edit_decisions"]["cuts"].reverse(),
            lambda d: d["edit_decisions"]["cuts"][0].update(out_seconds=4.5),
            lambda d: d["asset_manifest"]["assets"][0].update(path=d["brief"]["reference_material"][0]),
        ]
        for mutate in mutations:
            bad = copy.deepcopy(self.documents)
            mutate(bad)
            with self.assertRaises(ValueError):
                validate_reference_project(bad, self.context)

    def test_bridge_reference_binding_is_readonly_and_rebuilt_from_actual_artifacts(self):
        before = {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()}
        result = bridge._openmontage_reference_binding(self.documents, self.root)
        self.assertEqual(result, self.context["reference_binding"])
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.iterdir() if path.is_file()})
        bad = copy.deepcopy(self.documents)
        bad["brief"]["metadata"]["mac_reference"]["reference_frame_review_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "binding"):
            bridge._openmontage_reference_binding(bad, self.root)

    def test_imported_reference_project_cannot_skip_reference_validation(self):
        project = self.root / "imported-project"
        project.mkdir()
        for name in ("brief", "scene_plan"):
            (project / (name + ".json")).write_text(json.dumps(self.documents[name]))
        packet = (self.documents["asset_manifest"], self.documents["edit_decisions"], {}, {})
        with (patch.object(bridge, "_openmontage_packet", return_value=packet),
              patch("scripts.openmontage_project.validate_documents"),
              patch("scripts.semantic_acceptance.load_semantic_policy", return_value={"accepted": True}),
              patch("scripts.openmontage_resolve.build_assembly_plan", return_value={"format": "openmontage-resolve-assembly-1", "plan_sha256": "test", "shots": [],
                  "duration_seconds": 8, "deferred_components": []}) as build):
            result = bridge._prepare_openmontage_edit_command(
                {"workspace_root": str(self.root), "project_path": str(project)}, self.root)
            self.assertEqual(build.call_args.kwargs["reference_binding"], self.context["reference_binding"])
            self.assertTrue((Path(result["plan_path"]).parent / "brief.json").is_file())
            bad = copy.deepcopy(self.documents["scene_plan"])
            bad["scenes"].reverse()
            (project / "scene_plan.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "reference scene order"):
                bridge._prepare_openmontage_edit_command(
                    {"workspace_root": str(self.root), "project_path": str(project)}, self.root)
            self.assertEqual(build.call_count, 1)

    def test_missing_changed_or_unreviewed_reference_does_not_become_style(self):
        for field in ["subject", "frame_reads"]:
            bad = copy.deepcopy(self.review)
            bad["shots"][0][field] = "invented" if field == "subject" else []
            with self.assertRaises(ValueError):
                reference_project_context(self.mechanical, bad,
                    mechanical_path=str(self.mechanical_path), review_path=str(self.review_path))
        bad = copy.deepcopy(self.documents)
        bad["brief"]["metadata"]["mac_reference"]["mechanical_analysis_path"] = "/outside/reference.json"
        with self.assertRaises(ValueError):
            bridge._openmontage_reference_binding(bad, self.root)

    def test_reference_guidance_only_accepts_reference_parameters_on_reference_section(self):
        params = {"workspace_root": str(self.root), "section": "reference",
            "mechanical_analysis_path": str(self.mechanical_path),
            "reference_frame_review_path": str(self.review_path), "target_duration_seconds": 8}
        with patch("scripts.openmontage_project.project_guidance", return_value={"section": "reference"}):
            result = bridge._command({"command": "read_openmontage_guidance", "params": params})
        self.assertEqual(result["reference_context"], reference_context_part(self.context))
        params["section"] = "idea"
        with self.assertRaisesRegex(ValueError, "reference inputs"):
            bridge._command({"command": "read_openmontage_guidance", "params": params})

    def test_reference_parts_preserve_complete_artifacts_and_binding(self):
        before = copy.deepcopy(self.context)
        params = {"workspace_root": str(self.root), "section": "reference",
            "mechanical_analysis_path": str(self.mechanical_path),
            "reference_frame_review_path": str(self.review_path), "target_duration_seconds": 8}
        reconstructed = {}
        with patch("scripts.openmontage_project.project_guidance", return_value={"section": "reference", "stage_guidance": "complete guide"}):
            for part in REFERENCE_PARTS:
                result = bridge._command({"command": "read_openmontage_guidance", "params": {**params, "reference_part": part}})
                self.assertEqual(result["reference_context"]["reference_binding"], self.context["reference_binding"])
                self.assertEqual(result["reference_context"], reference_context_part(self.context, part))
                if part == "overview":
                    self.assertEqual(result["stage_guidance"], "complete guide")
                else:
                    self.assertNotIn("stage_guidance", result)
                    reconstructed[part] = result["reference_context"][part]
        self.assertEqual(reconstructed, {part: self.context[part] for part in REFERENCE_PARTS[1:]})
        self.assertEqual(self.context, before)
        for invalid in ("all", "../file", 3, None):
            with self.assertRaisesRegex(ValueError, "unknown reference_part"):
                reference_context_part(self.context, invalid)

    def test_shot_pages_reconstruct_all_rows_without_mutation(self):
        context = copy.deepcopy(self.context)
        for part in ("scene_plan_template", "shot_queries"):
            rows = context[part]["scenes"] if part == "scene_plan_template" else context[part]
            expanded = [{**copy.deepcopy(rows[index % len(rows)]), "test_row": index} for index in range(128)]
            if part == "scene_plan_template":
                context[part]["scenes"] = expanded
            else:
                context[part] = expanded
        before = copy.deepcopy(context)
        for part in ("scene_plan_template", "shot_queries"):
            start, reconstructed = 0, []
            while start is not None:
                result = reference_context_part(context, part, start=start)
                page = result["reference_page"]
                rows = result[part]["scenes"] if part == "scene_plan_template" else result[part]
                self.assertEqual(page["start"], start)
                self.assertEqual(page["count"], len(rows))
                self.assertEqual(page["total"], 128)
                self.assertLessEqual(len(rows), 8)
                self.assertEqual(result["reference_binding"], context["reference_binding"])
                reconstructed.extend(rows)
                start = page["next_start"]
            expected = context[part]["scenes"] if part == "scene_plan_template" else context[part]
            self.assertEqual(reconstructed, expected)
        self.assertEqual(context, before)

    def test_page_inputs_and_partial_plan_cannot_bypass_reference(self):
        for part, start in (("overview", 0), ("brief_template", 0), ("shot_queries", True),
                            ("shot_queries", -1), ("shot_queries", 1.5), ("shot_queries", "0"),
                            ("scene_plan_template", 3)):
            with self.assertRaisesRegex(ValueError, "reference_start"):
                reference_context_part(self.context, part, start=start)
        partial = copy.deepcopy(self.documents)
        partial["scene_plan"]["scenes"] = partial["scene_plan"]["scenes"][:1]
        with self.assertRaisesRegex(ValueError, "reference scene order"):
            validate_reference_project(partial, self.context)
        params = {"workspace_root": str(self.root), "section": "reference",
            "mechanical_analysis_path": str(self.mechanical_path),
            "reference_frame_review_path": str(self.review_path), "target_duration_seconds": 8,
            "reference_part": "shot_queries", "reference_start": 2}
        result = bridge._command({"command": "read_openmontage_guidance", "params": params})
        self.assertEqual(result["reference_context"]["shot_queries"], self.context["shot_queries"][2:])
        self.assertIsNone(result["reference_context"]["reference_page"]["next_start"])
