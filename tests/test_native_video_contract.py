import copy
import json
import unittest

from scripts.native_video_contract import (
    ContractError,
    adjudicator_consistency_errors,
    canonicalize_role_report,
    compare_reports,
    parse_response,
    reduce_review_decision,
    require_valid_role_report,
    role_report_json_schema,
    validate_aggregate_report,
    validate_role_report,
)
from scripts.native_video_pipeline import _aggregate_reports
from tests.native_video_claim_fixtures import no_visible_role_report, valid_role_report


FRAME_IDS = ("f000", "f001")


class NativeVideoContractTests(unittest.TestCase):
    def report(self, **claims):
        value = valid_role_report(10.0, frame_ids=FRAME_IDS)
        value["claims"].update(claims)
        for field, claim in claims.items():
            if claim == "unknown":
                value["claim_evidence"][field] = []
            elif claim in {"absent", "static"}:
                value["claim_evidence"][field] = [0, 1]
            elif claim in {"moving", "mixed"}:
                value["claim_evidence"][field] = [0, 1]
            else:
                value["claim_evidence"][field] = [0]
        value["scene"]["indoor_outdoor"] = value["claims"]["indoor_outdoor"]
        value["scene"]["day_night"] = value["claims"]["day_night"]
        return value

    def decision(self, left, right, *, adjudicator=None, **kwargs):
        adjudicator = copy.deepcopy(left) if adjudicator is None else adjudicator
        conflicts = compare_reports(left, right, "sha", "sha")
        return reduce_review_decision(
            left,
            right,
            conflicts,
            adjudicator=adjudicator,
            deterministic_canvas_layout="full_frame",
            **kwargs,
        )

    def test_strict_json_parser_rejects_prose_duplicates_and_nonfinite(self):
        self.assertEqual(parse_response('{"x":1}').wrapper, "none")
        self.assertEqual(parse_response('```json\n{"x":1}\n```').wrapper, "markdown_json_fence")
        for raw in ('answer: {}', '{"x":1,"x":2}', '{"x":NaN}'):
            with self.subTest(raw), self.assertRaises(ContractError):
                parse_response(raw)

    def test_role_schema_binds_exact_count_and_frame_identifier_set(self):
        schema = role_report_json_schema(FRAME_IDS)
        reads = schema["properties"]["frame_reads"]
        self.assertEqual(reads["minItems"], 2)
        self.assertEqual(reads["maxItems"], 2)
        self.assertEqual(
            reads["items"]["properties"]["frame_id"]["enum"],
            ["f000", "f001"],
        )
        evidence = schema["properties"]["claim_evidence"]["properties"]["people_presence"]
        self.assertEqual(evidence["maxItems"], 2)
        self.assertEqual(evidence["items"]["maximum"], 1)
        canvas_schema = role_report_json_schema(FRAME_IDS, canvas_layout="full_frame")
        self.assertEqual(
            canvas_schema["properties"]["claims"]["properties"]["canvas_layout"]["enum"],
            ["full_frame"],
        )
        canvas_evidence = canvas_schema["properties"]["claim_evidence"]["properties"]["canvas_layout"]
        self.assertEqual(canvas_evidence["minItems"], 2)
        self.assertEqual(canvas_evidence["maxItems"], 2)
        self.assertEqual(canvas_evidence["items"]["minimum"], 0)
        self.assertEqual(canvas_evidence["items"]["maximum"], 1)

    def test_role_validation_rejects_missing_duplicate_reordered_reads(self):
        base = self.report()
        for mutate in (
            lambda reads: reads.pop(),
            lambda reads: reads.__setitem__(1, copy.deepcopy(reads[0])),
            lambda reads: reads.reverse(),
        ):
            broken = copy.deepcopy(base)
            mutate(broken["frame_reads"])
            self.assertTrue(validate_role_report(
                broken, 10.0, frame_ids=FRAME_IDS,
                deterministic_canvas_layout="full_frame",
            ))

    def test_evidence_and_labels_must_be_ordered_unique_and_in_range(self):
        mutations = (
            ("claim", [1, 0]),
            ("claim", [0, 0]),
            ("claim", [2]),
            ("label_indices", [1, 0]),
            ("labels", None),
        )
        for kind, value in mutations:
            broken = self.report()
            if kind == "claim":
                broken["claim_evidence"]["subject_motion"] = value
            elif kind == "label_indices":
                broken["semantic_labels"][0]["sample_indices"] = value
            else:
                broken["semantic_labels"] = [broken["semantic_labels"][1], broken["semantic_labels"][0]]
            self.assertTrue(validate_role_report(
                broken, 10.0, frame_ids=FRAME_IDS,
                deterministic_canvas_layout="full_frame",
            ))

    def test_canonicalization_only_merges_semantically_set_valued_labels(self):
        report = self.report()
        report["semantic_labels"] = [
            {"label": "wide", "sample_indices": [1]},
            {"label": "roads", "sample_indices": [1, 0]},
            {"label": "wide", "sample_indices": [0]},
        ]
        original_frame_reads = json.loads(json.dumps(report["frame_reads"]))
        canonical, operations = canonicalize_role_report(report)
        self.assertEqual(operations, ("semantic_labels:sorted_unique_sample_union",))
        self.assertEqual(
            canonical["semantic_labels"],
            [
                {"label": "roads", "sample_indices": [0, 1]},
                {"label": "wide", "sample_indices": [0, 1]},
            ],
        )
        self.assertEqual(canonical["frame_reads"], original_frame_reads)

    def test_canonicalization_does_not_guess_temporal_or_claim_evidence_errors(self):
        report = self.report()
        report["temporal_segments"][0]["end_seconds"] = 9.5
        report["claim_evidence"]["people_presence"] = []
        canonical, operations = canonicalize_role_report(report)
        self.assertEqual(operations, ())
        self.assertEqual(canonical["temporal_segments"][0]["end_seconds"], 9.5)
        self.assertEqual(canonical["claim_evidence"]["people_presence"], [])

    def test_contract_safe_canonicalization_uses_only_manifest_and_duration(self):
        frame_ids = tuple(f"f{index:03d}" for index in range(4))
        report = valid_role_report(4.12, frame_ids=frame_ids)
        report["frame_reads"] = list(reversed(report["frame_reads"]))
        report["claims"]["people_presence"] = "absent"
        report["claim_evidence"]["people_presence"] = [0]
        report["claims"]["camera_motion"] = "static"
        report["claim_evidence"]["camera_motion"] = [0]
        report["temporal_segments"][0]["end_seconds"] = 4.0
        report["uncertainties"] = [
            "No audio content reviewed for potential ambient sounds or narration."
        ]
        report["semantic_labels"] = [
            report["semantic_labels"][2],
            report["semantic_labels"][0],
            report["semantic_labels"][0],
        ]
        canonical, operations = canonicalize_role_report(
            report,
            frame_ids=frame_ids,
            duration_seconds=4.12,
        )
        self.assertIn("frame_reads:position_rebind_to_manifest", operations)
        self.assertIn(
            "claim_evidence.people_presence:all_samples_for_absent_static",
            operations,
        )
        self.assertIn(
            "claim_evidence.camera_motion:all_samples_for_absent_static",
            operations,
        )
        self.assertIn("temporal_segments:last_end_to_exact_duration", operations)
        self.assertIn("uncertainties:drop_audio_only_assertions", operations)
        self.assertEqual(
            [item["frame_id"] for item in canonical["frame_reads"]],
            list(frame_ids),
        )
        self.assertEqual(canonical["claim_evidence"]["people_presence"], [0, 1, 2, 3])
        self.assertEqual(canonical["temporal_segments"][0]["end_seconds"], 4.12)
        self.assertEqual(canonical["uncertainties"], [])
        self.assertEqual(
            validate_role_report(
                canonical,
                4.12,
                frame_ids=frame_ids,
                deterministic_canvas_layout="full_frame",
            ),
            [],
        )

    def test_contract_safe_canonicalization_leaves_non_unique_repairs_unfixed(self):
        frame_ids = tuple(f"f{index:03d}" for index in range(4))
        short_reads = valid_role_report(4.12, frame_ids=frame_ids)
        short_reads["frame_reads"].pop()
        canonical, operations = canonicalize_role_report(
            short_reads,
            frame_ids=frame_ids,
            duration_seconds=4.12,
        )
        self.assertNotIn("frame_reads:position_rebind_to_manifest", operations)
        self.assertNotEqual(
            [item["frame_id"] for item in canonical["frame_reads"]],
            list(frame_ids),
        )

        gapped = valid_role_report(4.12, frame_ids=frame_ids)
        gapped["temporal_segments"] = [
            {
                "start_seconds": 0.0,
                "end_seconds": 1.0,
                "visible_event": "Visible scene.",
                "subjects": ["road"],
                "actions": [],
                "confidence": 0.9,
            },
            {
                "start_seconds": 2.0,
                "end_seconds": 4.0,
                "visible_event": "Visible scene.",
                "subjects": ["road"],
                "actions": [],
                "confidence": 0.9,
            },
        ]
        canonical, operations = canonicalize_role_report(
            gapped,
            frame_ids=frame_ids,
            duration_seconds=4.12,
        )
        self.assertNotIn("temporal_segments:last_end_to_exact_duration", operations)
        self.assertEqual(canonical["temporal_segments"][-1]["end_seconds"], 4.0)

        mixed_audio = valid_role_report(4.12, frame_ids=frame_ids)
        mixed_audio["uncertainties"] = ["Audio not reviewed; a person is visible."]
        canonical, operations = canonicalize_role_report(
            mixed_audio,
            frame_ids=frame_ids,
            duration_seconds=4.12,
        )
        self.assertNotIn("uncertainties:drop_audio_only_assertions", operations)
        self.assertEqual(canonical["uncertainties"], mixed_audio["uncertainties"])

    def test_different_prose_equal_claims_and_labels_pass(self):
        left = self.report()
        right = self.report()
        right["summary"] = "A completely different description of the same evidence."
        right["scene"]["setting"] = "different wording"
        self.assertEqual(compare_reports(left, right, "sha", "sha"), [])
        self.assertEqual(self.decision(left, right).status, "machine_reviewed")

    def test_closed_hard_claim_opposites_reject(self):
        for field in (
            "people_presence", "visual_content_presence",
            "burned_in_text", "severe_quality_issue",
        ):
            left = self.report(**{field: "present"})
            right = self.report(**{field: "absent"})
            conflicts = compare_reports(left, right, "sha", "sha")
            self.assertIn(("hard", f"claims.{field}"), [(c.kind, c.field) for c in conflicts])
            self.assertEqual(self.decision(left, right).status, "rejected_machine_conflict")

    def test_closed_advisory_opposites_need_review(self):
        opposites = {
            "indoor_outdoor": ("indoor", "outdoor"),
            "day_night": ("day", "night"),
            "camera_motion": ("static", "moving"),
            "subject_motion": ("static", "moving"),
        }
        for field, (a, b) in opposites.items():
            left, right = self.report(**{field: a}), self.report(**{field: b})
            self.assertEqual(self.decision(left, right).status, "needs_review")

    def test_unknown_critical_claims_need_review(self):
        left, right = self.report(), self.report()
        for report in (left, right):
            for field in ("visual_content_presence", "people_presence", "burned_in_text", "severe_quality_issue"):
                report["claims"][field] = "unknown"
                report["claim_evidence"][field] = []
        decision = self.decision(left, right)
        self.assertEqual(decision.status, "needs_review")
        self.assertIn("missing_critical_claim_coverage", decision.reasons)

    def test_receipt_or_identity_mismatch_is_unverified(self):
        left, right = self.report(), self.report()
        for kwargs in (
            {"receipt_match": False},
            {"prompt_identity_valid": False},
            {"schema_identity_valid": False},
        ):
            self.assertEqual(self.decision(left, right, **kwargs).status, "unverified")

    def test_adjudicator_cannot_vote_against_agreed_claim(self):
        left, right = self.report(day_night="day"), self.report(day_night="day")
        adjudicator = self.report(day_night="night")
        errors = adjudicator_consistency_errors(left, right, adjudicator)
        self.assertTrue(any("day_night" in item for item in errors))
        self.assertEqual(self.decision(left, right, adjudicator=adjudicator, adjudicator_errors=errors).status, "unverified")

    def test_canvas_mismatch_is_provenance_failure_without_ab_canvas_conflict(self):
        left = self.report(canvas_layout="portrait_insert")
        right = self.report(canvas_layout="full_frame")
        left_errors = validate_role_report(
            left,
            10.0,
            frame_ids=FRAME_IDS,
            deterministic_canvas_layout="full_frame",
        )
        conflicts = compare_reports(left, right, "sha", "sha")
        self.assertTrue(any("canvas" in error for error in left_errors))
        self.assertFalse(any("canvas" in conflict.field for conflict in conflicts))
        decision = self.decision(left, right, generator_errors=left_errors)
        self.assertEqual(decision.status, "unverified")
        self.assertIn("generator_report_invalid", decision.reasons)

    def test_precedence_keeps_all_explanatory_conflicts(self):
        left = self.report(
            people_presence="present",
            day_night="day",
        )
        right = self.report(
            people_presence="absent",
            day_night="night",
        )
        conflicts = compare_reports(left, right, "left-sha", "right-sha")
        decision = reduce_review_decision(
            left,
            right,
            conflicts,
            adjudicator=copy.deepcopy(left),
            generator_errors=("bad evidence",),
            receipt_match=False,
            deterministic_canvas_layout="full_frame",
        )
        self.assertEqual(decision.status, "unverified")
        self.assertEqual(
            [conflict.kind for conflict in decision.conflicts],
            ["provenance", "hard", "soft"],
        )
        self.assertEqual(
            decision.reasons[:3],
            (
                "generator_report_invalid",
                "sample_receipt_mismatch",
                "provenance_conflict",
            ),
        )

    def test_adjudicator_cannot_remove_an_existing_conflict(self):
        left = self.report(day_night="day")
        right = self.report(day_night="night")
        conflicts = compare_reports(left, right, "sha", "sha")
        adjudicator = self.report(day_night="day")
        decision = reduce_review_decision(
            left,
            right,
            conflicts,
            adjudicator=adjudicator,
            deterministic_canvas_layout="full_frame",
        )
        self.assertEqual(decision.status, "needs_review")
        self.assertEqual(
            [(item.kind, item.field) for item in decision.conflicts],
            [("soft", "claims.day_night")],
        )

    def test_aggregate_has_separate_contract_without_role_fields(self):
        first, second = self.report(), self.report()
        second["subjects"] = ["snow"]
        aggregate = _aggregate_reports([first, second])
        self.assertNotIn("claims", aggregate)
        self.assertNotIn("frame_reads", aggregate)
        self.assertEqual(validate_aggregate_report(aggregate, 10.0), [])
        aggregate["claims"] = {}
        self.assertTrue(validate_aggregate_report(aggregate, 10.0))

    def test_no_visible_multi_chunk_aggregate_does_not_inherit_visible_summary(self):
        reports = [
            no_visible_role_report(5.0),
            no_visible_role_report(5.0),
        ]
        for report in reports:
            self.assertEqual(
                validate_role_report(
                    report,
                    5.0,
                    frame_ids=FRAME_IDS,
                    deterministic_canvas_layout="full_frame",
                ),
                [],
            )
        aggregate = _aggregate_reports(reports)
        self.assertEqual(aggregate["summary"], "no visible content")
        self.assertEqual(aggregate["subjects"], [])
        self.assertEqual(aggregate["actions"], [])
        self.assertNotIn("road", json.dumps(aggregate).lower())

    def test_require_valid_role_report_has_no_legacy_repair(self):
        parsed = parse_response(json.dumps(self.report()))
        require_valid_role_report(
            parsed, 10.0, frame_ids=FRAME_IDS,
            deterministic_canvas_layout="full_frame",
        )
        with self.assertRaises(ContractError):
            parse_response('{"audio_status":"audio_not_reviewed","uncertainties:[]}' )


if __name__ == "__main__":
    unittest.main()
