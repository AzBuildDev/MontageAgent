import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import jsonschema

from scripts import macos_app_bridge as bridge
from scripts.openmontage_project import compile_idea_choices, compile_personal_choices
from tests import test_openmontage_project as fixtures


class IdeaChoicesTests(unittest.TestCase):
    setUp = fixtures.OpenMontageProjectTests.setUp
    save_config = fixtures.OpenMontageProjectTests.save_config

    def choices_fixture(self):
        request = {"brief": {"version": "1.0", "title": "A quiet coast", "hook": "snow to sea",
            "key_points": ["arrival", "open water"], "tone": "quiet", "style": "restrained",
            "target_platform": "generic", "target_duration_seconds": 5},
            "scene_plan": {"version": "1.0", "scenes": [
                {"id": "arrival", "type": "broll", "description": "Snowy coast", "start_seconds": 0, "end_seconds": 2},
                {"id": "sea", "type": "broll", "description": "Open water", "start_seconds": 2, "end_seconds": 5}]},
            "database_sha256": "d" * 64, "limitations": ["No inland mountain candidate"],
            "choices": [{"scene_id": scene, "candidate_id": "clip:attempt:0", "source_in_seconds": 1,
                "reason": "establish then release"} for scene in ("arrival", "sea")]}
        candidates = {"clip:attempt:0": {"type": "video", "source_tool": "personal_footage_search",
            "path": str(self.media / "clip.mp4"), "source_sha256": "b" * 64,
            "source_in_seconds": 1, "source_out_seconds": 6, "retrieval_candidate_id": "clip:attempt:0",
            "retrieval_evidence": {"database_sha256": "d" * 64, "editing_authorized": False,
                "conflicts": [{"kind": "soft", "field": "weather", "detail": "preserved"}],
                "semantic_selection": {"selected_model": "actual Qwen4B", "report": {"subject": "original coast"}}}}}
        return request, candidates

    def compile(self, request, candidates):
        return compile_idea_choices(self.workspace, request, candidates, database_sha256="d" * 64)

    def test_creative_intent_and_full_canonical_evidence_are_preserved(self):
        request, candidates = self.choices_fixture()
        before = copy.deepcopy((request, candidates))
        result = self.compile(request, candidates)
        self.assertEqual(result["brief"], request["brief"])
        self.assertEqual(result["scene_plan"], request["scene_plan"])
        self.assertEqual([cut["out_seconds"] for cut in result["edit_decisions"]["cuts"]], [3, 4])
        self.assertEqual([cut["source"] for cut in result["edit_decisions"]["cuts"]], ["idea-arrival", "idea-sea"])
        for asset in result["asset_manifest"]["assets"]:
            self.assertEqual(asset["retrieval_evidence"], candidates["clip:attempt:0"]["retrieval_evidence"])
            self.assertNotIn("frame_review_status", asset)
        self.assertEqual(result["edit_decisions"]["metadata"]["audio_status"], "audio_not_reviewed")
        self.assertEqual(result["edit_decisions"]["metadata"]["personal_footage_limitations"], request["limitations"])
        self.assertEqual((request, candidates), before)
        result["asset_manifest"]["assets"][0]["retrieval_evidence"]["conflicts"].clear()
        self.assertEqual(len(candidates["clip:attempt:0"]["retrieval_evidence"]["conflicts"]), 1)
        self.assertEqual(len(result["asset_manifest"]["assets"][1]["retrieval_evidence"]["conflicts"]), 1)

    def test_incomplete_stale_invented_and_overlong_choices_are_rejected(self):
        request, candidates = self.choices_fixture()
        mutations = [lambda r: r.update(human_approved=True), lambda r: r.update(asset_manifest={}),
            lambda r: r.update(database_sha256="0" * 64), lambda r: r["choices"].pop(),
            lambda r: r["choices"].reverse(), lambda r: r["choices"][0].update(candidate_id="stale"),
            lambda r: r["choices"][0].update(path="/invented.mp4"),
            lambda r: r["choices"][0].update(retrieval_evidence={"approved": True}),
            lambda r: r["choices"][0].update(reason=" "),
            lambda r: r.update(limitations="none"), lambda r: r.update(limitations=[""]),
            lambda r: r["brief"].update(reference_material=["/reference.mp4"]),
            lambda r: r["brief"].update(metadata={"mac_reference": {}})]
        mutations += [lambda r, value=value: r["choices"][0].update(source_in_seconds=value)
            for value in (True, "1", float("inf"), float("nan"), 0, 5)]
        for mutate in mutations:
            bad = copy.deepcopy(request)
            mutate(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.compile(bad, candidates)

    def test_bad_scene_timing_and_unsupported_transitions_are_not_silently_changed(self):
        request, candidates = self.choices_fixture()
        mutations = [lambda r: r["scene_plan"]["scenes"][0].update(start_seconds=1),
            lambda r: r["scene_plan"]["scenes"][1].update(start_seconds=1),
            lambda r: r["scene_plan"]["scenes"][1].update(start_seconds=3),
            lambda r: r["scene_plan"]["scenes"][1].update(end_seconds=2),
            lambda r: r["scene_plan"]["scenes"][1].update(id="arrival"),
            lambda r: r["brief"].update(target_duration_seconds=6),
            lambda r: r["brief"].update(target_duration_seconds=float("nan")),
            lambda r: r["scene_plan"]["scenes"][0].update(transition_out="dissolve")]
        mutations += [lambda r, value=value: r["scene_plan"]["scenes"][1].update(end_seconds=value)
            for value in (float("nan"), float("inf"))]
        for mutate in mutations:
            bad = copy.deepcopy(request)
            mutate(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.compile(bad, candidates)
        bad = copy.deepcopy(request)
        bad["brief"]["version"] = "2.0"
        with self.assertRaises(jsonschema.ValidationError):
            self.compile(bad, candidates)

    def test_range_error_lists_every_affected_scene_and_remaining_duration(self):
        request, candidates = self.choices_fixture()
        request["choices"][0]["source_in_seconds"] = 5
        request["choices"][1]["source_in_seconds"] = 4
        before = copy.deepcopy((request, candidates))
        with self.assertRaises(ValueError) as caught:
            self.compile(request, candidates)
        message = str(caught.exception)
        errors = json.loads(message.split("range_errors=", 1)[1].split("; shorten", 1)[0])
        self.assertEqual([row["scene_id"] for row in errors], ["arrival", "sea"])
        self.assertEqual([row["requested_out_seconds"] for row in errors], [7, 7])
        self.assertEqual([row["max_duration_at_requested_start_seconds"] for row in errors], [1, 2])
        for row in errors:
            self.assertEqual(row["candidate_id"], "clip:attempt:0")
            self.assertEqual((row["segment_in_seconds"], row["segment_out_seconds"]), (1, 6))
        self.assertIn("preserve the requested total duration", message)
        self.assertEqual((request, candidates), before)

    def test_exact_decimal_endpoint_is_allowed_but_offset_or_short_tail_is_not(self):
        scenes = [{"id": "decimal", "start_seconds": 0, "end_seconds": 0.2}]
        choices = [{"scene_id": "decimal", "candidate_id": "c", "source_in_seconds": 0.1, "reason": "fit"}]
        candidates = {"c": {"source_in_seconds": 0.1, "source_out_seconds": 0.3}}
        _, cuts = compile_personal_choices(scenes, choices, candidates, asset_prefix="idea-")
        self.assertEqual(cuts[0]["out_seconds"], 0.3)
        for start, available in ((0.2, 0.1), (0, 0), (0.3, 0)):
            with self.subTest(start=start), self.assertRaises(ValueError) as caught:
                compile_personal_choices(scenes, [{**choices[0], "source_in_seconds": start}],
                                         candidates, asset_prefix="reference-")
            errors = json.loads(str(caught.exception).split("range_errors=", 1)[1].split("; shorten", 1)[0])
            self.assertEqual(errors[0]["max_duration_at_requested_start_seconds"], available)

    def test_unknown_candidate_does_not_hide_other_scenes_range_errors(self):
        request, candidates = self.choices_fixture()
        request["choices"][0]["candidate_id"] = "malformed-or-stale"
        request["choices"][1]["source_in_seconds"] = 4
        before = copy.deepcopy((request, candidates))
        with self.assertRaises(ValueError) as caught:
            self.compile(request, candidates)
        message = str(caught.exception)
        missing = json.loads(message.split("candidate_errors=", 1)[1].split("; range_errors=", 1)[0])
        ranges = json.loads(message.split("range_errors=", 1)[1].split("; shorten", 1)[0])
        self.assertEqual(missing, [{"scene_id": "arrival", "candidate_id": "malformed-or-stale"}])
        self.assertEqual([row["scene_id"] for row in ranges], ["sea"])
        self.assertEqual((request, candidates), before)

    def test_invalid_ranges_do_not_build_or_create_a_job(self):
        request, candidates = self.choices_fixture()
        request["choices"][0]["source_in_seconds"] = 5
        request["choices"][1]["source_in_seconds"] = 4
        pointer = self.workspace / "semantic_databases/native-video-retrieval-v2-active.json"
        pointer.parent.mkdir()
        pointer.write_text(json.dumps({"database_sha256": "d" * 64}))
        before = sorted(self.workspace.rglob("*"))
        with (patch("scripts.openmontage_project.reference_choice_candidates", return_value=candidates),
              patch("scripts.openmontage_resolve.build_assembly_plan") as build):
            with self.assertRaisesRegex(ValueError, "range_errors=.*arrival.*sea"):
                bridge._prepare_openmontage_edit_command({"workspace_root": str(self.workspace),
                    "idea_choices_json": json.dumps(request)}, self.workspace)
            build.assert_not_called()
        self.assertEqual(sorted(self.workspace.rglob("*")), before)

    def test_bridge_reuses_assembly_gate_with_no_approval_or_resolve_mutation(self):
        request, candidates = self.choices_fixture()
        pointer = self.workspace / "semantic_databases/native-video-retrieval-v2-active.json"
        pointer.parent.mkdir()
        pointer.write_text(json.dumps({"database_sha256": "d" * 64}))
        params = {"workspace_root": str(self.workspace), "idea_choices_json": json.dumps(request)}
        with (patch("scripts.openmontage_project.reference_choice_candidates", return_value=candidates),
              patch("scripts.openmontage_resolve.build_assembly_plan", return_value={"format": "openmontage-resolve-assembly-1", "plan_sha256": "test", "shots": [],
                  "duration_seconds": 5, "deferred_components": []}) as build):
            result = bridge._prepare_openmontage_edit_command(params, self.workspace)
            self.assertNotIn("reference_binding", build.call_args.kwargs)
            for checkpoint in build.call_args.args[2:4]:
                self.assertFalse(checkpoint["human_approved"])
                self.assertEqual(checkpoint["status"], "awaiting_human")
            self.assertFalse(result["editing_authorized"])
            self.assertTrue(result["human_confirmation_required"])
            saved = Path(result["plan_path"]).parent
            self.assertEqual(json.loads((saved / "brief.json").read_text()), request["brief"])
            before = sorted(saved.parent.iterdir())
            build.side_effect = ValueError("current index gate rejects this candidate")
            with self.assertRaisesRegex(ValueError, "current index gate"):
                bridge._prepare_openmontage_edit_command(params, self.workspace)
            self.assertEqual(sorted(saved.parent.iterdir()), before)
            for invalid in ({**params, "project_json": "{}"}, {**params, "idea_choices_json": "[]"}):
                with self.assertRaises(ValueError):
                    bridge._prepare_openmontage_edit_command(invalid, self.workspace)
            self.assertEqual(build.call_count, 2)
