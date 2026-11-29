from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from scripts.phase17_contracts import build_reference_mechanical_analysis, validate_reference_frame_review
from scripts.reference_frame_review_commit import commit_reference_frame_review
from scripts.reference_vision_plan import (
    INTERPRETATION_KEYS,
    MODEL_EDITORIAL_USE_MAX_CHARS,
    MODEL_FRAME_READ_MAX_CHARS,
    MODEL_TEXT_MAX_CHARS,
    OBSERVATION_KEYS,
    ReferenceVisionPlanError,
    assemble_reference_interpretations,
    assemble_reference_vision_result,
    bind_reference_model_output,
    build_reference_vision_plan,
    compare_reference_claims,
    reference_frame_id,
    reference_model_output_schema,
    validate_reference_model_output,
    validate_reference_vision_observation,
    validate_reference_vision_observations,
    validate_reference_vision_plan,
)


def _make_mechanical(root: Path, shot_count: int = 2, *, frames_per_shot: int = 2) -> dict:
    source = root / "reference-source.mov"
    source.write_bytes(b"reference-source-bytes")
    detected_shots = []
    for shot_number in range(1, shot_count + 1):
        in_seconds = float(shot_number - 1)
        out_seconds = float(shot_number)
        frames = []
        for frame_number in range(1, frames_per_shot + 1):
            frame = root / f"shot-{shot_number:04d}-frame-{frame_number:02d}.png"
            frame.write_bytes(f"shot={shot_number};frame={frame_number}".encode("ascii"))
            frames.append({"time_seconds": in_seconds + frame_number / (frames_per_shot + 1), "absolute_path": str(frame)})
        detected_shots.append(
            {
                "id": f"shot-{shot_number}",
                "in_seconds": in_seconds,
                "out_seconds": out_seconds,
                "frames": frames,
            }
        )
    return build_reference_mechanical_analysis(
        source,
        detected_shots=detected_shots,
        ffprobe_receipt={"tool": "synthetic", "version": "reference-vision-plan-test"},
    )


def _write_mechanical(root: Path, mechanical: dict) -> Path:
    path = root / "reference_mechanical_analysis.json"
    path.write_text(json.dumps(mechanical, sort_keys=True, ensure_ascii=False), encoding="utf-8")
    return path


def _observations(mechanical: dict, *, seed_prefix: str = "review") -> list[dict]:
    rows = []
    for shot_number, shot in enumerate(mechanical["detected_shots"], 1):
        seed = f"{seed_prefix}-{shot_number}"
        rows.append(
            {
                "mechanical_analysis_sha256": mechanical["reference_mechanical_analysis_sha256"],
                "reference_file_sha256": mechanical["reference_file"]["bytes_sha256"],
                "shot_id": shot["id"],
                "frame_evidence": [dict(frame) for frame in shot["frames"]],
                "frame_indices": [frame["index"] for frame in shot["frames"]],
                "frame_reads": [
                    {
                        "index": frame["index"],
                        "read": True,
                        "observation": f"{seed} frame {frame['index']} visibly shows a distinct subject and action",
                    }
                    for frame in shot["frames"]
                ],
                "subject": f"{seed} subject",
                "action": f"{seed} action",
                "timing": f"{seed} timing beat",
                "composition": f"{seed} composition",
                "movement": f"{seed} camera movement",
                "lighting": f"{seed} lighting",
                "quality_control": f"{seed} sharp stable frame",
                "editorial_use": f"{seed} editorial use",
            }
        )
    return rows


def _model_output(shot: dict, *, seed: str = "model") -> dict:
    return {
        "frame_reads": [
            {
                "frame_id": reference_frame_id(shot["id"], frame["index"]),
                "observation": f"{seed} visibly reads frame {frame['index']} with a concrete subject action",
            }
            for frame in shot["frames"]
        ],
        "claims": {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "present",
            "camera_motion": "moving",
            "subject_motion": "moving",
            "canvas_layout": "full_frame",
            "burned_in_text": "absent",
            "severe_quality_issue": "absent",
        },
        "subject": f"{seed} visible subject",
        "action": f"{seed} visible action",
        "timing": f"{seed} timing progression",
        "composition": "medium_wide",
        "movement": f"{seed} visible camera movement",
        "lighting": f"{seed} daylight illumination",
        "quality_control": f"{seed} image remains usable",
        "editorial_use": "establishing_shot",
    }


class ReferenceVisionPlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_multi_batch_tail_preserves_order_and_every_frame_identity(self):
        mechanical = _make_mechanical(self.root, shot_count=16, frames_per_shot=2)
        plan = build_reference_vision_plan(mechanical)

        self.assertEqual([batch["batch_size"] for batch in plan["batches"]], [15, 1])
        self.assertEqual([batch["is_tail_batch"] for batch in plan["batches"]], [False, True])
        self.assertNotIn("reference_vision_plan_sha256", plan)
        self.assertEqual(plan, build_reference_vision_plan(mechanical))
        validate_reference_vision_plan(plan, mechanical)

        flattened = [task for batch in plan["batches"] for task in batch["shots"]]
        self.assertEqual([task["shot_id"] for task in flattened], [shot["id"] for shot in mechanical["detected_shots"]])
        for task, shot in zip(flattened, mechanical["detected_shots"]):
            self.assertEqual(task["in_seconds"], shot["in_seconds"])
            self.assertEqual(task["out_seconds"], shot["out_seconds"])
            self.assertEqual(task["frames"], shot["frames"])

        stale_plan = copy.deepcopy(plan)
        stale_plan["mechanical_analysis_sha256"] = "0" * 64
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_vision_plan(stale_plan, mechanical)

        swapped_plan_frame = copy.deepcopy(plan)
        first_task = swapped_plan_frame["batches"][0]["shots"][0]
        first_task["frames"][0]["absolute_path"] = first_task["frames"][1]["absolute_path"]
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_vision_plan(swapped_plan_frame, mechanical)

    def test_path_input_and_custom_normal_batch_size_are_deterministic(self):
        mechanical = _make_mechanical(self.root, shot_count=24, frames_per_shot=1)
        mechanical_path = _write_mechanical(self.root, mechanical)
        before = mechanical_path.read_bytes()

        plan_from_path = build_reference_vision_plan(mechanical_path, batch_size=8)
        self.assertEqual([batch["batch_size"] for batch in plan_from_path["batches"]], [8, 8, 8])
        self.assertEqual(plan_from_path, build_reference_vision_plan(mechanical, max_shots_per_batch=8))
        validate_reference_vision_plan(plan_from_path, mechanical_path)
        self.assertEqual(mechanical_path.read_bytes(), before)

    def test_two_shots_can_each_start_frame_indices_at_one(self):
        mechanical = _make_mechanical(self.root, shot_count=2, frames_per_shot=2)
        observations = _observations(mechanical)
        interpretations = assemble_reference_interpretations(
            mechanical,
            observations,
            plan=build_reference_vision_plan(mechanical),
        )

        self.assertEqual([row["shot_id"] for row in interpretations], ["shot-1", "shot-2"])
        self.assertEqual([row["frame_indices"] for row in interpretations], [[1, 2], [1, 2]])
        self.assertTrue(all(set(row) == INTERPRETATION_KEYS for row in interpretations))
        self.assertTrue(all(set(row["frame_reads"][0]) == {"index", "read", "observation"} for row in interpretations))
        self.assertNotIn("mechanical_analysis_sha256", interpretations[0])
        self.assertNotIn("reference_file_sha256", interpretations[0])
        retained = validate_reference_vision_observations(
            mechanical,
            observations,
            plan=build_reference_vision_plan(mechanical),
        )
        self.assertEqual(retained[0]["frame_evidence"], mechanical["detected_shots"][0]["frames"])
        assembled = assemble_reference_vision_result(mechanical, observations)
        self.assertEqual(assembled["interpretations"], interpretations)
        self.assertEqual(assembled["observations"][1]["frame_evidence"], mechanical["detected_shots"][1]["frames"])

    def test_assembled_interpretations_are_accepted_by_canonical_commit(self):
        # Keep the commit test inside the same temporary workspace so it tests
        # the real exact interpretation boundary without touching production.
        run_root = self.root / "run"
        analysis_root = run_root / "reference-analysis"
        analysis_root.mkdir(parents=True)
        source = self.root / "reference-source.mov"
        source.write_bytes(b"reference-source-bytes")
        frames = []
        for index in (1, 2):
            frame = analysis_root / f"frame-{index}.png"
            frame.write_bytes(f"frame-{index}".encode("ascii"))
            frames.append({"time_seconds": index / 3, "absolute_path": str(frame)})
        mechanical = build_reference_mechanical_analysis(
            source,
            detected_shots=[{"id": "shot-1", "in_seconds": 0.0, "out_seconds": 1.0, "frames": frames}],
            ffprobe_receipt={"tool": "synthetic", "version": "commit-boundary-test"},
        )
        mechanical_path = _write_mechanical(analysis_root, mechanical)
        interpretations = assemble_reference_interpretations(mechanical, _observations(mechanical))

        receipt = commit_reference_frame_review(
            workspace_root=self.root,
            run_root=run_root,
            mechanical_analysis_path=mechanical_path,
            interpretations=interpretations,
        )
        self.assertEqual(receipt["status"], "verified")
        review = json.loads((analysis_root / "reference_frame_review.json").read_text(encoding="utf-8"))
        validate_reference_frame_review(review, mechanical)

    def test_missing_duplicate_and_out_of_order_shots_are_rejected(self):
        mechanical = _make_mechanical(self.root, shot_count=3, frames_per_shot=1)
        observations = _observations(mechanical)
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, observations[:2])

        duplicate = copy.deepcopy(observations)
        duplicate[1] = copy.deepcopy(duplicate[0])
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, duplicate)

        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, list(reversed(observations)))

        unknown = copy.deepcopy(observations)
        unknown[0]["shot_id"] = "shot-not-in-mechanical"
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, unknown)

    def test_missing_duplicate_and_out_of_order_frames_are_rejected(self):
        mechanical = _make_mechanical(self.root, shot_count=2, frames_per_shot=3)
        observations = _observations(mechanical)

        missing = copy.deepcopy(observations)
        missing[0]["frame_reads"] = missing[0]["frame_reads"][:-1]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, missing)

        duplicate = copy.deepcopy(observations)
        duplicate[0]["frame_reads"][1] = copy.deepcopy(duplicate[0]["frame_reads"][0])
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, duplicate)

        out_of_order = copy.deepcopy(observations)
        out_of_order[0]["frame_reads"].reverse()
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, out_of_order)

        wrong_indices = copy.deepcopy(observations)
        wrong_indices[0]["frame_indices"] = [1, 1, 3]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, wrong_indices)

        swapped_path = copy.deepcopy(observations)
        swapped_path[0]["frame_evidence"][0]["absolute_path"] = swapped_path[0]["frame_evidence"][1]["absolute_path"]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, swapped_path)

        swapped_sha = copy.deepcopy(observations)
        swapped_sha[0]["frame_evidence"][0]["bytes_sha256"] = swapped_sha[0]["frame_evidence"][1]["bytes_sha256"]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, swapped_sha)

    def test_stale_binding_audio_claim_and_extra_fields_are_rejected(self):
        mechanical = _make_mechanical(self.root, shot_count=2, frames_per_shot=1)
        observations = _observations(mechanical)

        stale = copy.deepcopy(observations)
        stale[0]["mechanical_analysis_sha256"] = "0" * 64
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, stale)

        stale_source = copy.deepcopy(observations)
        stale_source[0]["reference_file_sha256"] = "1" * 64
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, stale_source)

        audio = copy.deepcopy(observations)
        audio[0]["audio_status"] = "audio_reviewed"
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, audio)

        audio_text = copy.deepcopy(observations)
        audio_text[0]["quality_control"] = "audio is clear"
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, audio_text)

        extra = copy.deepcopy(observations)
        extra[0]["filename_guess"] = "person-walking"
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, extra)

    def test_placeholder_and_repeated_visual_summaries_are_rejected(self):
        mechanical = _make_mechanical(self.root, shot_count=2, frames_per_shot=1)
        observations = _observations(mechanical)

        placeholder = copy.deepcopy(observations)
        placeholder[0]["subject"] = "suitable for montage"
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, placeholder)

        repeated = copy.deepcopy(observations)
        for field in ("subject", "action", "timing", "composition", "movement", "lighting", "quality_control", "editorial_use"):
            repeated[1][field] = repeated[0][field]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, repeated)

    def test_every_supplied_frame_needs_a_concrete_read_and_visual_fields_are_closed(self):
        mechanical = _make_mechanical(self.root, shot_count=1, frames_per_shot=2)
        observation = _observations(mechanical)[0]

        for bad in ("", "   ", "frame 1", "placeholder"):
            candidate = copy.deepcopy(observation)
            candidate["frame_reads"][0]["observation"] = bad
            with self.assertRaises(ReferenceVisionPlanError):
                assemble_reference_interpretations(mechanical, [candidate])

        candidate = copy.deepcopy(observation)
        del candidate["editorial_use"]
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, [candidate])

        candidate = copy.deepcopy(observation)
        candidate["frame_reads"][0]["read"] = False
        with self.assertRaises(ReferenceVisionPlanError):
            assemble_reference_interpretations(mechanical, [candidate])

    def test_single_observation_validator_is_bound_to_local_shot_frames(self):
        mechanical = _make_mechanical(self.root, shot_count=2, frames_per_shot=2)
        observation = _observations(mechanical)[1]
        normalized = validate_reference_vision_observation(observation, mechanical)
        self.assertEqual(normalized["shot_id"], "shot-2")
        self.assertEqual(normalized["frame_indices"], [1, 2])
        self.assertEqual(set(normalized), OBSERVATION_KEYS)

    def test_model_output_schema_and_binding_keep_identity_out_of_model_control(self):
        mechanical = _make_mechanical(self.root, shot_count=1, frames_per_shot=2)
        plan = build_reference_vision_plan(mechanical)
        shot = mechanical["detected_shots"][0]
        frame_ids = [reference_frame_id(shot["id"], frame["index"]) for frame in shot["frames"]]
        schema = reference_model_output_schema(frame_ids)
        self.assertEqual(schema["properties"]["frame_reads"]["minItems"], 2)
        self.assertEqual(schema["properties"]["frame_reads"]["maxItems"], 2)
        self.assertEqual(
            schema["properties"]["frame_reads"]["items"]["properties"]["observation"]["maxLength"],
            MODEL_FRAME_READ_MAX_CHARS,
        )
        self.assertEqual(schema["properties"]["action"]["maxLength"], MODEL_TEXT_MAX_CHARS)
        self.assertEqual(
            schema["properties"]["editorial_use"]["maxLength"],
            MODEL_EDITORIAL_USE_MAX_CHARS,
        )

        raw = _model_output(shot)
        normalized = validate_reference_model_output(raw, frame_ids)
        observation, claims = bind_reference_model_output(plan, shot["id"], normalized)
        self.assertEqual(observation["frame_evidence"], shot["frames"])
        self.assertEqual(observation["frame_indices"], [1, 2])
        self.assertIn("Deterministic outer-canvas geometry is full_frame", observation["composition"])
        self.assertEqual([row["index"] for row in observation["frame_reads"]], [1, 2])
        self.assertTrue(all(row["read"] is True for row in observation["frame_reads"]))
        self.assertEqual(claims["people_presence"], "present")

        swapped = copy.deepcopy(raw)
        swapped["frame_reads"].reverse()
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(swapped, frame_ids)

        overlong = copy.deepcopy(raw)
        overlong["action"] = "x" * (MODEL_TEXT_MAX_CHARS + 1)
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(overlong, frame_ids)

        policy_prose = copy.deepcopy(raw)
        policy_prose["editorial_use"] = "Commercial use depends on license terms and conditions."
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(policy_prose, frame_ids)

        device_inference = copy.deepcopy(raw)
        device_inference["action"] = "The camera is recording the scene."
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(device_inference, frame_ids)

        invalid_composition = copy.deepcopy(raw)
        invalid_composition["composition"] = "Full-frame canvas with a centered portrait insert and side mattes."
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(invalid_composition, frame_ids)

        landscape_inset = copy.deepcopy(raw)
        landscape_inset["claims"]["canvas_layout"] = "other_matted"
        landscape_inset["composition"] = "wide"
        self.assertEqual(
            validate_reference_model_output(landscape_inset, frame_ids)["claims"]["canvas_layout"],
            "other_matted",
        )

        speculative = copy.deepcopy(raw)
        speculative["action"] = "The person is likely preparing to take a photograph."
        self.assertEqual(
            validate_reference_model_output(speculative, frame_ids)["action"],
            "No action is established from the supplied frames.",
        )

        speculative_subject = copy.deepcopy(raw)
        speculative_subject["subject"] = (
            "A vast, flat, blue surface, possibly ice or water, under a cloudy sky."
        )
        self.assertEqual(
            validate_reference_model_output(speculative_subject, frame_ids)["subject"],
            "A vast, flat, blue surface under a cloudy sky.",
        )

        speculative_frame = copy.deepcopy(raw)
        speculative_frame["frame_reads"][0]["observation"] = (
            "A flat blue surface, possibly ice or snow, extends below a cloudy sky."
        )
        self.assertEqual(
            validate_reference_model_output(speculative_frame, frame_ids)["frame_reads"][0]["observation"],
            "A flat blue surface extends below a cloudy sky.",
        )

        sunrise = copy.deepcopy(raw)
        sunrise["lighting"] = "Warm light from the rising sun indicates sunrise."
        self.assertEqual(
            validate_reference_model_output(sunrise, frame_ids)["lighting"],
            "Low sunlight is visible; sunrise versus sunset is not established.",
        )

        solar_motion = copy.deepcopy(raw)
        solar_motion["frame_reads"][0]["observation"] = (
            "A snowy town is visible. The sun has risen further and illuminates the fields."
        )
        self.assertEqual(
            validate_reference_model_output(solar_motion, frame_ids)["frame_reads"][0]["observation"],
            (
                "A snowy town is visible. A low sun and warm light are visible; sunrise versus sunset and solar movement "
                "are not established from sparse frames."
            ),
        )

        solar_lighting_progression = copy.deepcopy(raw)
        solar_lighting_progression["lighting"] = (
            "The lighting changes from a low sun to a brighter, more direct sunlight."
        )
        self.assertEqual(
            validate_reference_model_output(solar_lighting_progression, frame_ids)["lighting"],
            "Low sunlight is visible; sunrise versus sunset is not established.",
        )

        ungrounded_gaze = copy.deepcopy(raw)
        ungrounded_gaze["action"] = "The person looks toward the horizon."
        self.assertEqual(
            validate_reference_model_output(ungrounded_gaze, frame_ids)["action"],
            "No action is established from the supplied frames.",
        )

        focus_change = copy.deepcopy(raw)
        focus_change["action"] = focus_change["timing"] = (
            "The camera transitions from being out of focus to being in focus."
        )
        focus_change["movement"] = "The camera moves from being out of focus to being in focus."
        normalized_focus = validate_reference_model_output(focus_change, frame_ids)
        self.assertEqual(normalized_focus["action"], "Focus shifts onto the foreground camera.")
        self.assertEqual(
            normalized_focus["timing"],
            "The foreground camera becomes sharper across the ordered frames.",
        )
        self.assertEqual(
            normalized_focus["movement"],
            "A focus shift is visible; physical camera movement is not established.",
        )

        ungrounded_text = copy.deepcopy(raw)
        ungrounded_text["claims"]["burned_in_text"] = "present"
        self.assertEqual(
            validate_reference_model_output(ungrounded_text, frame_ids)["claims"]["burned_in_text"],
            "present",
        )
        grounded_text = copy.deepcopy(ungrounded_text)
        grounded_text["frame_reads"][0]["observation"] += " A burned-in subtitle is visible at the bottom."
        self.assertEqual(
            validate_reference_model_output(grounded_text, frame_ids)["claims"]["burned_in_text"],
            "present",
        )
        contradicted_text = copy.deepcopy(grounded_text)
        contradicted_text["claims"]["burned_in_text"] = "absent"
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(contradicted_text, frame_ids)

        repeated = copy.deepcopy(raw)
        repeated["action"] = repeated["timing"] = repeated["movement"] = "Same visible summary."
        normalized_motion = validate_reference_model_output(repeated, frame_ids)
        self.assertEqual(normalized_motion["action"], "Same visible summary.")
        self.assertEqual(
            normalized_motion["timing"],
            "The visible motion progresses across the ordered frames.",
        )
        self.assertEqual(
            normalized_motion["movement"],
            "Both camera and subject movement are visible across the ordered frames.",
        )

        unrelated_repeated = copy.deepcopy(raw)
        unrelated_repeated["subject"] = unrelated_repeated["lighting"] = unrelated_repeated["quality_control"] = (
            "Same visible summary."
        )
        with self.assertRaises(ReferenceVisionPlanError):
            validate_reference_model_output(unrelated_repeated, frame_ids)

        absent_evidence = copy.deepcopy(raw)
        absent_evidence["action"] = absent_evidence["timing"] = absent_evidence["quality_control"] = "none"
        normalized_absent = validate_reference_model_output(absent_evidence, frame_ids)
        self.assertEqual(normalized_absent["action"], "none")

    def test_blind_claim_comparison_classifies_context_as_advisory(self):
        generator = {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "present",
            "camera_motion": "moving",
            "subject_motion": "moving",
            "canvas_layout": "full_frame",
            "burned_in_text": "absent",
            "severe_quality_issue": "absent",
        }
        reviewer = dict(generator)
        reviewer["day_night"] = "night"
        reviewer["camera_motion"] = "static"
        disagreements = compare_reference_claims("shot-1", generator, reviewer)
        self.assertEqual(disagreements, [
            {
                "shot_id": "shot-1",
                "kind": "advisory",
                "field": "day_night",
                "generator": "day",
                "reviewer": "night",
            },
            {
                "shot_id": "shot-1",
                "kind": "advisory",
                "field": "camera_motion",
                "generator": "moving",
                "reviewer": "static",
            },
        ])

    def test_blind_claim_comparison_keeps_consequential_opposites_hard(self):
        generator = {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "present",
            "camera_motion": "static",
            "subject_motion": "static",
            "canvas_layout": "full_frame",
            "burned_in_text": "absent",
            "severe_quality_issue": "present",
        }
        reviewer = dict(generator)
        reviewer["people_presence"] = "absent"
        reviewer["severe_quality_issue"] = "absent"
        self.assertEqual(
            [row["field"] for row in compare_reference_claims("shot-1", generator, reviewer) if row["kind"] == "hard"],
            ["people_presence", "severe_quality_issue"],
        )

    def test_unknown_and_mixed_do_not_create_false_disagreements(self):
        generator = {
            "indoor_outdoor": "mixed",
            "day_night": "unknown",
            "people_presence": "unknown",
            "camera_motion": "unknown",
            "subject_motion": "unknown",
            "canvas_layout": "unknown",
            "burned_in_text": "unknown",
            "severe_quality_issue": "unknown",
        }
        reviewer = {
            "indoor_outdoor": "outdoor",
            "day_night": "night",
            "people_presence": "absent",
            "camera_motion": "static",
            "subject_motion": "static",
            "canvas_layout": "full_frame",
            "burned_in_text": "absent",
            "severe_quality_issue": "absent",
        }
        self.assertEqual(compare_reference_claims("shot-1", generator, reviewer), [])

    def test_visible_burned_text_presence_cannot_be_hidden_by_unknown(self):
        generator = {
            "indoor_outdoor": "indoor",
            "day_night": "day",
            "people_presence": "unknown",
            "camera_motion": "unknown",
            "subject_motion": "unknown",
            "canvas_layout": "full_frame",
            "burned_in_text": "unknown",
            "severe_quality_issue": "unknown",
        }
        reviewer = dict(generator)
        reviewer["burned_in_text"] = "present"
        self.assertEqual(
            compare_reference_claims("shot-1", generator, reviewer),
            [{
                "shot_id": "shot-1",
                "kind": "hard",
                "field": "burned_in_text",
                "generator": "unknown",
                "reviewer": "present",
            }],
        )

    def test_blind_claim_comparison_blocks_structural_pixel_contradictions(self):
        generator = {
            "indoor_outdoor": "outdoor",
            "day_night": "day",
            "people_presence": "absent",
            "camera_motion": "static",
            "subject_motion": "static",
            "canvas_layout": "portrait_insert",
            "burned_in_text": "present",
            "severe_quality_issue": "absent",
        }
        reviewer = dict(generator)
        reviewer["canvas_layout"] = "full_frame"
        reviewer["burned_in_text"] = "absent"
        self.assertEqual(
            [row["field"] for row in compare_reference_claims("shot-1", generator, reviewer)],
            ["canvas_layout", "burned_in_text"],
        )


if __name__ == "__main__":
    unittest.main()
